"""Which window receives the keyboard, read from the operating system.

The model says what it wants to type but not where the keys will land. The same text is harmless
in a chat box and runs a program in a terminal, so `SafetyPolicy` needs to know the difference.
"""

from __future__ import annotations

import os
import re
import sys
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class WindowKind(str, Enum):
    TERMINAL = "terminal"  # Enter runs what was typed
    LAUNCHER = "launcher"  # Enter opens a program, file or address by name
    EDITOR = "editor"  # a code editor, which usually has a terminal inside
    OTHER = "other"
    UNKNOWN = "unknown"  # the system did not say


_TERMINALS = {
    # Windows
    "cmd", "powershell", "powershell_ise", "pwsh", "windowsterminal", "wt", "openconsole",
    "conhost", "wsl", "wslhost", "bash", "mintty", "git-bash", "conemu", "conemu64", "conemuc",
    "conemuc64", "putty", "kitty_portable", "mobaxterm", "securecrt", "xshell", "termius",
    "tabby", "hyper", "warp", "alacritty", "wezterm", "wezterm-gui", "rio",
    # macOS
    "terminal", "com.apple.terminal", "iterm", "iterm2", "com.googlecode.iterm2",
    "net.kovidgoyal.kitty", "com.mitchellh.ghostty", "dev.warp.warp-stable", "co.zeit.hyper",
    "org.alacritty", "com.github.wez.wezterm", "script editor", "com.apple.scripteditor2",
    # Linux
    "xterm", "uxterm", "urxvt", "rxvt", "gnome-terminal", "gnome-terminal-server",
    "org.gnome.terminal", "org.gnome.console", "org.gnome.ptyxis", "ptyxis", "kgx", "konsole",
    "org.kde.konsole", "yakuake", "xfce4-terminal", "lxterminal", "mate-terminal", "terminator",
    "tilix", "guake", "foot", "footclient", "st", "st-256color", "terminology", "qterminal",
    "deepin-terminal", "cool-retro-term", "ghostty", "kitty", "blackbox", "eterm", "aterm",
    "sakura", "tilda",
    # Android
    "com.termux", "jackpal.androidterm", "yarolegovich.materialterminal",
}  # fmt: skip

_LAUNCHERS = {
    # Windows. Explorer also owns the desktop, the taskbar, the Run box and an address bar
    # that starts programs.
    "explorer", "searchhost", "searchapp", "searchui", "startmenuexperiencehost",
    "shellexperiencehost", "taskmgr", "powertoys.powerlauncher", "powertoys.run",
    "microsoft.cmdpal.ui", "flow.launcher", "everything", "listary",
    # macOS
    "spotlight", "com.apple.spotlight", "alfred", "com.runningwithcrayons.alfred", "raycast",
    "com.raycast.macos",
    # Linux
    "krunner", "rofi", "dmenu", "ulauncher", "albert", "xfce4-appfinder", "xfrun4", "gmrun",
    "gnome-shell", "plasmashell", "wofi", "fuzzel",
}  # fmt: skip

_EDITORS = {
    "code", "code-insiders", "code - insiders", "code-oss", "visual studio code",
    "com.microsoft.vscode", "codium", "vscodium", "cursor", "windsurf", "antigravity", "kiro",
    "trae", "zed", "zeditor", "dev.zed.zed", "devenv", "eclipse", "rstudio", "positron", "spyder",
    "emacs", "gvim", "nvim-qt", "neovide", "studio64", "android studio", "fleet", "jupyterlab",
}  # fmt: skip

# IntelliJ IDEA, PyCharm and their relatives, as "idea64.exe" or "jetbrains-idea"
_JETBRAINS_RE = re.compile(
    r"^(?:jetbrains-|com\.jetbrains\.)?"
    r"(?:idea|intellij idea|pycharm|webstorm|phpstorm|clion|goland|rider|rubymine|datagrip"
    r"|dataspell|rustrover)(?:64|-ce| ce| community edition| professional edition)?$"
)

# Any program that runs in a console window, whatever its own name is
_CONSOLE_CLASSES = {
    "consolewindowclass", "cascadia_hosting_window_class", "pseudoconsolewindow", "mintty",
    "virtualconsoleclass", "putty",
}  # fmt: skip


@dataclass(frozen=True)
class FocusedWindow:
    """The window that keys go to right now."""

    app: str = ""  # program name to show the user
    names: tuple[str, ...] = ()  # everything the system calls it
    window_class: str = ""
    pid: int = 0
    handle: Any = field(default=None, compare=False)  # lets `give_back` return to it

    @property
    def kind(self) -> WindowKind:
        if self.window_class.lower() in _CONSOLE_CLASSES:
            return WindowKind.TERMINAL
        names = {re.sub(r"\.(?:exe|app)$", "", n.strip().lower()) for n in (self.app, *self.names)}
        names.discard("")
        if not names:
            return WindowKind.UNKNOWN
        if names & _TERMINALS:
            return WindowKind.TERMINAL
        if names & _LAUNCHERS:
            return WindowKind.LAUNCHER
        if names & _EDITORS or any(_JETBRAINS_RE.match(n) for n in names):
            return WindowKind.EDITOR
        return WindowKind.OTHER


def read_focused_window() -> FocusedWindow:
    """Ask the system which window has the keyboard; empty when it does not say."""
    try:
        if sys.platform == "win32":
            return _read_windows()
        if sys.platform == "darwin":
            return _read_macos()
        return _read_x11()
    except Exception:  # no display, no permission, a window that just closed, ...
        return FocusedWindow()


