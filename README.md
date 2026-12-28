# Aether Pilot

**Open-source real-time voice & vision desktop computer-use agent** — inspired by ChatGPT Skydive, built with Python + PySide6, supporting **multi-provider AI** (Google Gemini, OpenAI, Anthropic Claude, and OpenRouter) with a transparent click-through screen overlay and human-in-the-loop safety.

---

## Features

- **Multi-Provider AI Brain (BYOK):** Switch seamlessly between **Google Gemini** (`gemini-2.5-flash` / `gemini-2.5-pro`), **OpenAI** (`gpt-4o` / `gpt-4.1`), **Anthropic Claude** (`claude-sonnet-4-5` / `claude-opus-4-1`), or **OpenRouter** (100+ vision models with one key).
- **Voice + Text in One Session:** Click **Mic** to speak commands (transcribed via Gemini audio or OpenAI Whisper) or type directly in the floating Jarvis HUD — and steer/redirect the agent *mid-task*.
- **Transparent On-Screen Overlay:** Draws glowing click ripples, highlight boxes, pointer arrows, and floating notes directly over any desktop window without stealing mouse clicks.
- **Human-in-the-Loop Safety:**
  - **Double-`Esc` Emergency Stop:** Press `Esc` twice within 1 second from anywhere to halt immediately.
  - **Mouse Takeover Detection:** Move your mouse while Aether Pilot is acting and it automatically pauses and yields control back to you.
  - **Risky Action Confirmation:** Automatically pauses and asks for approval before clicking destructive/sensitive UI controls (*Delete, Send, Pay, Transfer, Hapus, Kirim, Bayar*) or running shell commands.
- **3 Action Speeds:** Choose **Deliberate** (easy to watch), **Balanced** (default), or **Fast**.
- **Resolution-Independent Vision:** Normalized `0..1000` coordinate grid works accurately across 1080p, 4K, and Retina displays.
- **Desktop HUD + Headless CLI:** Launch the floating Jarvis HUD (`aether-pilot`) or run tasks straight from the terminal (`aether-pilot --cli "..."`).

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

# Install core app (+ optional voice support)
pip install -e ".[voice]"
```

### 2. Configure API Key

Copy `.env.example` to `.env` and fill in at least one provider key (or enter it in the **Settings** window after launching):

```bash
cp .env.example .env
```

```env
GEMINI_API_KEY=your_key_here
# or OPENAI_API_KEY=...
# or ANTHROPIC_API_KEY=...
# or OPENROUTER_API_KEY=...
```

### 3. Run Aether Pilot

```bash
# Launch the floating Jarvis HUD + transparent overlay
aether-pilot

# Or run a single task via CLI
aether-pilot --cli "Open the browser and search for weather in Jakarta" --provider gemini
```

> **macOS Permissions:** Grant **Screen Recording** and **Accessibility** permissions to your terminal/Python app in *System Settings → Privacy & Security*.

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
├── actions.py           # Typed PilotAction & AgentPlan schema (0..1000 normalized grid)
├── config.py            # Multi-provider BYOK settings (~/.aether-pilot/config.json + .env)
├── screen.py            # High-speed mss screen capture, resizing & coordinate mapping
├── safety.py            # Risk classifier, Double-Esc detector & mouse-takeover guard
├── executor.py          # OS mouse/keyboard executor with speed profiles & overlay hooks
├── voice.py             # Microphone WAV recorder + Gemini / OpenAI Whisper STT
├── agent.py             # Real-time observe -> plan -> guard -> act loop with live steering
├── providers/           # Pluggable adapters: Gemini, OpenAI, Anthropic, OpenRouter
└── ui/                  # PySide6 transparent ScreenOverlay, FloatingHUD & SettingsDialog
```

---

## Development & Tests

```bash
pip install -e ".[dev]"
pytest
```

## License

MIT License — see [LICENSE](LICENSE).
