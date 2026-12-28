# Aether Pilot v1.0

**Production-grade, open-source real-time voice & vision computer-use agent** — uniting the best capabilities of OpenAI Skydive, Opensky, Freefall, Open Skydive, openSkydive (MCP), and Freedive into a single hardened **Python + PySide6** suite for **Windows, macOS, Linux, and Android**.

---

## Key Capabilities

- **5 Pluggable AI Brains (Cloud + 100% Offline):**
  - **Google Gemini** (`gemini-2.5-flash` / `gemini-2.5-pro`) + **Gemini Live WebSocket** (`--live`) full-duplex streaming
  - **OpenAI** (`gpt-4o` / `gpt-4.1`)
  - **Anthropic Claude** (`claude-sonnet-4-5` / `claude-opus-4-1`)
  - **OpenRouter** (100+ vision models with one API key)
  - **Ollama (100% Local & Free)** — run `qwen2.5vl:7b`, `llama3.2-vision:11b`, or `gemma3:12b` completely offline!
- **Two-Way Voice (STT + Jarvis TTS) & Live Mid-Task Steering:**
  - Speak commands via **Local Offline Whisper** (`faster-whisper`), **Gemini Audio**, or **OpenAI Whisper**.
  - Optional **Jarvis Voice Output (`--tts system`)** speaks concise real-time updates with instant barge-in interruption when you speak or redirect mid-task.
- **Sniper-Accurate Vision (HiDPI + Local OCR + Perceptual Diffing):**
  - Normalized `0..1000` coordinate grid with automatic **Retina / 4K HiDPI logical-pixel scaling**.
  - **Local Screen OCR Grounding** (via RapidOCR or Tesseract) feeds exact `(x, y)` text anchors to the model without cloud data leakage.
  - **64-bit Perceptual `dHash` Diffing** automatically warns the AI when an action leaves the screen unchanged so it adapts instead of looping.
- **Desktop + Android ADB Pilot Mode:**
  - Control Windows, macOS, and Linux apps (including full Unicode/multi-line clipboard paste fallback), or pass `--android` to pilot an Android phone over USB/Wi-Fi ADB!
- **MCP (Model Context Protocol) Bridge:**
  - Connect local stdio MCP servers so Aether Pilot invokes external tools directly via JSON-RPC 2.0.
- **Transparent Click-Through Overlay, System Tray & Live Telemetry HUD:**
  - Glowing cyan click ripples, animated drag trajectory arrows, highlight boxes, pointer notes, amber **Click Approval target crosshairs**, System Tray quick menu, and a collapsible Live Activity & Latency Drawer.
- **Hardened Security & Human-in-the-Loop Safety:**
  - Atomic `0600` owner-only config & append-only JSONL security audit trail (`~/.aether-pilot/audit.jsonl`) with automatic secret redaction.
  - Environment secret scrubbing on child shell & MCP processes + sanitized Android ADB text input.
  - **Double-`Esc`** emergency stop, **Mouse Takeover** auto-pause, **Risky Action Confirmation** (UI, Hotkeys, Shell, Type, MCP), and **Strict Click Approval Mode** (`--click-approval`).

---

## Quick Start

### 1. Clone & Install

```bash
git clone https://github.com/dromadi/aether-pilot.git
cd aether-pilot

python -m venv .venv
# Windows: .venv\Scripts\activate  |  macOS/Linux: source .venv/bin/activate

# Core + Voice + Local Whisper + RapidOCR + Gemini Live
pip install -e ".[all]"
```

### 2. Run System & Security Self-Audit

```bash
aether-pilot --doctor
```

### 3. Launch Aether Pilot

```bash
# Floating Jarvis HUD + System Tray + Transparent Overlay
aether-pilot

# 100% Offline & Free (Ollama VLM + Local Whisper STT + Native Jarvis TTS)
ollama pull qwen2.5vl:7b
aether-pilot --provider ollama --model qwen2.5vl:7b --stt local_whisper --tts system

# Full-Duplex Gemini Live WebSocket Streaming Mode
aether-pilot --live

# Strict Click Approval Mode (amber crosshair preview before every click)
aether-pilot --click-approval

# Android Phone Pilot via ADB
aether-pilot --android --cli "Open Settings and check battery level"

# View recent redacted security audit logs
aether-pilot --audit-log 25
```

---

## Architecture

```text
aether_pilot/
├── actions.py           # Typed PilotAction schema (Click, LongPress, Drag, Clipboard, MCP, Shell, Overlay)
├── audit_log.py         # Secret redactor, 0600 file guard & append-only JSONL audit logger
├── config.py            # Atomic 0600 multi-provider, Ollama, Android, OCR, STT/TTS & MCP config
├── doctor.py            # System health & security posture self-audit (--doctor)
├── screen.py            # Fast mss capture, Retina/HiDPI scaling & 64-bit perceptual dHash diffing
├── ocr.py               # Local screen OCR coordinate grounding (RapidOCR / Tesseract TSV)
├── tts.py               # Non-blocking Jarvis voice synthesizer with barge-in cancellation
├── android.py           # Hardened Android ADB screen capture & shell-safe touch/text backend
├── mcp_client.py        # Async JSON-RPC 2.0 stdio MCP client with env scrubbing
├── safety.py            # Multi-layer risk policy (UI, Hotkeys, Type, MCP, Shell), Double-Esc & takeover
├── executor.py          # Cross-platform input executor with Unicode paste fallback & speed profiles
├── voice.py             # Thread-safe mic recorder + Local Whisper / Gemini / OpenAI STT
├── agent.py             # Real-time & Gemini Live loops with OCR, audit, TTS & stuck-screen hints
├── providers/           # Pooled & retried adapters: Gemini, Gemini Live WS, OpenAI, Anthropic, OpenRouter, Ollama
└── ui/                  # PySide6 ScreenOverlay, FloatingHUD (with Log Drawer), SystemTray & Tabbed Settings
```

## Development & Verification

```bash
pip install -e ".[dev]"
ruff check aether_pilot tests
pytest -v
```

## Security & License

- Security policy & threat model: [SECURITY.md](SECURITY.md)
- MIT License — see [LICENSE](LICENSE)