def read_window_at(x: int, y: int) -> FocusedWindow:
    """The window under a mouse position; empty when the system does not say."""
    try:
        if sys.platform == "win32":
            return _windows_at(x, y)
        if sys.platform == "darwin":
            return FocusedWindow()  # terminals there show a menu instead of pasting
        return _x11_at(x, y)
    except Exception:
        return FocusedWindow()


def give_back(window: FocusedWindow, timeout: float = 0.8) -> bool:
    """Give the keyboard back to `window`, which lost it when the user clicked Allow."""
    if window.handle is None:
        return False
    deadline = time.monotonic() + timeout
    asked = False
    while True:
        now = read_focused_window()
        if now.pid == window.pid and now.handle == window.handle:
            return True
        if time.monotonic() >= deadline:
            return False
        if not asked:
            asked = True
            try:
                if sys.platform == "win32":
                    _windows_api()[0].SetForegroundWindow(window.handle)
                elif sys.platform == "darwin":
                    _activate_macos(window)
                else:
                    _activate_x11(window)
            except Exception:
                return False
        time.sleep(0.03)


# --- Windows ---------------------------------------------------------------


def _windows_api() -> tuple[Any, Any]:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")  # type: ignore[attr-defined]
    kernel32 = ctypes.WinDLL("kernel32")  # type: ignore[attr-defined]
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]  # fmt: skip
    return user32, kernel32


def _read_windows() -> FocusedWindow:
    return _describe_windows(_windows_api()[0].GetForegroundWindow())


def _windows_at(x: int, y: int) -> FocusedWindow:
    from ctypes import wintypes

    user32 = _windows_api()[0]
    part = user32.WindowFromPoint(wintypes.POINT(x, y))
    return _describe_windows(user32.GetAncestor(part, 2) or part if part else None)  # 2: GA_ROOT


def _describe_windows(hwnd: Any) -> FocusedWindow:
    import ctypes
    from ctypes import wintypes

    user32, kernel32 = _windows_api()
    if not hwnd:
        return FocusedWindow()
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    window_class = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, window_class, 256)
    app = ""
    process = kernel32.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
    if process:
        try:
            path, size = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
            if kernel32.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(size)):
                app = path.value.replace("/", "\\").rsplit("\\", 1)[-1]
        finally:
            kernel32.CloseHandle(process)
    return FocusedWindow(app=app, window_class=window_class.value, pid=pid.value, handle=hwnd)


# --- macOS -----------------------------------------------------------------


def _read_macos() -> FocusedWindow:
    from AppKit import NSWorkspace  # type: ignore[import-not-found]

    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    if app is None:
        return FocusedWindow()
    pid = int(app.processIdentifier())
    path = app.executableURL().path() if app.executableURL() is not None else ""
    return FocusedWindow(
        app=str(app.localizedName() or ""),
        names=(str(app.bundleIdentifier() or ""), os.path.basename(str(path or ""))),
        pid=pid,
        handle=pid,
    )


def _activate_macos(window: FocusedWindow) -> None:
    from AppKit import NSRunningApplication  # type: ignore[import-not-found]

    app = NSRunningApplication.runningApplicationWithProcessIdentifier_(window.pid)
    if app is not None:
        app.activateWithOptions_(1 << 1)  # NSApplicationActivateIgnoringOtherApps


# --- Linux (X11) -----------------------------------------------------------


def _x11_property(display: Any, window: Any, name: str) -> Any:
    from Xlib import X

    found = window.get_full_property(display.intern_atom(name), X.AnyPropertyType)
    return found.value[0] if found is not None and len(found.value) else None


def _read_x11() -> FocusedWindow:
    from Xlib import X
    from Xlib.display import Display

    display = Display()
    try:
        root = display.screen().root
        window_id = _x11_property(display, root, "_NET_ACTIVE_WINDOW")
        if window_id:
            window = display.create_resource_object("window", window_id)
        else:  # no window manager
            window = display.get_input_focus().focus
            if window == X.PointerRoot:  # keys go to the window under the mouse
                window = root.query_pointer().child
            if isinstance(window, int) or not window:
                return FocusedWindow()
        while True:  # the focus may be on a child of the window that carries the name
            names = window.get_wm_class()
            if names or window.id == root.id:
                break
            window = window.query_tree().parent
            if not window:
                return FocusedWindow()
        return _describe_x11(display, window, names)
    finally:
        display.close()


def _x11_at(x: int, y: int) -> FocusedWindow:
    from Xlib.display import Display

    display = Display()
    try:
        window = root = display.screen().root
        while window := window.translate_coords(root, x, y).child:  # from the frame inwards
            if names := window.get_wm_class():
                return _describe_x11(display, window, names)
        return FocusedWindow()
    finally:
        display.close()


def _describe_x11(display: Any, window: Any, names: Any) -> FocusedWindow:
    if not names:
        return FocusedWindow()
    return FocusedWindow(
        app=names[-1],
        names=tuple(names),
        pid=int(_x11_property(display, window, "_NET_WM_PID") or 0),
        handle=window.id,
    )


def _activate_x11(window: FocusedWindow) -> None:
    from Xlib import X
    from Xlib.display import Display
    from Xlib.protocol import event

    display = Display()
    try:
        root = display.screen().root
        target = display.create_resource_object("window", window.handle)
        if _x11_property(display, root, "_NET_ACTIVE_WINDOW") is None:
            target.set_input_focus(X.RevertToParent, X.CurrentTime)
        else:
            message = event.ClientMessage(
                window=target,
                client_type=display.intern_atom("_NET_ACTIVE_WINDOW"),
                data=(32, [2, X.CurrentTime, 0, 0, 0]),  # 2: asked for by the user
            )
            mask = X.SubstructureRedirectMask | X.SubstructureNotifyMask
            root.send_event(message, event_mask=mask)
        display.sync()
    finally:
        display.close()
