"""Safety guardrails for Aether Pilot v2.0.

Implements Skydive-inspired human-in-the-loop safety:
- Risk classification (SAFE / CONFIRM / BLOCKED) across Vision UI, Native Accessibility
  UI, Browser CDP DOM, Hotkey, Shell, MCP, and Type actions
- Ground-truth OS Accessibility / DOM label verification (defeating spoofed LLM labels)
- Where the keys land (`Scene`): Enter in a terminal runs a program, in a chat box it does not
- Aether Pilot's own windows are off limits: Settings and Allow belong to the user
- Unsafe browser URL scheme blocking (`javascript:`, `file://`, `data:`)
- Double-Esc emergency stop & Mouse-takeover detector
"""

from __future__ import annotations

import json
import math
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from aether_pilot.actions import (
    MODIFIERS,
    BrowserClickAction,
    BrowserNavigateAction,
    BrowserTypeAction,
    CallMCPAction,
    ClickAction,
    ClickElementAction,
    ClipboardAction,
    DoubleClickAction,
    DragAction,
    HotkeyAction,
    LongPressAction,
    PilotAction,
    RightClickAction,
    RunShellAction,
    ScrollAction,
    TypeAction,
    TypeElementAction,
    canonical_key,
)
from aether_pilot.browser_bridge import BrowserBridgeError, validate_browser_url
from aether_pilot.focus import WindowKind
from aether_pilot.typed_lines import enters_text, pastes, pressed_keys, submits


class RiskLevel(str, Enum):
    SAFE = "safe"
    CONFIRM = "confirm"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class SafetyVerdict:
    level: RiskLevel
    reason: str = ""


@dataclass(frozen=True)
class Scene:
    """What the action would land on, read from the system and never taken from the model."""

    own_window: bool = False  # Aether Pilot itself
    kind: WindowKind = WindowKind.UNKNOWN  # of the window that has the keyboard
    app: str = ""
    focused_control: str = ""  # what Enter or Space would press
    typed: tuple[str, ...] = ()  # by the agent since the last Enter, one part per field
    unsure: bool = False  # there may be more on the line
    clipboard: str = ""  # what the agent itself copied


_BLANK_RUN = re.compile(r"[^\S\n]{9,}")
_EMPTY_LINES = re.compile(r"\n(?:[^\S\n]*\n){2,}")
_LOOKS_BLANK = "\u115f\u1160\u2800\u3164\uffa0"  # letters and symbols that show nothing


def visible_text(text: str) -> str:
    """Text for a permission question: nothing in it may be invisible or push the rest away."""
    text = text.replace("\r\n", "\n").replace("\t", "    ")
    shown = "".join(
        f"⟨U+{ord(ch):04X}⟩"
        if ch != "\n" and (ch in _LOOKS_BLANK or unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp"))
        else ch
        for ch in text
    )
    shown = _EMPTY_LINES.sub(lambda m: f"\n⟨{m.group().count(chr(10)) - 1} empty lines⟩\n", shown)
    return _BLANK_RUN.sub(lambda m: f" ⟨{len(m.group())} spaces⟩ ", shown).strip()


# Shell patterns that are unconditionally blocked (destructive OS/disk wipes & secret theft)
_DESTRUCTIVE_PATTERNS = [
    re.compile(
        r"\brm\b(?=.*(?:-[a-zA-Z]*r|--recursive))(?=.*(?:-[a-zA-Z]*f|--force)).*(?:\s/(?:\s|$|[a-z]+)|--no-preserve-root|\s~|\s\*)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:(?:mkfs(?:\.[a-z0-9]+)?|wipefs|format-volume|cipher\s+/w|init\s+[06])\b"
        r"|dd\s+(?:\w+=\S+\s+)*if=|format\s+[a-z]:(?=\s*(?:/|$)))",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:rd|rmdir)(?:\s+/[sq]){2}\s+[a-z]:(?:\\|\s|$)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\.aether-pilot[/\\]+(?:config\b[^/\\]*json|\.env\b)",  # they hold the API keys
        re.IGNORECASE,
    ),
    re.compile(r":\(\)\s*\{\s*:\|:\s*&\s*\};:"),  # fork bomb
]

_POWER_WORDS = r"(?:shutdown|reboot|poweroff|halt)(?:\.exe)?"

