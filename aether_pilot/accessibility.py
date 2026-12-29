"""Cross-platform Native UI Accessibility Tree inspector for Aether Pilot v2.0.

Extracts semantic interactive UI controls (buttons, inputs, links, tabs, menus,
checkboxes) with exact normalized 0..1000 center coordinates across:
- Android (via `adb exec-out uiautomator dump` XML hierarchy)
- Windows (via `uiautomation` package or built-in `.NET System.Windows.Automation`)
- macOS (via `osascript` `System Events` frontmost process UI elements)
- Linux (via `pyatspi` AT-SPI2 desktop accessibility bus when available)
"""

from __future__ import annotations

import base64
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Optional

from aether_pilot.android import _adb_base, validate_android_serial
from aether_pilot.platform_utils import child_env, windows_no_window_kwargs
from aether_pilot.screen import MonitorBounds


@dataclass(frozen=True)
class UIElement:
    """A single interactive control discovered from the OS or Android accessibility tree."""

    elem_id: int
    role: str
    name: str
    x: int  # Normalized 0..1000 center X on active monitor/device
    y: int  # Normalized 0..1000 center Y on active monitor/device
    width: int = 0  # Normalized 0..1000 width
    height: int = 0  # Normalized 0..1000 height
    value: str = ""
    clickable: bool = True
    editable: bool = False


@dataclass
class UIElementSnapshot:
    """Indexed accessibility elements captured for the current agent step."""

    source: str = "none"
    window_title: str = ""
    elements: list[UIElement] = field(default_factory=list)

    @property
    def by_id(self) -> dict[int, UIElement]:
        return {el.elem_id: el for el in self.elements}

    def get(self, elem_id: int) -> Optional[UIElement]:
        return self.by_id.get(int(elem_id))

    def element_at(self, x: int, y: int) -> Optional[UIElement]:
        """Return the smallest control whose bounds contain a normalized 0..1000 point."""
        hits = [
            el
            for el in self.elements
            if abs(x - el.x) * 2 <= el.width and abs(y - el.y) * 2 <= el.height
        ]
        return min(hits, key=lambda el: el.width * el.height, default=None)

    def format_for_prompt(self, max_items: int = 55) -> str:
        if not self.elements:
            return ""
        header = f"NATIVE UI ACCESSIBILITY TREE ({self.source}"
        if self.window_title:
            header += f" · window='{self.window_title[:60]}'"
        header += " — 100% exact coordinates; prefer `click_element` / `type_element` by `element_id`):"
        lines = [header]
        for el in self.elements[:max_items]:
            val_part = f" val='{el.value[:30]}'" if el.value else ""
            edit_tag = " [editable]" if el.editable else ""
            lines.append(
                f"  [#{el.elem_id}] {el.role} \"{el.name[:65]}\"{val_part}{edit_tag} @({el.x},{el.y})"
            )
        return "\n".join(lines)


def detect_desktop_accessibility_backend() -> str:
    """Return the available native desktop accessibility backend name."""
    if sys.platform == "win32":
        try:
            import uiautomation  # noqa: F401

            return "windows-uiautomation"
        except ImportError:
            if shutil.which("powershell"):
                return "windows-dotnet-uia"
    elif sys.platform == "darwin":
        if shutil.which("osascript"):
            return "macos-ax-osascript"
    else:
        try:
            import pyatspi  # noqa: F401

            return "linux-atspi"
        except ImportError:
            pass
    return "unavailable"


# ---------------------------------------------------------------------------
# 1. Android `uiautomator dump` XML parser & collector
# ---------------------------------------------------------------------------

def _parse_android_bounds(bounds_str: str) -> Optional[tuple[int, int, int, int]]:
    """Parse Android `[x1,y1][x2,y2]` bounds string into (x1, y1, x2, y2)."""
    if not bounds_str or not bounds_str.startswith("["):
        return None
    try:
        parts = bounds_str.replace("][", ",").strip("[]").split(",")
        if len(parts) != 4:
            return None
        x1, y1, x2, y2 = (int(p) for p in parts)
        if x2 <= x1 or y2 <= y1:
            return None
        return x1, y1, x2, y2
    except ValueError:
        return None


