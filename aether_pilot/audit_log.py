"""Security utilities: secret redaction and append-only JSONL audit trail for Aether Pilot."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

# Heuristic patterns for common API tokens (sk-..., AIza..., sk-ant-..., sk-or-...)
_TOKEN_PATTERNS = [
    re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"),
    re.compile(r"\bsk-(?:ant-|or-|proj-)?[0-9A-Za-z\-_]{16,}\b"),
    re.compile(r"([?&]key=)([^&\s\"'\]\},]+)", re.IGNORECASE),
]


def redact_secrets(text: str, explicit_secrets: Iterable[str] = ()) -> str:
    """Redact configured API keys and known token patterns from any string."""
    if not text:
        return text

    redacted = text
    for secret in explicit_secrets:
        cleaned = (secret or "").strip()
        if len(cleaned) >= 6 and cleaned != "local":
            redacted = redacted.replace(cleaned, "***REDACTED***")

    redacted = _TOKEN_PATTERNS[0].sub("AIza***REDACTED***", redacted)
    redacted = _TOKEN_PATTERNS[1].sub("sk-***REDACTED***", redacted)
    redacted = _TOKEN_PATTERNS[2].sub(r"\1***REDACTED***", redacted)
    return redacted


def enforce_private_permissions(path: Path, is_dir: bool = False) -> None:
    """Set 0700 on directories and 0600 on sensitive files (POSIX platforms)."""
    if os.name == "nt":
        return
    try:
        mode = 0o700 if is_dir else 0o600
        os.chmod(path, mode)
    except OSError:
        pass


def default_audit_log_path() -> Path:
    return Path.home() / ".aether-pilot" / "audit.jsonl"


class AuditLogger:
    """Append-only JSONL security audit logger with automatic secret scrubbing."""

    def __init__(
        self,
        path: Optional[Path] = None,
        enabled: bool = True,
        secrets: Iterable[str] = (),
        max_bytes: int = 5 * 1024 * 1024,
    ) -> None:
        self.path = path or default_audit_log_path()
        self.enabled = enabled
        self._secrets = tuple(s for s in secrets if s)
        self.max_bytes = max_bytes

    def update_secrets(self, secrets: Iterable[str]) -> None:
        self._secrets = tuple(s for s in secrets if s)

    def log(self, event_type: str, **fields: Any) -> None:
        if not self.enabled:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            enforce_private_permissions(self.path.parent, is_dir=True)
            self._rotate_if_needed()

            entry = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "event": event_type,
                **fields,
            }
            raw_line = json.dumps(entry, ensure_ascii=False, default=str)
            safe_line = redact_secrets(raw_line, self._secrets)

            fd = os.open(
                str(self.path),
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                0o600,
            )
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(safe_line + "\n")
            enforce_private_permissions(self.path, is_dir=False)
        except OSError:
            # Never crash the desktop agent if disk logging fails
            pass

    def _rotate_if_needed(self) -> None:
        try:
            if self.path.exists() and self.path.stat().st_size >= self.max_bytes:
                backup = self.path.with_suffix(".jsonl.1")
                os.replace(self.path, backup)
                enforce_private_permissions(backup, is_dir=False)
        except OSError:
            pass

    def read_recent(self, limit: int = 30) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
            out: list[dict[str, Any]] = []
            for line in lines[-max(1, limit) :]:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
            return out
        except OSError:
            return []