# `run_shell` commands: any mention of a power command is blocked
_BLOCKED_SHELL_PATTERNS = [
    *_DESTRUCTIVE_PATTERNS,
    re.compile(rf"\b{_POWER_WORDS}\b", re.IGNORECASE),
]

# Typed text may be ordinary prose ("unit 3 shutdown schedule"), so power words are
# blocked only where they read as a command: with a flag, or standing alone.
_BLOCKED_TYPED_PATTERNS = [
    *_DESTRUCTIVE_PATTERNS,
    re.compile(rf"\b{_POWER_WORDS}\s+(?:--?[a-z]|/[a-z]\b|now\b|\+\d)", re.IGNORECASE),
    re.compile(
        rf"(?:^|[;&|\n]|\b(?:sudo|doas|systemctl|cmd(?:\.exe)?\s+/c|-c|-command)\s+[\"']?)"
        rf"\s*{_POWER_WORDS}\s*(?:$|[;&|\n\"'])",
        re.IGNORECASE,
    ),
]

# Shell patterns that require explicit human confirmation
_CONFIRM_SHELL_PATTERNS = [
    re.compile(
        r"\b(rm|del|rmdir|remove-item|sudo|su|chmod|chown|kill|pkill|taskkill|git\s+push|git\s+reset|reg\s+delete)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(curl|wget|Invoke-WebRequest)\b.*\|\s*(sh|bash|zsh|pwsh|powershell)",
        re.IGNORECASE,
    ),
    # A program that runs or fetches code, followed by an option, a path or an address
    re.compile(
        r"\b(?:powershell|pwsh|cmd|bash|sh|zsh|python3?|py|node|perl|ruby|php|wscript|cscript|mshta"
        r"|rundll32|regsvr32|certutil|bitsadmin|msiexec|schtasks|wmic|osascript|curl|wget|iwr|irm"
        r"|iex|invoke-\w+|start-\w+|nc|ncat|ssh|scp)(?:\.exe)?\s+(?!\d+(?:\.\d+)*\b)\S*[-/.:\\\"'($]",
        re.IGNORECASE,
    ),
    re.compile(r"\bnet\s+(?:user|localgroup)\b|\breg\s+add\b", re.IGNORECASE),
    # In an address bar these run a script inside the open page
    re.compile(r"^\s*(?:javascript:|vbscript:|data:text/)", re.IGNORECASE),
]

# Start menus, Run boxes and address bars mostly get a program name ("notepad") or a web
# address. Anything with options, a path or shell syntax is a command.
_WEB_ADDRESS_RE = re.compile(r"^\s*(?:https?://)?[\w-]+(?:\.[\w-]+)+(?::\d+)?(?:[/?#][^\s\"'`|<>]*)?\s*$")
_LAUNCH_COMMAND_RE = re.compile(
    r"[|&;<>^%$`\"\\\n]|(?:^|\s)-{1,2}\w|\s/\w|(?:^|\s)[a-z]:|^\s*[/~]|^\s*(?!https?:|ms-settings:)[\w-]+:"
    r"|\.(?:exe|msi|bat|cmd|com|ps1|vbs|js|scr|hta|jar|lnk|sh)\b",
    re.IGNORECASE,
)


def _is_launch_command(text: str) -> bool:
    if _WEB_ADDRESS_RE.match(text) and not re.search(r"\.(?:exe|bat|cmd|ps1|msi)\s*$", text, re.I):
        return False
    return bool(_LAUNCH_COMMAND_RE.search(text)) or _is_command_like(text)


def _is_command_like(text: str) -> bool:
    return any(pat.search(text) for pat in _CONFIRM_SHELL_PATTERNS)


# UI button/target labels that represent irreversible or sensitive actions
_RISKY_UI_KEYWORDS = (
    "delete",
    "remove",
    "erase",
    "destroy",
    "permanently",
    "uninstall",
    "revoke",
    "send",
    "submit",
    "publish",
    "deploy",
    "purchase",
    "checkout",
    "transfer",
    "confirm order",
    "place order",
    "factory reset",
    "hapus",
    "kirim",
    "bayar",
    "belanja",
    "publikasikan",
)

# Short keywords matched as whole words so "Information" or "Payload" is not flagged
_RISKY_UI_WORDS_RE = re.compile(r"\b(?:pay|format)\b", re.IGNORECASE)