def _short_android_role(class_name: str, editable: bool) -> str:
    if editable:
        return "input"
    tail = (class_name or "").rsplit(".", 1)[-1].lower()
    for key, mapped in (
        ("edittext", "input"),
        ("button", "button"),
        ("imagebutton", "button"),
        ("checkbox", "checkbox"),
        ("switch", "switch"),
        ("radiobutton", "radio"),
        ("tab", "tab"),
        ("textview", "text"),
        ("imageview", "icon"),
    ):
        if key in tail:
            return mapped
    return tail or "view"


def parse_android_uiautomator_xml(
    raw_xml: str,
    screen_width: int,
    screen_height: int,
    max_elements: int = 60,
) -> UIElementSnapshot:
    """Parse `uiautomator dump` XML output into a normalized UIElementSnapshot."""
    if not raw_xml or screen_width <= 0 or screen_height <= 0:
        return UIElementSnapshot(source="android-uiautomator")

    # Strip trailing/leading status messages emitted by `uiautomator dump /dev/tty`
    start = raw_xml.find("<?xml")
    if start == -1:
        start = raw_xml.find("<hierarchy")
    end = raw_xml.rfind("</hierarchy>")
    if start == -1 or end == -1:
        return UIElementSnapshot(source="android-uiautomator")
    xml_clean = raw_xml[start : end + len("</hierarchy>")]

    try:
        root = ET.fromstring(xml_clean)
    except ET.ParseError:
        return UIElementSnapshot(source="android-uiautomator")

    elements: list[UIElement] = []
    seen_centers: set[tuple[int, int, str]] = set()
    pkg_title = ""

    for node in root.iter("node"):
        if node.attrib.get("visible-to-user", "true") == "false":
            continue
        bounds = _parse_android_bounds(node.attrib.get("bounds", ""))
        if bounds is None:
            continue
        x1, y1, x2, y2 = bounds

        text = (node.attrib.get("text") or "").strip()
        desc = (node.attrib.get("content-desc") or "").strip()
        res_id = (node.attrib.get("resource-id") or "").strip()
        short_id = res_id.split("/")[-1] if "/" in res_id else res_id
        cls_name = node.attrib.get("class") or ""
        if not pkg_title and node.attrib.get("package"):
            pkg_title = node.attrib["package"]

        clickable = node.attrib.get("clickable") == "true"
        focusable = node.attrib.get("focusable") == "true"
        checkable = node.attrib.get("checkable") == "true"
        editable = "EditText" in cls_name or node.attrib.get("password") == "true"

        label = desc or text or short_id
        if not label and not (clickable or editable):
            continue
        if not (clickable or editable or checkable or (focusable and label) or text):
            continue

        cx = max(0, min(1000, round(((x1 + x2) / 2.0 / screen_width) * 1000.0)))
        cy = max(0, min(1000, round(((y1 + y2) / 2.0 / screen_height) * 1000.0)))
        nw = max(1, min(1000, round(((x2 - x1) / float(screen_width)) * 1000.0)))
        nh = max(1, min(1000, round(((y2 - y1) / float(screen_height)) * 1000.0)))

        display_name = label or "Unnamed control"
        dedup_key = (cx // 8, cy // 8, display_name.lower())
        if dedup_key in seen_centers:
            continue
        seen_centers.add(dedup_key)

        role = _short_android_role(cls_name, editable=editable)
        elements.append(
            UIElement(
                elem_id=len(elements) + 1,
                role=role,
                name=display_name,
                x=cx,
                y=cy,
                width=nw,
                height=nh,
                value=text if (editable and desc and text != desc) else "",
                clickable=clickable or editable,
                editable=editable,
            )
        )
        if len(elements) >= max_elements:
            break

    return UIElementSnapshot(
        source="android-uiautomator",
        window_title=pkg_title,
        elements=elements,
    )


def capture_android_accessibility(
    serial: str,
    monitor: MonitorBounds,
    max_elements: int = 60,
) -> UIElementSnapshot:
    """Capture live Android accessibility hierarchy via ADB."""
    valid_serial = validate_android_serial(serial)
    cmd = _adb_base(valid_serial) + ["exec-out", "uiautomator", "dump", "/dev/tty"]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            check=False,
            env=child_env(),
            **windows_no_window_kwargs(),
        )
        xml_out = proc.stdout or ""
        if "<hierarchy" not in xml_out:
            # Fallback for older Android builds where /dev/tty dump is unsupported
            subprocess.run(
                _adb_base(valid_serial) + ["shell", "uiautomator", "dump", "/sdcard/aether_uidump.xml"],
                capture_output=True,
                timeout=6,
                check=False,
                env=child_env(),
                **windows_no_window_kwargs(),
            )
            cat_proc = subprocess.run(
                _adb_base(valid_serial) + ["exec-out", "cat", "/sdcard/aether_uidump.xml"],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
                env=child_env(),
                **windows_no_window_kwargs(),
            )
            xml_out = cat_proc.stdout or ""
    except Exception:
        return UIElementSnapshot(source="android-uiautomator")

    return parse_android_uiautomator_xml(
        xml_out,
        screen_width=monitor.target_width,
        screen_height=monitor.target_height,
        max_elements=max_elements,
    )


