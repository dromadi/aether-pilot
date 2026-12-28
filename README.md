# Aether Pilot

**All-in-one open-source real-time voice & vision computer-use agent** — bringing together the best ideas from OpenAI Skydive, Opensky, Freefall, Open Skydive, openSkydive (MCP), and Freedive into one unified **Python + PySide6** app.

---

## All-in-One Features

- **Cloud + 100% Local Offline AI:**
  - **Google Gemini** (`gemini-2.5-flash` / `gemini-2.5-pro`) + **Gemini Live WebSocket** full-duplex streaming helper
  - **OpenAI** (`gpt-4o` / `gpt-4.1`)
  - **Anthropic Claude** (`claude-sonnet-4-5` / `claude-opus-4-1`)
  - **OpenRouter** (100+ vision models with one key)
  - **Ollama (100% Local & Free)** — run `qwen2.5vl:7b`, `llama3.2-vision:11b`, or `gemma3:12b` completely offline!
- **Voice + Text in One Session:** Speak commands with **Local Offline Whisper** (`faster-whisper`), **Gemini Audio**, or **OpenAI Whisper** — and steer/redirect the agent *mid-task* at any time.
- **Desktop + Android ADB Pilot Mode:** Control Windows, macOS, and Linux desktops — or flip to **Android ADB mode** (`--android`) to control a connected Android phone using the exact same AI brain!
- **MCP (Model Context Protocol) Tool Bridge:** Connect stdio MCP servers in `~/.aether-pilot/config.json` so Aether Pilot can call external tools directly instead of slow pixel-clicking.
- **Transparent On-Screen Overlay:** Draws glowing cyan click ripples, highlight boxes, pointer arrows, floating notes, and amber **Click Approval target crosshairs** directly over any app.
- **Human-in-the-Loop Safety:**
  - **Double-`Esc` Emergency Stop** (press `Esc` twice within 1 second)
  - **Mouse Takeover Detection** (move your mouse → instant auto-pause)
  - **Strict Click Approval Mode** (optional: preview an amber crosshair on screen and click *Allow/Deny* before every click)
  - **Risky Action Guardrails** (auto-confirm before *Delete, Send, Pay, Transfer, Hapus, Kirim, Bayar*, or shell commands)

---

## Quick Start

### 1. Clone & Install

```bash
git clone https://github.com/dromadi/aether-pilot.git
cd aether-pilot

python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS / Linux:
source .venv/bin/activate

# Install with voice + local Whisper + Gemini Live support
pip install -e ".[all]"
```

### 2. Run Aether Pilot

```bash
# Launch the floating Jarvis HUD + transparent overlay
aether-pilot

# Run 100% offline with local Ollama (no API key needed!)
ollama pull qwen2.5vl:7b
aether-pilot --provider ollama --model qwen2.5vl:7b

# Run with Strict Click Approval Mode
aether-pilot --click-approval

# Control a connected Android phone via ADB
aether-pilot --android --cli "Open Settings and check battery level"
```

---

## Shortcuts & Controls

| Control | Action |
| --- | --- |
| `Ctrl + Shift + Space` | Show / hide the floating Aether Pilot HUD |
| `Esc` × 2 (within 1s) | Emergency stop immediately |
| Move your mouse | Auto-pause (human takeover) |
| Type while running | Live mid-task steering / redirection |

---

## Architecture

```text
aether_pilot/
├── actions.py           # Typed PilotAction schema (GUI, overlay, shell, MCP)
├── config.py            # Multi-provider, Ollama, Android, STT & MCP settings
├── screen.py            # Fast mss desktop capture & 0..1000 coordinate mapping
├── android.py           # Android ADB screen capture & touch/swipe/text backend
├── mcp_client.py        # Async JSON-RPC 2.0 stdio MCP client & tool manager
├── safety.py            # Risk guardrails, Click Approval, Double-Esc & takeover
├── executor.py          # OS input executor with speed profiles & overlay hooks
├── voice.py             # Mic recorder + Local Whisper / Gemini / OpenAI STT
├── agent.py             # Real-time loop with live steering, MCP & Android support
├── providers/           # Gemini, Gemini Live WS, OpenAI, Anthropic, OpenRouter, Ollama
└── ui/                  # PySide6 transparent ScreenOverlay, FloatingHUD & SettingsDialog
```

## Development & Tests

```bash
pip install -e ".[dev]"
pytest
```

## License

MIT License — see [LICENSE](LICENSE).