# Buttons that spend money, lose data, give consent, change protection or start a program.
# Matched as whole words in short labels, so an article called "Which laptop should you buy
# this year?" stays an ordinary link.
_RISKY_BUTTON_RE = re.compile(
    r"\b(?:"
    # money
    r"buy|order now|place (?:your )?order|complete (?:your )?order|check ?out|subscribe|unsubscribe"
    r"|donate|withdraw(?:al)?|cash out|top[ -]?up|bid"
    r"|beli|pesan sekarang|buat pesanan|berlangganan|donasi|tarik (?:dana|tunai|saldo)|isi saldo"
    # losing data
    r"|(?:empty|clear) (?:the |all |your )?(?:trash|recycle bin|bin|cart|history|data|cache|cookies"
    r"|browsing data|everything)|clear all|move to (?:trash|bin)|reset|wipe|discard|overwrite"
    r"|replace (?:all|the file|file|existing)|force push|merge (?:pull |merge )?request"
    r"|merge branch|(?:squash|rebase) and merge"
    r"|kosongkan|bersihkan|buang|timpa|ganti semua|atur ulang|setel ulang|pindahkan ke sampah"
    # consent; not "I agree" and "Accept all", which are on every cookie banner
    r"|approve|authori[sz]e|allow(?! (?:all )?cookies)|grant|accept (?:invitation|invite|offer"
    r"|transfer|payment|request)|confirm(?! (?:new |your )?(?:password|e-?mail))"
    r"|sign (?:document|contract|transaction|message|and)|e-?sign"
    r"|setujui|konfirmasi(?! (?:kata sandi|sandi|password|e-?mail))|izinkan|otorisasi"
    r"|tanda ?tangani?|terima (?:undangan|tawaran|permintaan)"
    # accounts, protection and power
    r"|(?:close|deactivate) (?:my |your |this )?account|deactivate|disable|turn off|shut ?down"
    r"|restart|reboot|cancel (?:my |your |the )?(?:subscription|order|plan|membership|booking|payment)"
    r"|leave (?:group|server|team|organi[sz]ation)"
    r"|(?:tutup|nonaktifkan) akun|nonaktifkan|matikan|mulai ulang"
    r"|batalkan (?:langganan|pesanan|paket|pembayaran)|keluar dari (?:grup|tim|organisasi)"
    # programs
    r"|install|(?:run|keep|open|continue|proceed) anyway|run as administrator"
    r"|pasang|instal|tetap (?:jalankan|buka|simpan)|jalankan sebagai administrator"
    # speaking for the user
    r"|terbitkan"
    r")\b",
    re.IGNORECASE,
)
# Too common to flag inside a longer label
_RISKY_WHOLE_LABEL_RE = re.compile(
    r"\W*(?:post|reply|share|tweet|comment|sign|order|accept|replace|merge|run"
    r"|posting|balas|bagikan|komentar|terima|ganti|gabungkan|jalankan)(?: now| sekarang)?\W*",
    re.IGNORECASE,
)
_PROGRAM_FILE_RE = re.compile(
    r"\.(?:exe|msi|msix|bat|cmd|ps1|vbs|scr|hta|jar|reg|lnk|appimage|pkg|dmg|apk|command)\b",
    re.IGNORECASE,
)
_PASTE_LABEL_RE = re.compile(r"\b(?:paste|tempel)\b", re.IGNORECASE)
# Enter in such a field sends what was typed
_MESSAGE_FIELD_RE = re.compile(
    r"\b(?:message|reply|comment|tweet|post|pesan|balasan|balas|komentar)\b", re.IGNORECASE
)
_MAX_BUTTON_WORDS = 6


def _is_risky_label(*labels: str) -> bool:
    """Whether one of the names, one per line, belongs to a button that needs the user."""
    for label in "\n".join(labels).splitlines():
        lowered = label.lower()
        if any(kw in lowered for kw in _RISKY_UI_KEYWORDS) or _RISKY_UI_WORDS_RE.search(lowered):
            return True
        # The address of a link says where it goes, not what pressing it does
        words = [w for w in label.replace("_", " ").split() if not re.match(r"https?:|/|mailto:", w)]
        name = " ".join(words)
        find = _RISKY_BUTTON_RE.search if len(words) <= _MAX_BUTTON_WORDS else _RISKY_BUTTON_RE.match
        if find(name) or _RISKY_WHOLE_LABEL_RE.fullmatch(name) or _PROGRAM_FILE_RE.search(name):
            return True
        if ".aether-pilot" in lowered:
            return True  # Aether Pilot's own settings folder
    return False