# ---------------------------------------------------------------------------
# 2. Desktop OS Accessibility Collectors (Windows / macOS / Linux)
# ---------------------------------------------------------------------------

def _normalize_desktop_rect(
    left: float,
    top: float,
    width: float,
    height: float,
    monitor: MonitorBounds,
) -> Optional[tuple[int, int, int, int]]:
    if width <= 2 or height <= 2:
        return None
    cx_px = left + width / 2.0
    cy_px = top + height / 2.0
    tw = monitor.target_width
    th = monitor.target_height
    if tw <= 0 or th <= 0:
        return None

    rel_x = (cx_px - monitor.left) / float(tw)
    rel_y = (cy_px - monitor.top) / float(th)
    if not (0.0 <= rel_x <= 1.0 and 0.0 <= rel_y <= 1.0):
        return None

    nx = max(0, min(1000, round(rel_x * 1000.0)))
    ny = max(0, min(1000, round(rel_y * 1000.0)))
    nw = max(1, min(1000, round((width / float(tw)) * 1000.0)))
    nh = max(1, min(1000, round((height / float(th)) * 1000.0)))
    return nx, ny, nw, nh


# Loads UI Automation once, then answers one JSON line per request line: "focus", or our own PID,
# whose windows are skipped so the agent looks at the user's app instead of its own HUD.
_WINDOWS_UIA_SCRIPT = r"""
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -AssemblyName WindowsBase
$refs = @([System.Windows.Automation.AutomationElement], [System.Windows.Automation.ControlType],
          [System.Windows.Rect]) | ForEach-Object { $_.Assembly.Location }
Add-Type -ReferencedAssemblies $refs @'
using System;
using System.Collections;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Windows.Automation;
public class AetherWin {
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern IntPtr GetTopWindow(IntPtr h);
    [DllImport("user32.dll")] static extern IntPtr GetWindow(IntPtr h, uint cmd);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr h);
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr h);
    [DllImport("user32.dll")] static extern int GetWindowTextLength(IntPtr h);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
    [DllImport("dwmapi.dll")] static extern int DwmGetWindowAttribute(IntPtr h, int a, out int v, int n);
    static bool Usable(IntPtr h, uint own) {
        uint pid; GetWindowThreadProcessId(h, out pid);
        int cloaked = 0; DwmGetWindowAttribute(h, 14, out cloaked, 4);
        return pid != own && cloaked == 0 && IsWindowVisible(h) && !IsIconic(h)
            && GetWindowTextLength(h) > 0;
    }
    // Without this, coordinates may be scaled on displays set to 125% or more
    [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
    public static IntPtr Target(uint own) {
        IntPtr h = GetForegroundWindow();
        uint pid = 0; if (h != IntPtr.Zero) GetWindowThreadProcessId(h, out pid);
        if (h != IntPtr.Zero && pid != own) return h;
        for (h = GetTopWindow(IntPtr.Zero); h != IntPtr.Zero; h = GetWindow(h, 2))
            if (Usable(h, own)) return h;
        return IntPtr.Zero;
    }
    // The control that Enter or Space would press
    public static Hashtable Focus() {
        Hashtable reply = new Hashtable();
        reply["name"] = ""; reply["error"] = "";
        AutomationElement el = AutomationElement.FocusedElement;
        if (el == null) return reply;
        ControlType kind = el.Current.ControlType;
        if (kind != ControlType.Edit && kind != ControlType.Document) reply["name"] = el.Current.Name ?? "";
        return reply;
    }
    static readonly Condition Wanted = MakeCondition();
    static Condition MakeCondition() {
        ControlType[] kinds = { ControlType.Button, ControlType.Edit, ControlType.Hyperlink,
            ControlType.MenuItem, ControlType.TabItem, ControlType.CheckBox, ControlType.RadioButton,
            ControlType.ComboBox, ControlType.ListItem };
        List<Condition> any = new List<Condition>();
        foreach (ControlType k in kinds)
            any.Add(new PropertyCondition(AutomationElement.ControlTypeProperty, k));
        return new AndCondition(new OrCondition(any.ToArray()),
            new PropertyCondition(AutomationElement.IsOffscreenProperty, false));
    }
    public static Hashtable Read(uint own) {
        ArrayList items = new ArrayList();
        Hashtable reply = new Hashtable();
        reply["title"] = ""; reply["items"] = items; reply["error"] = "";
        IntPtr h = Target(own);
        if (h == IntPtr.Zero) return reply;
        AutomationElement root = AutomationElement.FromHandle(h);
        reply["title"] = root.Current.Name ?? "";
        // Fetch every property in one cross-process call instead of one call per element
        CacheRequest cache = new CacheRequest();
        cache.Add(AutomationElement.NameProperty);
        cache.Add(AutomationElement.ControlTypeProperty);
        cache.Add(AutomationElement.BoundingRectangleProperty);
        AutomationElementCollection found;
        using (cache.Activate()) { found = root.FindAll(TreeScope.Descendants, Wanted); }
        foreach (AutomationElement el in found) {
            if (items.Count >= 60) break;
            System.Windows.Rect r = el.Cached.BoundingRectangle;
            if (r.IsEmpty || r.Width <= 2 || r.Height <= 2) continue;
            string kind = el.Cached.ControlType.ProgrammaticName.Replace("ControlType.", "").ToLower();
            string name = (el.Cached.Name ?? "").Trim();
            if (name == "" && kind != "edit") continue;
            Hashtable item = new Hashtable();
            item["role"] = kind; item["name"] = name;
            item["l"] = r.Left; item["t"] = r.Top; item["w"] = r.Width; item["h"] = r.Height;
            items.Add(item);
        }
        return reply;
    }
}
'@
[void][AetherWin]::SetProcessDPIAware()
while ($null -ne ($line = [Console]::In.ReadLine())) {
    try { $reply = if ($line -eq "focus") { [AetherWin]::Focus() } else { [AetherWin]::Read([uint32]$line) } }
    catch { $reply = @{ title=""; items=@(); error="$_" } }
    [Console]::Out.WriteLine(($reply | ConvertTo-Json -Compress -Depth 4))
    [Console]::Out.Flush()
}
"""


