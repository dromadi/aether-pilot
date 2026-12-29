# Aether Pilot v2.2

**1-Click Desktop Installers + Beyond Pixels-Only Computer Use** — open-source real-time voice & vision agent powered by a **3-Layer Hybrid Precision Engine** (**Chromium CDP Browser Bridge** + **Native OS / Android UI Accessibility Tree** + **Local OCR & Vision**), built with **Python + PySide6** for **Windows, macOS, Linux, and Android**.

---

## 1-Click Install & Download

### Option A: Pre-Built Standalone Installers (No Python Required)

Download directly from [GitHub Releases](https://github.com/dromadi/aether-pilot/releases):

| Platform | File | How to Launch |
| --- | --- | --- |
| **Windows (x64)** | `AetherPilot-Windows-x64.exe` | Double-click to launch (no console window) |
| **macOS** | `AetherPilot-macOS.dmg` | Drag **Aether Pilot** to **Applications** and open |
| **Linux (x86_64)** | `AetherPilot-Linux-x86_64.AppImage` | `chmod +x` and double-click |

Each release includes `SHA256SUMS.txt` for integrity verification.

### Option B: 1-Command Terminal Installer (Creates OS Icon / Shortcut)

- **Windows (PowerShell)** — creates **Desktop** & **Start Menu** shortcuts:
  ```powershell
  irm https://raw.githubusercontent.com/dromadi/aether-pilot/main/install.ps1 | iex
  ```
- **macOS / Linux** — installs `~/.local/bin/aether-pilot` & Linux App Launcher entry:
  ```bash
  curl -fsSL https://raw.githubusercontent.com/dromadi/aether-pilot/main/install.sh | bash
  ```

### Option C: Double-Click Local Launchers (From Repo Checkout)

- **Windows:** double-click `AetherPilot-Windows.bat`
- **macOS:** double-click `AetherPilot-macOS.command`

On first launch (when no API key is configured), the **1-Click Setup Wizard** opens automatically to pick your AI brain (Gemini, Ollama offline free, OpenAI, Anthropic, or OpenRouter), test connectivity live, inspect system permissions, and toggle Jarvis TTS / Click Approval. Re-open it anytime via **System Tray → Setup Wizard...** or:

```bash
aether-pilot --onboarding
```

---

## How It Finds Things on Screen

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

- **5 Pluggable AI Brains:** **Google Gemini**, **OpenAI**, **Anthropic Claude**, **OpenRouter**, and **100% Offline Ollama** (`qwen2.5vl:7b`, `llama3.2-vision`).
- **Two-Way Voice (STT + Jarvis TTS) & Mid-Task Steering:** Speak via **Local Offline Whisper**, **Gemini Audio**, or **OpenAI Whisper**; hear concise **Jarvis Voice Replies** (`--tts system`) with instant barge-in cancellation.
- **Live Mode (real time, Gemini API key):** press **•••**, then **Live**, and just talk. The model watches your screen, hears you, answers aloud and acts, and stops at once when you interrupt. Your screen and microphone are streamed to Google while it is on. You can talk over it without headphones: its own voice is removed from the microphone signal.
- **Hands-Free Mic:** press **Mic**, say one command, and it is sent when you stop talking. Works with the installers, no Python needed.
- **Acts While the AI Is Still Writing:** the first action starts as soon as it is written, whole forms are filled in one step, and the next look waits until the screen is still instead of a fixed pause.
- **Three Speeds:** **Balanced** lets the AI think fully at the start and after a problem, and briefly while things go smoothly. **Fast** always asks for brief thinking (quicker, but may be less accurate on hard tasks), **Deliberate** never does.
- **Works From Claude and ChatGPT:** let the Claude or ChatGPT desktop app drive your computer through Aether Pilot, using your plan there instead of an API key. See [below](#use-it-from-claude-or-chatgpt).
- **Desktop + Android ADB Pilot + MCP Bridge:** Drive desktop apps, Android phones (`--android`), and stdio **Model Context Protocol** tools.
- **Transparent Overlay, System Tray & Small Floating Card:** Ask, read the answer and stop from one small window; everything else is behind **•••**. Click ripples, drag trajectory arrows, amber **Click Approval target crosshairs**, 1-click **Browser** launcher, and collapsible Live Activity & Latency Drawer.
- **Hardened Security (`0600` Config & Redacted Audit Log):** Atomic owner-only permissions, child process API-key scrubbing, ADB shell sanitization, URL scheme guards (`javascript:`/`file:` blocked), Windows `CREATE_NO_WINDOW` subprocess hardening, Double-`Esc` stop, and Mouse Takeover auto-pause.

---

## Use It From Claude or ChatGPT

Also works from **Google Antigravity**.

Aether Pilot can be an MCP server, like the Blender one: you chat in the Claude or ChatGPT desktop app or in Google Antigravity, and it sees and controls your computer through Aether Pilot. No API key is needed; it counts toward your plan there.

1. In Aether Pilot open **••• → Settings → AI Apps** and press **Connect**. (If the setup wizard asks for an API key first, choose **Skip for Now**.) From a terminal: `aether-pilot --connect claude`, `chatgpt` or `antigravity`.
2. Quit that app completely, also from the tray, and open it again.
3. Ask for something, e.g. "Use Aether Pilot to open Notepad and write a shopping list".

A small Aether Pilot window appears while it works. Risky actions wait there for you to press **Allow**, which the chat app cannot do for you; without an answer in 45 seconds they are not done. After **Stop** or double-`Esc` nothing runs until you press **Allow again**. Screenshots go to the chat app you connected each time it looks at the screen. Settings apply after the chat app restarts.

Antigravity asks before each tool call as well, unless you allow `aether-pilot/*` in its own settings under Permissions. It also saves each screenshot as a file that its model has to open, so expect an extra step there now and then.

Other MCP clients: run `aether-pilot --mcp` over stdio. If you move the downloaded program, connect it again.

---

## Compared With ChatGPT Skydive

| | ChatGPT Skydive | Aether Pilot |
|---|---|---|
| Sees the screen | Continuous video | Live mode: as soon as something changes, at most one frame per second (a limit of the Gemini API). Otherwise one screenshot per step, and the target is checked again right before a click |
| Voice | Streams to the model, can be interrupted | Same in Live mode, also without headphones (tested with simulated rooms, not yet with many real microphones) |
| AI model | OpenAI only | Your choice, including offline (Live mode: Gemini only) |
| Platforms | macOS, Windows | macOS, Windows, Linux, Android |
| Cost | Eligible ChatGPT plans | Free and open source; you pay your own API usage |
| Measured speed | About 2 minutes per OSWorld 2.1 task (OpenAI's figure) | Not measured yet: run [`benchmarks/`](benchmarks/README.md) |

Skydive details are from [OpenAI](https://openai.com/index/meet-skydive/), December 2026.

---

## Developer Quick Start

```bash
git clone https://github.com/dromadi/aether-pilot.git
cd aether-pilot

python -m venv .venv
# Windows: .venv\Scripts\activate  |  macOS/Linux: source .venv/bin/activate
pip install -e ".[all]"

# 1. Audit system readiness, Accessibility backend & Browser CDP
aether-pilot --doctor

# 2. Launch Floating Jarvis HUD (press "•••", then "Browser", for 1-click CDP DOM control!)
aether-pilot --tts system

# 3. Launch CDP Browser + run a web automation task with zero mouse hijack
aether-pilot --launch-browser --cli "Open news.ycombinator.com and summarize the top 3 stories"

# 4. Pilot an Android phone with Native uiautomator XML + Vision
aether-pilot --android --cli "Open Settings and check Wi-Fi status"

# 5. Run 100% offline & free with Ollama + Local Whisper
aether-pilot --provider ollama --model qwen2.5vl:7b --stt local_whisper

# 6. Build standalone binary locally
pip install -e ".[packaging]"
python packaging/build_binary.py
```

---

## Architecture

```text
aether_pilot/
├── accessibility.py     # Native UI Accessibility Tree (Windows UIA, macOS AX, Linux AT-SPI, Android XML)
├── browser_bridge.py    # Chromium CDP Live DOM Bridge (zero-mouse-hijack click, React/Vue type & read)
├── onboarding_probe.py  # Headless AI provider & Ollama connectivity verifier for Setup Wizard
├── platform_utils.py    # Frozen-binary detection & Windows CREATE_NO_WINDOW subprocess helper
├── actions.py           # Typed PilotAction schema (Browser CDP, Accessibility #id, Vision, MCP, Shell)
├── safety.py            # Multi-layer guardrails with ground-truth OS/DOM label & URL scheme verification
├── focus.py             # Which program has the keyboard: a terminal, a launcher, an editor or something else
├── typed_lines.py       # What the agent typed and has not submitted yet, shown before Enter
├── own_windows.py       # Keeps the agent away from Aether Pilot's own windows (Allow, Settings)
├── audit_log.py         # Secret redactor, 0600 file guard & append-only JSONL audit trail
├── config.py            # Atomic 0600 settings + ~/.aether-pilot/.env loading + onboarding state
├── doctor.py            # System health, Accessibility, CDP & security self-audit (--doctor)
├── screen.py            # Fast mss capture, Retina/HiDPI scaling & 64-bit perceptual dHash diffing
├── ocr.py               # Local screen OCR coordinate grounding (RapidOCR / Tesseract TSV)
├── tts.py               # Non-blocking Jarvis voice synthesizer with barge-in cancellation
├── android.py           # Hardened Android ADB screen capture & shell-safe touch/text backend
├── mcp_client.py        # Async JSON-RPC 2.0 stdio MCP client with env scrubbing
├── mcp_server.py        # MCP server mode: Claude / ChatGPT / Antigravity see and act through the same guardrails
├── mcp_setup.py         # Adds Aether Pilot to the Claude Desktop, ChatGPT / Codex & Antigravity config files
├── executor.py          # Cross-platform input executor with Unicode paste fallback & speed profiles
├── voice.py             # Mic recorder, Live audio with echo cancellation + Local Whisper / Gemini / OpenAI STT
├── live.py              # Real-time Gemini Live session: streams screen + mic, speaks, acts, handles interruptions
├── agent.py             # Hybrid observe -> ground (CDP+AX+OCR) -> guard -> act loop
├── providers/           # Pooled & retried adapters: Gemini, Gemini Live WS, OpenAI, Anthropic, OpenRouter, Ollama
└── ui/                  # PySide6 OnboardingWizard, ScreenOverlay, FloatingHUD, SystemTray & Tabbed Settings

packaging/
├── generate_icons.py    # Pillow orb icon generator (.png, .ico, macOS .icns)
├── pyinstaller_entry.py # Frozen-bundle entry point with freeze_support()
├── build_binary.py      # Cross-platform PyInstaller driver, Info.plist patcher & macOS DMG packer
├── check_mcp.py         # Lets a built app fill in a page with the browser, mouse and keyboard
└── build_appimage.sh    # Linux AppDir + AppImage assembler
```

## Development & Tests

```bash
pip install -e ".[dev]"
ruff check aether_pilot tests packaging
pytest -v
```

## Security & License

- Security policy & threat model: [SECURITY.md](SECURITY.md)
- MIT License — see [LICENSE](LICENSE)