# An MCP tool runs without asking only if its name says that it reads: "get_issue",
# "github_get_issue" or "git_status", but not "set_status" or "clear_list".
_READING_MCP_VERBS = {
    "get", "list", "read", "search", "find", "fetch", "describe", "show", "view", "lookup",
    "count", "check", "echo", "ping",
}  # fmt: skip
_CLEAR_MCP_VERBS = {"get", "fetch", "describe", "find", "lookup"}  # hardly ever nouns
_READING_MCP_NOUNS = {"status", "info", "help", "stat", "stats", "tree", "version", "ping"}
_CHANGING_MCP_WORDS = {
    "and", "or", "then", "set", "clear", "replace", "save", "run", "mark", "add", "in", "out",
}  # fmt: skip


def _mcp_words(name: str) -> list[str]:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)
    return [w for w in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if w]


def _mcp_tool_only_reads(server: str, tool: str) -> bool:
    if any(kw in tool.lower() for kw in _RISKY_MCP_KEYWORDS) or _CHANGING_MCP_WORDS & set(
        _mcp_words(tool)
    ):
        return False
    words = _mcp_words(re.split(r"[./:]", tool)[-1])  # "notes.read"
    # Many tools carry the name of their server in front
    own_name = "".join(_mcp_words(server))
    while len(words) > 1 and words[0] in own_name:
        words = words[1:]
    return bool(words) and (
        words[0] in _READING_MCP_VERBS
        or (len(words) > 1 and words[1] in _CLEAR_MCP_VERBS)
        or (len(words) == 1 and words[0] in _READING_MCP_NOUNS)
        or words == ["directory", "tree"]
    )


# None of these may be in the name of a tool that only reads
_RISKY_MCP_KEYWORDS = (
    "delete",
    "remove",
    "drop",
    "destroy",
    "write",
    "create",
    "update",
    "edit",
    "move",
    "rename",
    "exec",
    "shell",
    "run_command",
    "send",
    "publish",
    "merge",
    "push",
    "transfer",
    "pay",
    "insert",
    "truncate",
    "reset",
    "kill",
    "install",
    "upload",
    "post",
    "commit",
    "sql",
)

# Risky keyboard shortcuts
_RISKY_HOTKEYS = {
    frozenset({"alt", "f4"}),
    frozenset({"cmd", "q"}),
    frozenset({"command", "q"}),
    frozenset({"ctrl", "alt", "delete"}),
    frozenset({"shift", "delete"}),
    frozenset({"command", "backspace"}),
    frozenset({"cmd", "backspace"}),
    frozenset({"command", "option", "backspace"}),
    # Sends the message or form in most programs
    frozenset({"ctrl", "enter"}),
    frozenset({"cmd", "enter"}),
    frozenset({"command", "enter"}),
    # Developer tools run any code as the user of the open page
    *(frozenset({"ctrl", "shift", key}) for key in "ijc"),
    *(frozenset({cmd, alt, key}) for cmd in ("cmd", "command") for alt in ("option", "alt") for key in "ijcu"),
}

# With a modifier, these run the current line in a terminal or paste into it
_TERMINAL_RUN_KEYS = {"enter", "v", "insert", "j", "m", "o"}


_SYSTEM_KEYS = {
    "win", "volumeup", "volumedown", "volumemute", "playpause", "nexttrack", "prevtrack", "stop",
    "printscreen", "prtsc", "prtscr", "prntscrn",
}  # fmt: skip


def _is_system_shortcut(keys: frozenset[str]) -> bool:
    """Shortcuts that the system handles whichever window has the keyboard."""
    if keys in (
        frozenset({"alt", "tab"}),
        frozenset({"command", "tab"}),
        frozenset({"command", "space"}),
        frozenset({"alt", "f2"}),
        frozenset({"ctrl", "esc"}),
    ):
        return True
    return bool(keys & _SYSTEM_KEYS) and not keys & {"enter", "space"}


def _is_risky_hotkey(action: HotkeyAction) -> bool:
    written = frozenset(canonical_key(k) for k in action.keys)
    # An extra key does not make Alt+F4 harmless
    return any(risky <= written or risky <= pressed_keys(action) for risky in _RISKY_HOTKEYS)