class _JsonLineHelper:
    """A child process that stays running and answers one JSON line per request line.

    Starting PowerShell and loading UI Automation takes seconds; asking a warm one does not.
    """

    def __init__(self, command: list[str], start_timeout: float = 15.0, timeout: float = 5.0) -> None:
        self._command = command
        self._start_timeout = start_timeout
        self._timeout = timeout
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._lines: queue.Queue[str] = queue.Queue()
        self._failures = 0

    def _start(self) -> None:
        self._lines = queue.Queue()
        proc = self._proc = subprocess.Popen(
            self._command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            env=child_env(),
            **windows_no_window_kwargs(),
        )

        def _pump(lines: queue.Queue[str] = self._lines) -> None:
            for line in proc.stdout:  # type: ignore[union-attr]
                lines.put(line)
            lines.put("")  # process ended

        threading.Thread(target=_pump, daemon=True).start()

    def request(self, line: str) -> Optional[dict]:
        """Return the reply, or None on failure (the next request starts a fresh process)."""
        with self._lock:
            if self._failures >= 3:
                return None  # it does not work on this machine; stop costing every step a wait
            try:
                fresh = self._proc is None or self._proc.poll() is not None
                if fresh:
                    self._start()
                self._proc.stdin.write(line + "\n")  # type: ignore[union-attr]
                self._proc.stdin.flush()  # type: ignore[union-attr]
                raw = self._lines.get(timeout=self._start_timeout if fresh else self._timeout)
                reply = json.loads(raw.lstrip("\ufeff"))
                self._failures = 0
                return reply if isinstance(reply, dict) else None
            except (OSError, ValueError, queue.Empty):
                self._failures += 1
                self._kill()  # a late reply must never answer a later request
                return None

    def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                pass

    def close(self) -> None:
        with self._lock:
            self._kill()


