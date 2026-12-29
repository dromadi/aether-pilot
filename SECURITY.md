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
   - **Blocked:** Catastrophic OS commands (`rm -rf /`, separated flags `rm -r -f`, `mkfs`, `dd if=`, fork bombs, Windows `rd /s /q C:\`, and attempts to read the files in `.aether-pilot` that hold API keys) are blocked both in `RunShellAction` and when typed via `TypeAction`.
   - **Human Confirmation:** Destructive/financial UI buttons (*Delete, Send, Pay, Transfer, Buy, Install, Allow, Hapus, Kirim, Bayar, Beli*), disruptive hotkeys (`Alt+F4`, `Cmd+Q`, `Shift+Delete`), MCP tools whose name does not clearly say that they only read, and shell commands pause and require explicit user approval. Pressing `Enter` or `Space` on such a button counts too.
   - **The Window Behind the Keys:** the operating system says which program has the keyboard. Whatever would run a line in a terminal or a code editor needs approval, and so does a command in the Start menu, the Run box or Spotlight. This is checked again right before `Enter`, because another window may have opened meanwhile. The question shows what the agent already typed on that line, and says so when there may be more. A right click in a terminal asks as well, because it pastes there.
   - **Its Own Windows Are Off Limits:** the agent can never click or type in Aether Pilot's windows, so it cannot press *Allow* or change Settings. This holds even with *Ask before risky actions* off, and for a second running copy, such as the one an MCP client starts.
   - **Honest Questions:** the *Allow* box shows the complete text, command or tool arguments as plain text, makes invisible characters visible, and ignores clicks for the first half second so that a double click cannot answer the next question. An approval is void if the target changed in the meantime.
   - **Strict Click Approval Mode (`--click-approval`):** Renders an amber crosshair on the transparent screen overlay at the exact target pixel before *every* click or drag until approved.

6. **Instant Physical Override:**
   - **Double-`Esc`** (twice within 1 second) halts execution immediately.
   - **Mouse Takeover** pauses execution automatically whenever the user moves the physical cursor beyond the takeover threshold.

7. **Self-Audit CLI:**
   - Run `aether-pilot --doctor` at any time to audit file permissions, dependencies, and active safety flags.
   - Run `aether-pilot --audit-log` to inspect the append-only JSONL action & confirmation history.

8. **Nothing From the Start Folder:**
   - `.env` is read only from `~/.aether-pilot/` (and from a source checkout of Aether Pilot itself), never from the folder the app was started in. MCP clients start Aether Pilot so that Python does not import modules from the folder that is open there.

## Known Limits

These guardrails lower the risk; they do not make an autonomous agent safe to leave alone with anything important.

- A terminal inside a web page looks like any other page, so only command-like text asks there.
- Where the system does not reveal the focused window (for example native Wayland windows), only command-like text asks.
- Outside the browser, the name of the button that `Enter` would press is only known on Windows.
- When neither the browser nor the accessibility tree can name what is under a click, the label given by the model is all there is. `--click-approval` asks before every click.

## Reporting a Vulnerability

Please report security issues privately via [GitHub Security Advisories](https://github.com/dromadi/aether-pilot/security/advisories/new) rather than opening a public issue.