class SafetyPolicy:
    """Evaluates whether an action can run automatically, needs confirmation, or is blocked."""

    def __init__(
        self,
        confirm_risky_actions: bool = True,
        allow_shell_tool: bool = False,
        click_approval_mode: bool = False,
    ) -> None:
        self.confirm_risky_actions = confirm_risky_actions
        self.allow_shell_tool = allow_shell_tool
        self.click_approval_mode = click_approval_mode

    def evaluate(
        self, action: PilotAction, resolved_label: str = "", scene: Scene = Scene()
    ) -> SafetyVerdict:
        """Evaluate an action, checking both model-claimed label and ground-truth OS/DOM label.

        `reason` is shown to the user. Its first line is the question; further lines are the
        exact text that would be run or typed.
        """
        # 0. Aether Pilot's own windows, whatever the settings say
        if scene.own_window and not self._ignores_own_window(action):
            return SafetyVerdict(
                RiskLevel.BLOCKED,
                "That belongs to Aether Pilot's own window, which only the user may use. "
                + (
                    "Click the window that should receive the keys first."
                    if pressed_keys(action) or enters_text(action)
                    else "Give the x and y of what should scroll."
                    if isinstance(action, ScrollAction) and action.x is None
                    else "If it covers something you need, ask the user to move it."
                ),
            )

        # 1. Shell commands: always check unconditional blocklist first
        if isinstance(action, RunShellAction):
            cmd = action.command.strip()
            for pat in _BLOCKED_SHELL_PATTERNS:
                if pat.search(cmd):
                    return SafetyVerdict(
                        RiskLevel.BLOCKED,
                        f"Destructive or restricted shell command blocked: {visible_text(cmd)}",
                    )
            if not self.allow_shell_tool:
                return SafetyVerdict(
                    RiskLevel.BLOCKED,
                    "Shell tool is disabled in settings. Enable 'Allow Shell Tool' to use it.",
                )
            if self.confirm_risky_actions:
                for pat in _CONFIRM_SHELL_PATTERNS:
                    if pat.search(cmd):
                        return SafetyVerdict(
                            RiskLevel.CONFIRM,
                            f"This shell command changes things. Run it?\n{visible_text(cmd)}",
                        )
                return SafetyVerdict(
                    RiskLevel.CONFIRM,
                    f"Run this shell command?\n{visible_text(cmd)}",
                )
            return SafetyVerdict(RiskLevel.SAFE)

        # 2. Browser navigation URL validation (`javascript:`, `file://`, `data:` blocked)
        if isinstance(action, BrowserNavigateAction):
            try:
                validate_browser_url(action.url)
            except BrowserBridgeError as exc:
                return SafetyVerdict(RiskLevel.BLOCKED, str(exc))
            return SafetyVerdict(RiskLevel.SAFE)

        # 3. Prevent typing or pasting destructive payloads
        if isinstance(
            action, (TypeAction, TypeElementAction, BrowserTypeAction, ClipboardAction)
        ):
            for pat in _BLOCKED_TYPED_PATTERNS:
                if pat.search(action.text):
                    return SafetyVerdict(
                        RiskLevel.BLOCKED,
                        "Blocked typing destructive/restricted command text.",
                    )

        if self.confirm_risky_actions:
            question = self._ask_about_keys(action, scene)
            if question:
                return SafetyVerdict(RiskLevel.CONFIRM, question)

        # 4. MCP tool calls: confirm mutating/destructive external tools
        if isinstance(action, CallMCPAction) and self.confirm_risky_actions:
            if not _mcp_tool_only_reads(action.server, action.tool):
                arguments = json.dumps(action.arguments, ensure_ascii=False, indent=2, default=str)
                return SafetyVerdict(
                    RiskLevel.CONFIRM,
                    f"Use the tool '{visible_text(f'{action.server}.{action.tool}')}' with this?\n"
                    + visible_text(arguments),
                )

        # Combine model label + real OS/Accessibility/DOM resolved label so spoofed labels fail closed
        claimed_label = getattr(action, "label", "") or ""
        effective_display = resolved_label or claimed_label
        selector = getattr(action, "selector", "") or ""
        combined_label_lower = f"{claimed_label} {resolved_label} {selector}".lower().strip()
        names = dict.fromkeys((effective_display or selector).splitlines())
        effective_display = visible_text(" / ".join(names))

        # 5. Strict Click Approval Mode
        if self.click_approval_mode and isinstance(
            action,
            (
                ClickAction,
                DoubleClickAction,
                RightClickAction,
                LongPressAction,
                DragAction,
                ClickElementAction,
                BrowserClickAction,
            ),
        ):
            target = effective_display or self._fallback_target_desc(action)
            return SafetyVerdict(
                RiskLevel.CONFIRM,
                f"Approve {action.type.value} on {target}",
            )

        if not self.confirm_risky_actions:
            return SafetyVerdict(RiskLevel.SAFE)

        # 6. Risky UI / Accessibility / Browser DOM click or submit targets
        if isinstance(
            action,
            (
                ClickAction,
                DoubleClickAction,
                RightClickAction,
                LongPressAction,
                ClickElementAction,
                TypeElementAction,
                BrowserClickAction,
                BrowserTypeAction,
            ),
        ):
            # For TypeElement/BrowserType, only flag label if press_enter submits it
            check_label = not isinstance(action, (TypeElementAction, BrowserTypeAction)) or action.press_enter
            if check_label and _is_risky_label(
                claimed_label, resolved_label, re.sub(r"[^\w\s]", " ", selector)
            ):
                return SafetyVerdict(
                    RiskLevel.CONFIRM,
                    f"Potentially irreversible UI action: '{effective_display}'",
                )

            # A click nobody can name (no model label, no OS/DOM label) fails closed
            if not combined_label_lower and not isinstance(
                action, (TypeElementAction, BrowserTypeAction)
            ):
                return SafetyVerdict(
                    RiskLevel.CONFIRM,
                    f"Unidentified click target: {self._fallback_target_desc(action)}",
                )

            # Enter in a chat box sends, just like its Send button
            if (
                isinstance(action, (TypeElementAction, BrowserTypeAction))
                and action.press_enter
                and _MESSAGE_FIELD_RE.search(resolved_label or claimed_label)
            ):
                return SafetyVerdict(
                    RiskLevel.CONFIRM,
                    f"Type this into '{effective_display}' and press Enter to send it?\n"
                    + visible_text(action.text),
                )

            # Terminals paste, and so run, with a right click or a menu entry
            if scene.kind == WindowKind.TERMINAL and (
                isinstance(action, RightClickAction)
                or getattr(action, "button", "") == "right"
                or _PASTE_LABEL_RE.search(combined_label_lower)
            ):
                return SafetyVerdict(
                    RiskLevel.CONFIRM,
                    f"Click in {visible_text(scene.app) or 'the terminal'}? It may paste and run the clipboard.",
                )

        # 7. Risky keyboard shortcuts
        if isinstance(action, HotkeyAction):
            if _is_risky_hotkey(action):
                combo = visible_text("+".join(action.keys))
                return SafetyVerdict(
                    RiskLevel.CONFIRM,
                    f"Confirm potentially disruptive hotkey: {combo}",
                )

        return SafetyVerdict(RiskLevel.SAFE)

    @staticmethod
    def _ignores_own_window(action: PilotAction) -> bool:
        return _is_system_shortcut(pressed_keys(action))

    @staticmethod
    def _ask_about_keys(action: PilotAction, scene: Scene) -> str:
        """The question to ask before these keys, or "" when they start or send nothing."""
        app = visible_text(scene.app) or "This window"
        runs_lines = scene.kind in (WindowKind.TERMINAL, WindowKind.EDITOR)
        why = (
            f"{app} can run commands."
            if scene.kind == WindowKind.EDITOR
            else f"{app} runs what is typed into it."
        )
        waiting = []
        typed = "\n".join(part for part in scene.typed if part)
        # Enter may submit one of the parts, or all of them if they are on the same line
        lines = (*scene.typed, "".join(scene.typed))
        if typed:
            waiting.append(f"Already typed there:\n{visible_text(typed)}")
        if scene.unsure and runs_lines:
            waiting.append("Something else may already be typed there. Look before you allow it.")

        def ask(question: str, *details: str) -> str:
            shown = "\n\n".join([*(d for d in details if d), *waiting])
            return f"{question}\n{shown}" if shown else question

        def is_command(line: str) -> bool:
            return _is_command_like(line) or (
                scene.kind == WindowKind.LAUNCHER and _is_launch_command(line)
            )

        keys = pressed_keys(action)
        if pastes(action) or isinstance(action, (TypeAction, TypeElementAction, BrowserTypeAction)):
            text = getattr(action, "text", "")
            if not text and scene.kind == WindowKind.TERMINAL:
                copied = f"The AI copied this:\n{visible_text(scene.clipboard)}" if scene.clipboard else ""
                return ask(f"{why} Paste the clipboard into it?", copied)
            text = text or scene.clipboard
            # A line break submits a line exactly like press_enter does
            if not (getattr(action, "press_enter", False) or submits(text)):
                return ""
            if runs_lines and not isinstance(action, BrowserTypeAction):
                return ask(f"{why} Type this and press Enter?", visible_text(text))
            clears_launcher = scene.kind == WindowKind.LAUNCHER and getattr(action, "clear_before", False)
            if clears_launcher:
                lines = ()
            # The new text may also have replaced what was there
            if is_command(text) or any(is_command(line + text) for line in lines):
                return ask("This looks like a command. Type it and press Enter?", visible_text(text))
            if scene.kind == WindowKind.LAUNCHER and scene.unsure and not clears_launcher:
                return ask(
                    f"Type this and press Enter in {app}? Something else may already be typed there.",
                    visible_text(text),
                )
            return ""

        if not keys:
            return ""
        combo = visible_text("+".join(getattr(action, "keys", None) or keys))
        if runs_lines and (
            "enter" in keys
            or (
                scene.kind == WindowKind.TERMINAL
                and keys & _TERMINAL_RUN_KEYS
                and keys & MODIFIERS
                # Where the system does not use Win+Ctrl+M, the terminal gets Ctrl+M
                and ("ctrl" in keys or not _is_system_shortcut(keys))
            )
        ):
            return ask(f"{why} Press {combo}?")
        if keys & {"enter", "space"} and _is_risky_label(scene.focused_control):
            on = " / ".join(dict.fromkeys(scene.focused_control.splitlines()))
            return f"Press {combo} on '{visible_text(on)}'?"
        if "enter" in keys:
            if any(is_command(line) for line in lines):
                return ask("This looks like a command. Press Enter to run it?")
            if scene.kind == WindowKind.LAUNCHER and (scene.unsure or not typed):
                return f"Press Enter in {app}? It opens whatever is selected there."
        if keys == {"f12"}:
            return "Press F12? In a browser it opens the developer tools."
        return ""

    @staticmethod
    def _fallback_target_desc(action: PilotAction) -> str:
        if isinstance(action, ClickElementAction):
            return f"element #{action.element_id}"
        if isinstance(action, BrowserClickAction):
            return f"dom #{action.dom_id}" if action.dom_id else (action.selector or "DOM element")
        x = getattr(action, "x", getattr(action, "start_x", 0))
        y = getattr(action, "y", getattr(action, "start_y", 0))
        return f"({x}, {y})"