_WINDOWS_HELPER = _JsonLineHelper(
    [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-EncodedCommand",
        base64.b64encode(_WINDOWS_UIA_SCRIPT.encode("utf-16-le")).decode("ascii"),
    ]
)


def _capture_windows_uia(monitor: MonitorBounds, max_elements: int = 60) -> UIElementSnapshot:
    # 1. Fast path if `uiautomation` Python library is installed
    try:
        import uiautomation as auto  # type: ignore[import-not-found]

        fg = auto.GetForegroundControl()
        if fg is None:
            return UIElementSnapshot(source="windows-uiautomation")

        win_title = fg.Name or ""
        elements: list[UIElement] = []
        interactive_types = {
            "ButtonControl": ("button", False),
            "EditControl": ("input", True),
            "DocumentControl": ("input", True),
            "ComboBoxControl": ("combobox", True),
            "HyperlinkControl": ("link", False),
            "MenuItemControl": ("menuitem", False),
            "TabItemControl": ("tab", False),
            "CheckBoxControl": ("checkbox", False),
            "RadioButtonControl": ("radio", False),
            "ListItemControl": ("listitem", False),
        }

        def _walk(ctrl, depth: int = 0) -> None:
            if depth > 7 or len(elements) >= max_elements:
                return
            try:
                ctype = ctrl.ControlTypeName
                if ctype in interactive_types and not ctrl.IsOffscreen:
                    rect = ctrl.BoundingRectangle
                    w = rect.right - rect.left
                    h = rect.bottom - rect.top
                    norm = _normalize_desktop_rect(rect.left, rect.top, w, h, monitor)
                    name = (ctrl.Name or "").strip()
                    role, editable = interactive_types[ctype]
                    if norm and (name or editable):
                        nx, ny, nw, nh = norm
                        elements.append(
                            UIElement(
                                elem_id=len(elements) + 1,
                                role=role,
                                name=name or role,
                                x=nx,
                                y=ny,
                                width=nw,
                                height=nh,
                                editable=editable,
                            )
                        )
                for child in ctrl.GetChildren():
                    _walk(child, depth + 1)
                    if len(elements) >= max_elements:
                        break
            except Exception:
                return

        _walk(fg, 0)
        return UIElementSnapshot(
            source="windows-uiautomation",
            window_title=win_title,
            elements=elements,
        )
    except ImportError:
        pass
    except Exception:
        return UIElementSnapshot(source="windows-uiautomation")

    # 2. Zero-dependency `.NET System.Windows.Automation` via a PowerShell helper
    if not shutil.which("powershell"):
        return UIElementSnapshot(source="windows-dotnet-uia")
    payload = _WINDOWS_HELPER.request(str(os.getpid()))
    return _parse_desktop_json_items(
        payload or {},
        source="windows-dotnet-uia",
        monitor=monitor,
        max_elements=max_elements,
    )


