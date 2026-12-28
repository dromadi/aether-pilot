# Aether Pilot v2.0

**Beyond Pixels-Only Computer Use** — open-source real-time voice & vision agent powered by a **3-Layer Hybrid Precision Engine** (**Chromium CDP Browser Bridge** + **Native OS / Android UI Accessibility Tree** + **Local OCR & Vision**), built with **Python + PySide6** for **Windows, macOS, Linux, and Android**.

---

## Why v2.0 Beats Pixels-Only Agents (like Skydive)

1. **Layer 1 — Chromium CDP Live DOM Bridge (`browser_bridge.py`):**
   - Connects directly to Chrome, Edge, Brave, or Chromium via Chrome DevTools Protocol (`127.0.0.1:9222`).
   - Indexes real DOM controls (`[dom #1..N]`), clicks tiny or off-viewport buttons **100% accurately without moving or hijacking your physical mouse**, types directly into React/Vue/Next.js inputs, and reads clean page text!
2. **Layer 2 — Native UI Accessibility Tree (`accessibility.py`):**
   - Reads real OS & mobile UI controls (`[#1..N]`) across **Windows UIAutomation** (`.NET` / `uiautomation`), **macOS Accessibility** (`System Events`), **Linux AT-SPI2**, and **Android `uiautomator` XML** (`adb`).
   - Eliminates misclicks on HiDPI/4K displays and verifies the **ground-truth OS/DOM button label** in `SafetyPolicy` before clicking (defeating spoofed prompt-injected labels!).
3. **Layer 3 — Vision + Local OCR + Perceptual `dHash` Fallback (`screen.py`, `ocr.py`):**
   - Seamlessly handles custom canvases, games, and unlabelled icons using normalized `0..1000` Retina-aware coordinates, local RapidOCR/Tesseract text anchors, and stuck-screen detection.

---

## Core Features

- **5 Pluggable AI Brains:** **Google Gemini** (+ `--live` full-duplex WebSocket), **OpenAI**, **Anthropic Claude**, **OpenRouter**, and **100% Offline Ollama** (`qwen2.5vl:7b`, `llama3.2-vision`).
- **Two-Way Voice (STT + Jarvis TTS) & Mid-Task Steering:** Speak via **Local Offline Whisper**, **Gemini Audio**, or **OpenAI Whisper**; hear concise **Jarvis Voice Replies** (`--tts system`) with instant barge-in cancellation.
- **Desktop + Android ADB Pilot + MCP Bridge:** Drive desktop apps, Android phones (`--android`), and stdio **Model Context Protocol** tools.
- **Transparent Overlay, System Tray & Live Telemetry HUD:** Click ripples, drag trajectory arrows, amber **Click Approval target crosshairs**, 1-click **Browser** launcher, and collapsible Live Activity & Latency Drawer.
- **Hardened Security (`0600` Config & Redacted Audit Log):** Atomic owner-only permissions, child process API-key scrubbing, ADB shell sanitization, URL scheme guards (`javascript:`/`file:` blocked), Double-`Esc` stop, and Mouse Takeover auto-pause.

---

## Quick Start

```bash
git clone https://github.com/dromadi/aether-pilot.git
cd aether-pilot

python -m venv .venv
# Windows: .venv\Scripts\activate  |  macOS/Linux: source .venv/bin/activate
pip install -e ".[all]"

# 1. Audit system readiness, Accessibility backend & Browser CDP
aether-pilot --doctor

# 2. Launch Floating Jarvis HUD (click "Browser" on HUD for 1-click CDP DOM control!)
aether-pilot --tts system

# 3. Launch CDP Browser + run a web automation task with zero mouse hijack
aether-pilot --launch-browser --cli "Open news.ycombinator.com and summarize the top 3 stories"

# 4. Pilot an Android phone with Native uiautomator XML + Vision
aether-pilot --android --cli "Open Settings and check Wi-Fi status"

# 5. Run 100% offline & free with Ollama + Local Whisper
aether-pilot --provider ollama --model qwen2.5vl:7b --stt local_whisper
```

---

## Architecture

```text
aether_pilot/
├── accessibility.py     # Native UI Accessibility Tree (Windows UIA, macOS AX, Linux AT-SPI, Android XML)
├── browser_bridge.py    # Chromium CDP Live DOM Bridge (zero-mouse-hijack click, React/Vue type & read)
├── actions.py           # Typed PilotAction schema (Browser CDP, Accessibility #id, Vision, MCP, Shell)
├── safety.py            # Multi-layer guardrails with ground-truth OS/DOM label & URL scheme verification
├── audit_log.py         # Secret redactor, 0600 file guard & append-only JSONL audit trail
├── config.py            # Atomic 0600 settings for AI providers, CDP, Accessibility, OCR, STT/TTS & MCP
├── doctor.py            # System health, Accessibility, CDP & security self-audit (--doctor)
├── screen.py            # Fast mss capture, Retina/HiDPI scaling & 64-bit perceptual dHash diffing
├── ocr.py               # Local screen OCR coordinate grounding (RapidOCR / Tesseract TSV)
├── tts.py               # Non-blocking Jarvis voice synthesizer with barge-in cancellation
├── android.py           # Hardened Android ADB screen capture & shell-safe touch/text backend
├── mcp_client.py        # Async JSON-RPC 2.0 stdio MCP client with env scrubbing
├── executor.py          # Cross-platform input executor with Unicode paste fallback & speed profiles
├── voice.py             # Thread-safe mic recorder + Local Whisper / Gemini / OpenAI STT
├── agent.py             # Hybrid v2.0 observe -> ground (CDP+AX+OCR) -> guard -> act loop
├── providers/           # Pooled & retried adapters: Gemini, Gemini Live WS, OpenAI, Anthropic, OpenRouter, Ollama
└── ui/                  # PySide6 ScreenOverlay, FloatingHUD, SystemTray & Tabbed Settings
```

## Development & Tests

```bash
pip install -e ".[dev]"
ruff check aether_pilot tests
pytest -v
```

## Security & License

- Security policy & threat model: [SECURITY.md](SECURITY.md)
- MIT License — see [LICENSE](LICENSE)