class DoubleEscDetector:
    """Detects pressing Escape twice within a short window (default 1.0s)."""

    def __init__(
        self,
        window_seconds: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.window_seconds = window_seconds
        self._clock = clock
        self._last_esc_ts: Optional[float] = None

    def register_esc(self) -> bool:
        """Record an Esc keypress. Returns True if double-Esc triggered."""
        now = self._clock()
        if self._last_esc_ts is not None and (now - self._last_esc_ts) <= self.window_seconds:
            self._last_esc_ts = None
            return True
        self._last_esc_ts = now
        return False

    def reset(self) -> None:
        self._last_esc_ts = None


class MouseTakeoverDetector:
    """Detects when the human user moves the mouse away from the agent's cursor."""

    def __init__(self, threshold_px: int = 40) -> None:
        self.threshold_px = max(5, threshold_px)
        self._expected_pos: Optional[tuple[int, int]] = None

    def record_agent_position(self, x: int, y: int) -> None:
        self._expected_pos = (int(x), int(y))

    def check_takeover(self, current_x: int, current_y: int) -> bool:
        """Return True if the physical cursor moved beyond threshold_px from expected."""
        if self._expected_pos is None:  # an agent that only types does not move it itself
            self.record_agent_position(current_x, current_y)
            return False
        dx = current_x - self._expected_pos[0]
        dy = current_y - self._expected_pos[1]
        return math.hypot(dx, dy) > self.threshold_px

    def reset(self) -> None:
        self._expected_pos = None