def _capture_macos_ax(monitor: MonitorBounds, max_elements: int = 60) -> UIElementSnapshot:
    if not shutil.which("osascript"):
        return UIElementSnapshot(source="macos-ax")

    jxa_script = r"""
ObjC.import('stdlib');
const se = Application('System Events');
const procs = se.applicationProcesses.whose({ frontmost: true })();
if (!procs.length) { JSON.stringify({ title: '', items: [] }); }
else {
  const proc = procs[0];
  let title = proc.name();
  const items = [];
  try {
    const wins = proc.windows();
    if (wins.length) {
      const win = wins[0];
      try { title = title + ' - ' + win.name(); } catch (e) {}
      const elems = win.entireContents();
      const limit = Math.min(elems.length, 250);
      for (let i = 0; i < limit && items.length < 60; i++) {
        try {
          const el = elems[i];
          const role = String(el.role() || '').toLowerCase();
          if (!role.includes('button') && !role.includes('textfield') && !role.includes('textarea')
              && !role.includes('checkbox') && !role.includes('menuitem') && !role.includes('link')
              && !role.includes('radio') && !role.includes('popUpButton') && !role.includes('tab')) {
            continue;
          }
          const pos = el.position();
          const sz = el.size();
          const name = String(el.title() || el.description() || el.name() || '').trim();
          const editable = role.includes('textfield') || role.includes('textarea');
          if (!name && !editable) continue;
          items.push({ role: role.replace('ax', ''), name: name || role, l: pos[0], t: pos[1], w: sz[0], h: sz[1], editable: editable });
        } catch (e) {}
      }
    }
  } catch (e) {}
  JSON.stringify({ title: title, items: items });
}
"""
    try:
        proc = subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", jxa_script],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=child_env(),
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return UIElementSnapshot(source="macos-ax")
        payload = json.loads(proc.stdout.strip())
    except Exception:
        return UIElementSnapshot(source="macos-ax")

    return _parse_desktop_json_items(
        payload,
        source="macos-ax",
        monitor=monitor,
        max_elements=max_elements,
    )


def _capture_linux_atspi(monitor: MonitorBounds, max_elements: int = 60) -> UIElementSnapshot:
    if not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
        return UIElementSnapshot(source="linux-atspi")
    try:
        import pyatspi  # type: ignore[import-not-found]
    except ImportError:
        return UIElementSnapshot(source="linux-atspi")

    elements: list[UIElement] = []
    win_title = ""
    interactive_roles = {
        "push button": ("button", False),
        "toggle button": ("button", False),
        "button": ("button", False),
        "text": ("input", True),
        "entry": ("input", True),
        "password text": ("input", True),
        "combo box": ("combobox", True),
        "check box": ("checkbox", False),
        "radio button": ("radio", False),
        "menu item": ("menuitem", False),
        "page tab": ("tab", False),
        "link": ("link", False),
    }

    def _walk(acc, depth: int = 0) -> None:
        if depth > 8 or len(elements) >= max_elements or acc is None:
            return
        try:
            role_name = (acc.getRoleName() or "").lower()
            state = acc.getState()
            if not state.contains(pyatspi.STATE_SHOWING):
                return
            if role_name in interactive_roles:
                comp = acc.queryComponent()
                ext = comp.getExtents(pyatspi.DESKTOP_COORDS)
                norm = _normalize_desktop_rect(ext.x, ext.y, ext.width, ext.height, monitor)
                name = (acc.name or "").strip()
                role, editable = interactive_roles[role_name]
                if norm and (name or editable):
                    nx, ny, nw, nh = norm
                    elements.append(
                        UIElement(
                            elem_id=len(elements) + 1,
                            role=role,
                            name=name or role,
                            x=nx,
                            y=ny,
                            width=nw,
                            height=nh,
                            editable=editable,
                        )
                    )
            for i in range(min(acc.childCount, 80)):
                _walk(acc.getChildAtIndex(i), depth + 1)
                if len(elements) >= max_elements:
                    break
        except Exception:
            return

    try:
        desktop = pyatspi.Registry.getDesktop(0)
        for app in desktop:
            if app is None:
                continue
            for win in app:
                if win is None:
                    continue
                st = win.getState()
                if st.contains(pyatspi.STATE_ACTIVE):
                    win_title = win.name or app.name or ""
                    _walk(win, 0)
                    break
            if elements:
                break
    except Exception:
        return UIElementSnapshot(source="linux-atspi")

    return UIElementSnapshot(source="linux-atspi", window_title=win_title, elements=elements)


