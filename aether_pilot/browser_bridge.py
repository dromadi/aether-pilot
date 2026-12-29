"""Chrome DevTools Protocol (CDP) Browser Bridge for Aether Pilot v2.0.

Connects directly to Chrome, Microsoft Edge, Brave, or Chromium over local CDP
(`127.0.0.1:9222`) to provide:
- 100% exact DOM interactive element indexing (`data-aether-id`)
- Zero-mouse-hijack DOM clicking (even on tiny or scrolled elements)
- React / Vue / Next.js compatible native input typing
- Direct clean page text reading & safe URL navigation
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from aether_pilot.audit_log import enforce_private_permissions

_ALLOWED_CDP_HOSTS = {"127.0.0.1", "localhost", "::1"}
_ALLOWED_NAV_SCHEMES = {"http", "https"}
_SENSITIVE_ENV_KEYS = {
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENROUTER_API_KEY",
}


class BrowserBridgeError(RuntimeError):
    """Raised when a CDP browser connection, security check, or DOM action fails."""


@dataclass(frozen=True)
class DOMElement:
    """An interactive DOM node indexed inside the active browser tab."""

    dom_id: int
    tag: str
    role: str
    label: str
    input_type: str = ""
    href: str = ""
    value: str = ""
    editable: bool = False


@dataclass
class DOMSnapshot:
    """Live DOM state of the active CDP browser tab."""

    url: str = ""
    title: str = ""
    elements: list[DOMElement] = field(default_factory=list)

    @property
    def by_id(self) -> dict[int, DOMElement]:
        return {el.dom_id: el for el in self.elements}

    def get(self, dom_id: int) -> Optional[DOMElement]:
        return self.by_id.get(int(dom_id))

    def format_for_prompt(self, max_items: int = 60) -> str:
        if not self.url and not self.elements:
            return ""
        lines = [
            f"LIVE BROWSER CDP BRIDGE (title='{self.title[:70]}' · url='{self.url[:100]}' — "
            "100% exact DOM control without moving mouse; prefer `browser_click`, `browser_type`, `browser_navigate`, `browser_read`):"
        ]
        for el in self.elements[:max_items]:
            kind = f"{el.tag}[{el.input_type}]" if el.input_type else (el.role or el.tag)
            val_part = f" val='{el.value[:28]}'" if el.value else ""
            href_part = f" -> {el.href[:45]}" if el.href else ""
            edit_tag = " [editable]" if el.editable else ""
            lines.append(
                f"  [dom #{el.dom_id}] {kind} \"{el.label[:70]}\"{val_part}{edit_tag}{href_part}"
            )
        return "\n".join(lines)


def validate_cdp_endpoint(host: str, port: int) -> tuple[str, int]:
    cleaned_host = (host or "127.0.0.1").strip().lower()
    if cleaned_host not in _ALLOWED_CDP_HOSTS:
        raise BrowserBridgeError(
            f"Refusing non-loopback CDP host {host!r}; only localhost/127.0.0.1 is allowed."
        )
    if not (1024 <= int(port) <= 65535):
        raise BrowserBridgeError(f"Invalid CDP port {port}; expected 1024..65535.")
    return cleaned_host, int(port)


def validate_browser_url(url: str) -> str:
    """Validate navigation URL, auto-prefixing https:// and blocking XSS/local-file schemes."""
    raw = (url or "").strip()
    if not raw:
        raise BrowserBridgeError("Browser navigation URL cannot be empty.")
    if raw == "about:blank":
        return raw

    # Auto-prefix bare domain names like "github.com" while rejecting dangerous schemes
    if "://" not in raw and not raw.lower().startswith(("javascript:", "data:", "vbscript:", "file:", "about:", "chrome:")):
        host = re.split(r"[/:?#]", raw, maxsplit=1)[0].lower()
        raw = ("http://" if host in ("localhost", "127.0.0.1") else "https://") + raw

    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _ALLOWED_NAV_SCHEMES:
        raise BrowserBridgeError(
            f"Blocked unsafe browser URL scheme {scheme!r} (only http:// and https:// are allowed)."
        )
    if not parsed.netloc:
        raise BrowserBridgeError(f"Invalid browser URL missing hostname: {url!r}")
    return raw


_PORT_NOTE = "aether-pilot-port"  # in the browser profile: the port it was opened with


