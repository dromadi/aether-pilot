# Security Policy & Architecture

Aether Pilot is a real-time computer-use agent capable of observing your screen and driving mouse, keyboard, Android ADB, and optional MCP/shell tools. Security and human-in-the-loop control are core architectural invariants.

## Built-in Defenses (v1.0)

1. **Owner-Only Secret Storage (`0600`):**
   - Configuration (`~/.aether-pilot/config.json`) and security audit trails (`~/.aether-pilot/audit.jsonl`) are written atomically with `0700` directory permissions and `0600` file permissions on POSIX systems.
   - API keys use `repr=False` on Pydantic models so accidental debug dumps do not expose keys.

2. **Automatic Secret Redaction:**
   - All provider errors, WebSocket exceptions, voice errors, HUD status updates, and audit log lines pass through `redact_secrets()`, scrubbing configured keys and common token formats (`AIza...`, `sk-...`, `?key=...`).

3. **Child Process Environment Scrubbing:**
   - Child processes spawned by `RunShellAction` or `MCPStdioClient` have Aether Pilot's cloud API key environment variables (`GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY`) stripped automatically.

4. **Android ADB Shell Injection Prevention:**
   - `AndroidInputBackend` validates ADB device serials (`^[A-Za-z0-9._:-]+$`), whitelists Android keyevents, and escapes all shell metacharacters before invoking `adb shell input text`.

5. **Multi-Layer Action Guardrails (`SafetyPolicy`):**
   - **Blocked:** Catastrophic OS commands (`rm -rf /`, separated flags `rm -r -f`, `mkfs`, `dd if=`, fork bombs, Windows `rd /s /q C:\`, and attempts to read `.aether-pilot/config.json`) are blocked both in `RunShellAction` and when typed via `TypeAction`.
   - **Human Confirmation:** Destructive/financial UI buttons (*Delete, Send, Pay, Transfer, Hapus, Kirim, Bayar*), disruptive hotkeys (`Alt+F4`, `Cmd+Q`, `Shift+Delete`), mutating MCP tools (`delete_*`, `write_*`, `exec_*`), and shell commands pause and require explicit user approval.
   - **Strict Click Approval Mode (`--click-approval`):** Renders an amber crosshair on the transparent screen overlay at the exact target pixel before *every* click or drag until approved.

6. **Instant Physical Override:**
   - **Double-`Esc`** (twice within 1 second) halts execution immediately.
   - **Mouse Takeover** pauses execution automatically whenever the user moves the physical cursor beyond the takeover threshold.

7. **Self-Audit CLI:**
   - Run `aether-pilot --doctor` at any time to audit file permissions, dependencies, and active safety flags.
   - Run `aether-pilot --audit-log` to inspect the append-only JSONL action & confirmation history.

## Reporting a Vulnerability

Please report security issues privately via [GitHub Security Advisories](https://github.com/dromadi/aether-pilot/security/advisories/new) rather than opening a public issue.