def _parse_desktop_json_items(
    payload: dict,
    source: str,
    monitor: MonitorBounds,
    max_elements: int = 60,
) -> UIElementSnapshot:
    if not isinstance(payload, dict):
        return UIElementSnapshot(source=source)
    raw_items = payload.get("items") or []
    if not isinstance(raw_items, list):
        return UIElementSnapshot(source=source)

    elements: list[UIElement] = []
    seen: set[tuple[int, int, str]] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        try:
            left = float(item.get("l", 0))
            top = float(item.get("t", 0))
            width = float(item.get("w", 0))
            height = float(item.get("h", 0))
        except (TypeError, ValueError):
            continue

        norm = _normalize_desktop_rect(left, top, width, height, monitor)
        if norm is None:
            continue
        nx, ny, nw, nh = norm
        role = str(item.get("role") or "control").lower()
        editable = bool(item.get("editable")) or role in ("edit", "input", "textfield", "textarea", "combobox")
        if role == "edit":
            role = "input"
        name = str(item.get("name") or role).strip()
        key = (nx // 8, ny // 8, name.lower())
        if key in seen:
            continue
        seen.add(key)

        elements.append(
            UIElement(
                elem_id=len(elements) + 1,
                role=role,
                name=name,
                x=nx,
                y=ny,
                width=nw,
                height=nh,
                editable=editable,
            )
        )
        if len(elements) >= max_elements:
            break

    return UIElementSnapshot(
        source=source,
        window_title=str(payload.get("title") or ""),
        elements=elements,
    )


def focused_control_name() -> str:
    """Name of the control that Enter or Space would press ("" when unknown or a text field)."""
    if sys.platform != "win32":
        return ""
    if detect_desktop_accessibility_backend() == "windows-uiautomation":
        try:
            import uiautomation as auto  # type: ignore[import-not-found]

            control = auto.GetFocusedControl()
            if control is None or control.ControlTypeName in ("EditControl", "DocumentControl"):
                return ""
            return str(control.Name or "")
        except Exception:
            return ""
    reply = _WINDOWS_HELPER.request("focus") or {}
    return str(reply.get("name") or "")


def warm_up_accessibility() -> None:
    """Start the Windows helper in the background so the first step does not wait for it."""
    if sys.platform == "win32" and detect_desktop_accessibility_backend() == "windows-dotnet-uia":
        threading.Thread(
            target=_WINDOWS_HELPER.request, args=(str(os.getpid()),), daemon=True
        ).start()


def capture_accessibility_snapshot(
    monitor: MonitorBounds,
    *,
    is_android: bool = False,
    android_serial: str = "",
    max_elements: int = 60,
) -> UIElementSnapshot:
    """Capture the active OS desktop or Android UI accessibility tree."""
    if is_android:
        return capture_android_accessibility(
            serial=android_serial,
            monitor=monitor,
            max_elements=max_elements,
        )
    if sys.platform == "win32":
        return _capture_windows_uia(monitor=monitor, max_elements=max_elements)
    if sys.platform == "darwin":
        return _capture_macos_ax(monitor=monitor, max_elements=max_elements)
    return _capture_linux_atspi(monitor=monitor, max_elements=max_elements)