def find_chromium_binary() -> Optional[str]:
    """Locate an installed Chrome, Edge, Brave, or Chromium executable."""
    for name in (
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
        "microsoft-edge",
        "brave-browser",
    ):
        found = shutil.which(name)
        if found:
            return found

    candidates: list[Path] = []
    if sys.platform == "darwin":
        candidates.extend(
            [
                Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
                Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
                Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
            ]
        )
    elif os.name == "nt":
        roots = [
            os.getenv("PROGRAMFILES", r"C:\Program Files"),
            os.getenv("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.getenv("LOCALAPPDATA", ""),
        ]
        rel_paths = [
            r"Google\Chrome\Application\chrome.exe",
            r"Microsoft\Edge\Application\msedge.exe",
            r"BraveSoftware\Brave-Browser\Application\brave.exe",
        ]
        for r in roots:
            if r:
                for rel in rel_paths:
                    candidates.append(Path(r) / rel)

    for path in candidates:
        if path.exists():
            return str(path)
    return None


# Read-only DOM indexer script injected via Runtime.evaluate
_DOM_INDEX_JS = r"""
(() => {
  const selectors = [
    'a[href]', 'button', 'input', 'textarea', 'select', 'summary',
    '[role="button"]', '[role="link"]', '[role="tab"]', '[role="menuitem"]',
    '[role="checkbox"]', '[role="combobox"]', '[role="textbox"]',
    '[contenteditable="true"]'
  ].join(',');
  // Drop ids from earlier snapshots: a stale duplicate would make a click hit the wrong node
  document.querySelectorAll('[data-aether-id]').forEach(n => n.removeAttribute('data-aether-id'));
  const nodes = Array.from(document.querySelectorAll(selectors));
  const items = [];
  let nextId = 1;

  for (const el of nodes) {
    if (items.length >= 65) break;
    if (el.disabled || el.getAttribute('aria-hidden') === 'true') continue;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) continue;
    const rect = el.getBoundingClientRect();
    if (rect.width < 3 || rect.height < 3) continue;
    if (rect.bottom < 0 || rect.top > window.innerHeight * 1.5) continue;

    const tag = el.tagName.toLowerCase();
    const role = (el.getAttribute('role') || '').toLowerCase();
    const inputType = tag === 'input' ? (el.getAttribute('type') || 'text').toLowerCase() : '';
    if (inputType === 'hidden') continue;

    const editable = (
      tag === 'textarea' ||
      tag === 'select' ||
      el.isContentEditable ||
      role === 'textbox' ||
      (tag === 'input' && !['button', 'submit', 'reset', 'checkbox', 'radio', 'file', 'image'].includes(inputType))
    );

    let label = (
      el.getAttribute('aria-label') ||
      el.getAttribute('placeholder') ||
      (editable ? '' : el.innerText || el.value) ||
      el.getAttribute('title') ||
      el.getAttribute('name') ||
      (inputType === 'password' ? '' : el.innerText || el.value) ||
      ''
    ).replace(/\s+/g, ' ').trim();

    if (!label && tag === 'input' && el.id) {
      const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (lbl) label = lbl.innerText.replace(/\s+/g, ' ').trim();
    }
    if (!label && !editable) continue;

    const id = nextId++;
    el.setAttribute('data-aether-id', String(id));
    items.push({
      dom_id: id,
      tag: tag,
      role: role,
      label: (label || inputType || tag).slice(0, 90),
      input_type: inputType,
      href: tag === 'a' ? (el.getAttribute('href') || '').slice(0, 120) : '',
      value: (editable && inputType !== 'password' && el.value) ? String(el.value).slice(0, 50) : '',
      editable: editable
    });
  }
  return { url: location.href, title: document.title || '', elements: items };
})()
"""


class BrowserCDPBridge:
    """Async Chrome DevTools Protocol client for zero-mouse-hijack browser automation."""

    LAUNCH_TIMEOUT = 30.0

    def __init__(self, host: str = "127.0.0.1", port: int = 9222) -> None:
        self.host, self.port = validate_cdp_endpoint(host, port)
        self._proc: Optional[subprocess.Popen] = None

    @property
    def http_base(self) -> str:
        return f"http://{self.host}:{self.port}"

    async def probe_active_page_ws(self, timeout: float = 0.35) -> Optional[str]:
        """Return the WebSocket debugger URL of the active browser tab, or None if unavailable."""
        try:
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
                resp = await client.get(f"{self.http_base}/json/list")
                if resp.status_code != 200:
                    return None
                targets = resp.json()
        except Exception:
            return None

        if not isinstance(targets, list):
            return None

        for target in targets:
            if not isinstance(target, dict):
                continue
            if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
                url = str(target.get("url") or "")
                if not url.startswith("devtools://"):
                    return str(target["webSocketDebuggerUrl"])
        return None

    @staticmethod
    def _profile_dir() -> Path:
        return Path.home() / ".aether-pilot" / "browser-profile"

    async def _find_open_browser(self) -> Optional[str]:
        """Return the page of a browser that Aether Pilot opened, also on another port.

        A profile can be open only once: a second launch would hand its page to the first
        browser and end, and `self.port` would never answer.
        """
        ws_url = await self.probe_active_page_ws(timeout=0.5)
        if ws_url:
            return ws_url
        try:
            noted = int((self._profile_dir() / _PORT_NOTE).read_text(encoding="ascii"))
        except (OSError, ValueError):
            return None
        configured, self.port = self.port, noted
        if noted != configured:
            ws_url = await self.probe_active_page_ws(timeout=0.5)
        if not ws_url:
            self.port = configured
        return ws_url

    async def launch_browser(self, start_url: str = "about:blank") -> str:
        """Launch a local Chromium browser with CDP enabled on `self.port`."""
        safe_url = validate_browser_url(start_url)
        existing_ws = await self._find_open_browser()
        if existing_ws:
            return existing_ws

        binary = find_chromium_binary()
        if not binary:
            raise BrowserBridgeError(
                "No Chromium browser (Chrome, Edge, Brave, or Chromium) found on this machine."
            )

        profile_dir = self._profile_dir()
        profile_dir.mkdir(parents=True, exist_ok=True)
        enforce_private_permissions(profile_dir, is_dir=True)

        sanitized_env = {k: v for k, v in os.environ.items() if k not in _SENSITIVE_ENV_KEYS}
        cmd = [
            binary,
            f"--remote-debugging-port={self.port}",
            f"--remote-allow-origins=http://{self.host}:{self.port}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            safe_url,
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=sanitized_env,
        )

        # A first start with a new profile can take over 10 seconds on a slow machine
        deadline = time.monotonic() + self.LAUNCH_TIMEOUT
        handed_over = False
        while time.monotonic() < deadline:
            await asyncio.sleep(0.3)
            ws_url = await self.probe_active_page_ws(timeout=0.5)
            if ws_url:
                (profile_dir / _PORT_NOTE).write_text(str(self.port), encoding="ascii")
                return ws_url
            if not handed_over and self._proc.poll() == 0:
                handed_over = True
                deadline = min(deadline, time.monotonic() + 8)

        if handed_over:
            raise BrowserBridgeError(
                "Aether Pilot's browser window is already open, but cannot be controlled. "
                "Close that window, then try again."
            )
        raise BrowserBridgeError(
            f"Launched {Path(binary).name}, but CDP port {self.port} did not respond within "
            f"{self.LAUNCH_TIMEOUT:.0f}s."
        )

    async def _eval_js(self, expression: str, ws_url: Optional[str] = None) -> Any:
        target_ws = ws_url or await self.probe_active_page_ws(timeout=0.8)
        if not target_ws:
            raise BrowserBridgeError(
                f"No CDP browser connected on {self.host}:{self.port}. "
                "Use `browser_navigate` or launch Chrome/Edge with `--remote-debugging-port=9222`."
            )
        return await self._cdp_call(
            target_ws,
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True,
            },
        )

    async def _cdp_call(self, ws_url: str, method: str, params: dict[str, Any]) -> Any:
        try:
            import websockets
        except ImportError as exc:
            raise BrowserBridgeError(
                "Browser CDP Bridge requires 'websockets'. Run: pip install 'aether-pilot[live]'"
            ) from exc

        req_id = 1
        try:
            async with websockets.connect(
                ws_url, max_size=8 * 1024 * 1024, proxy=None  # always this machine
            ) as ws:
                await ws.send(json.dumps({"id": req_id, "method": method, "params": params}))
                while True:
                    raw = await asyncio.wait_for(ws.recv(), timeout=12.0)
                    msg = json.loads(raw)
                    if msg.get("id") != req_id:
                        continue
                    if "error" in msg:
                        raise BrowserBridgeError(f"CDP {method} error: {msg['error']}")
                    result = msg.get("result") or {}
                    if "exceptionDetails" in result:
                        raise BrowserBridgeError(
                            f"DOM JS exception: {result['exceptionDetails']}"
                        )
                    inner = result.get("result")
                    if isinstance(inner, dict) and "value" in inner:
                        return inner["value"]
                    return result
        except BrowserBridgeError:
            raise
        except Exception as exc:
            raise BrowserBridgeError(f"CDP WebSocket failed ({method}): {exc}") from exc

    async def capture_dom_snapshot(self) -> DOMSnapshot:
        """Return an indexed DOMSnapshot if a CDP browser tab is active, else empty."""
        ws_url = await self.probe_active_page_ws(timeout=0.35)
        if not ws_url:
            return DOMSnapshot()
        try:
            val = await self._eval_js(_DOM_INDEX_JS, ws_url=ws_url)
        except Exception:
            return DOMSnapshot()
        return parse_dom_snapshot_dict(val)

    async def navigate(self, url: str, launch_if_needed: bool = True) -> str:
        safe_url = validate_browser_url(url)
        ws_url = await self._find_open_browser()
        if not ws_url:
            if not launch_if_needed:
                raise BrowserBridgeError(f"No CDP browser running on port {self.port}.")
            await self.launch_browser(start_url=safe_url)
            await self.wait_until_loaded()
            return f"Launched browser and navigated to {safe_url}"

        res = await self._cdp_call(ws_url, "Page.navigate", {"url": safe_url})
        if isinstance(res, dict) and res.get("errorText"):
            raise BrowserBridgeError(f"Could not open {safe_url}: {res['errorText']}")
        await self.wait_until_loaded()
        return f"Navigated browser to {safe_url}"

    async def wait_until_loaded(self, timeout: float = 5.0) -> None:
        """Wait for the page to load, but not for slow images once it can be used."""
        started = time.monotonic()
        while (elapsed := time.monotonic() - started) < timeout:
            ws_url = await self.probe_active_page_ws(timeout=0.5)
            if not ws_url:
                return
            try:
                state = await self._eval_js("document.readyState", ws_url=ws_url)
            except BrowserBridgeError:
                state = "loading"  # between two pages
            if state == "complete" or (state == "interactive" and elapsed >= 0.8):
                return
            await asyncio.sleep(0.05)

    async def describe_selector(self, selector: str) -> str:
        """Return the real label of the node a CSS selector matches ("" when unavailable)."""
        js = f"""
        (() => {{
          const el = {_build_dom_lookup_js(dom_id=None, selector=selector)};
          if (!el) return '';
          return [el.getAttribute('aria-label'), el.innerText, el.tagName === 'INPUT' &&
            ['button', 'submit', 'reset'].includes(el.type) ? el.value : '',
            el.getAttribute('title'), el.getAttribute('href')]
            .filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim().slice(0, 200);
        }})()
        """
        try:
            res = await self._eval_js(js)
        except BrowserBridgeError:
            return ""
        return res if isinstance(res, str) else ""

    async def click_dom(self, dom_id: Optional[int] = None, selector: str = "") -> str:
        target_expr = _build_dom_lookup_js(dom_id=dom_id, selector=selector)
        js = f"""
        (() => {{
          const el = {target_expr};
          if (!el) return {{ ok: false, error: 'DOM element not found' }};
          el.scrollIntoView({{ block: 'center', inline: 'center', behavior: 'instant' }});
          const prevOutline = el.style.outline;
          el.style.outline = '3px solid #38BDF8';
          setTimeout(() => {{ el.style.outline = prevOutline; }}, 550);
          el.focus();
          el.click();
          const lbl = (el.getAttribute('aria-label') || el.innerText || el.value || el.tagName).trim().slice(0, 60);
          return {{ ok: true, label: lbl }};
        }})()
        """
        res = await self._eval_js(js)
        if not isinstance(res, dict) or not res.get("ok"):
            err = res.get("error") if isinstance(res, dict) else "unknown error"
            raise BrowserBridgeError(f"Browser DOM click failed: {err}")
        return f"Clicked DOM element '{res.get('label', '')}'"

    async def type_dom(
        self,
        text: str,
        dom_id: Optional[int] = None,
        selector: str = "",
        clear_before: bool = True,
        press_enter: bool = False,
    ) -> str:
        target_expr = _build_dom_lookup_js(dom_id=dom_id, selector=selector)
        text_json = json.dumps(text)
        clear_js = "true" if clear_before else "false"
        enter_js = "true" if press_enter else "false"

        js = f"""
        (() => {{
          const el = {target_expr};
          if (!el) return {{ ok: false, error: 'DOM input element not found' }};
          el.scrollIntoView({{ block: 'center', inline: 'center', behavior: 'instant' }});
          el.focus();
          const incoming = {text_json};
          const clearFirst = {clear_js};
          if (el.tagName === 'SELECT') {{
            const want = incoming.trim().toLowerCase();
            const opts = Array.from(el.options);
            const opt = opts.find(o => o.value.toLowerCase() === want || o.text.trim().toLowerCase() === want)
              || opts.find(o => want && o.text.toLowerCase().includes(want));
            if (!opt) return {{ ok: false, error: 'No matching option in dropdown' }};
            el.value = opt.value;
          }} else if (el.isContentEditable) {{
            el.innerText = clearFirst ? incoming : (el.innerText + incoming);
          }} else {{
            const nextVal = clearFirst ? incoming : ((el.value || '') + incoming);
            const proto = el.tagName === 'TEXTAREA'
              ? window.HTMLTextAreaElement.prototype
              : window.HTMLInputElement.prototype;
            const desc = Object.getOwnPropertyDescriptor(proto, 'value');
            if (desc && desc.set) desc.set.call(el, nextVal);
            else el.value = nextVal;
          }}
          el.dispatchEvent(new Event('input', {{ bubbles: true }}));
          el.dispatchEvent(new Event('change', {{ bubbles: true }}));
          if ({enter_js}) {{
            const evInit = {{ key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true }};
            const proceed = el.dispatchEvent(new KeyboardEvent('keydown', evInit));
            el.dispatchEvent(new KeyboardEvent('keyup', evInit));
            // A page that handled Enter itself cancels the event; submitting too would send twice
            if (proceed && el.form && typeof el.form.requestSubmit === 'function') {{
              try {{ el.form.requestSubmit(); }} catch (e) {{}}
            }}
          }}
          return {{ ok: true }};
        }})()
        """
        res = await self._eval_js(js)
        if not isinstance(res, dict) or not res.get("ok"):
            err = res.get("error") if isinstance(res, dict) else "unknown error"
            raise BrowserBridgeError(f"Browser DOM type failed: {err}")
        return f"Typed {len(text)} chars into browser DOM element"

    async def read_page_text(self, max_chars: int = 1500) -> str:
        limit = max(200, min(6000, int(max_chars)))
        js = f"""
        (() => {{
          const body = document.body ? document.body.innerText : '';
          return {{
            title: document.title || '',
            url: location.href,
            text: body.replace(/\\n{{3,}}/g, '\\n\\n').trim().slice(0, {limit})
          }};
        }})()
        """
        res = await self._eval_js(js)
        if not isinstance(res, dict):
            return ""
        return f"Title: {res.get('title', '')}\nURL: {res.get('url', '')}\n\n{res.get('text', '')}".strip()

    def close(self) -> None:
        # Leave user's browser window open unless we want to detach; just drop handle cleanly
        self._proc = None


def _build_dom_lookup_js(dom_id: Optional[int], selector: str) -> str:
    if dom_id is not None:
        return f'document.querySelector(\'[data-aether-id="{int(dom_id)}"]\')'
    cleaned = (selector or "").strip()
    if not cleaned:
        raise BrowserBridgeError("Either `dom_id` or CSS `selector` is required.")
    return f"document.querySelector({json.dumps(cleaned)})"


def parse_dom_snapshot_dict(raw: Any) -> DOMSnapshot:
    if not isinstance(raw, dict):
        return DOMSnapshot()
    items = raw.get("elements") or []
    elements: list[DOMElement] = []
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict) or "dom_id" not in item:
                continue
            elements.append(
                DOMElement(
                    dom_id=int(item["dom_id"]),
                    tag=str(item.get("tag") or "div"),
                    role=str(item.get("role") or ""),
                    label=str(item.get("label") or ""),
                    input_type=str(item.get("input_type") or ""),
                    href=str(item.get("href") or ""),
                    value=str(item.get("value") or ""),
                    editable=bool(item.get("editable")),
                )
            )
    return DOMSnapshot(
        url=str(raw.get("url") or ""),
        title=str(raw.get("title") or ""),
        elements=elements,
    )
