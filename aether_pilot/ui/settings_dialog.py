"""Tabbed Settings dialog for Aether Pilot v1.0."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from aether_pilot.config import (
    DEFAULT_MODELS,
    SUGGESTED_MODELS,
    AetherConfig,
    ProviderName,
    STTBackend,
    TargetMode,
    TTSBackend,
)
from aether_pilot.mcp_setup import SetupError, connect_chatgpt, connect_claude


class SettingsDialog(QDialog):
    """Modal tabbed configuration window for Aether Pilot."""

    def __init__(self, config: AetherConfig, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Aether Pilot — Settings")
        self.setMinimumWidth(660)
        self._config = config.model_copy(deep=True)

        root = QVBoxLayout(self)
        tabs = QTabWidget()
        root.addWidget(tabs)

        # --- Tab 1: AI & Models ---
        ai_tab = QWidget()
        ai_form = QFormLayout(ai_tab)

        self.provider_combo = QComboBox()
        for prov in ProviderName:
            label = (
                "Ollama (100% Local Offline)"
                if prov == ProviderName.OLLAMA
                else prov.value.capitalize()
            )
            self.provider_combo.addItem(label, prov.value)
        idx = self.provider_combo.findData(self._config.provider.value)
        if idx >= 0:
            self.provider_combo.setCurrentIndex(idx)
        self.provider_combo.currentIndexChanged.connect(self._on_provider_changed)
        ai_form.addRow("AI Provider:", self.provider_combo)

        self.model_combo = QComboBox()
        self.model_combo.setEditable(True)
        self._populate_models(self._config.provider, self._config.model)
        ai_form.addRow("Model:", self.model_combo)

        self.gemini_key = self._secret_input(self._config.gemini_api_key)
        self.openai_key = self._secret_input(self._config.openai_api_key)
        self.anthropic_key = self._secret_input(self._config.anthropic_api_key)
        self.openrouter_key = self._secret_input(self._config.openrouter_api_key)
        self.ollama_url = QLineEdit(self._config.ollama_base_url)

        ai_form.addRow("Gemini API Key:", self.gemini_key)
        ai_form.addRow("OpenAI API Key:", self.openai_key)
        ai_form.addRow("Anthropic API Key:", self.anthropic_key)
        ai_form.addRow("OpenRouter API Key:", self.openrouter_key)
        ai_form.addRow("Ollama Base URL:", self.ollama_url)

        self.show_keys_chk = QCheckBox("Show API keys in plain text")
        self.show_keys_chk.toggled.connect(self._toggle_secret_visibility)
        ai_form.addRow(self.show_keys_chk)

        tabs.addTab(ai_tab, "AI && Models")

        # --- Tab 2: Voice & Vision ---
        voice_tab = QWidget()
        voice_form = QFormLayout(voice_tab)

        self.stt_combo = QComboBox()
        for stt in STTBackend:
            self.stt_combo.addItem(stt.value.replace("_", " ").title(), stt.value)
        s_idx = self.stt_combo.findData(self._config.stt_backend.value)
        if s_idx >= 0:
            self.stt_combo.setCurrentIndex(s_idx)
        voice_form.addRow("Voice Input (STT):", self.stt_combo)

        self.tts_combo = QComboBox()
        self.tts_combo.addItem("Off (Silent HUD text only)", TTSBackend.OFF.value)
        self.tts_combo.addItem("System Native Voice (Jarvis TTS)", TTSBackend.SYSTEM.value)
        # The "openai" backend from the config file also speaks with the system voice
        tts_on = self._config.tts_backend != TTSBackend.OFF
        tts_idx = self.tts_combo.findData((TTSBackend.SYSTEM if tts_on else TTSBackend.OFF).value)
        if tts_idx >= 0:
            self.tts_combo.setCurrentIndex(tts_idx)
        voice_form.addRow("Voice Output (TTS):", self.tts_combo)

        self.voice_lang = QLineEdit(self._config.voice_language)
        self.voice_lang.setPlaceholderText("id, en, ja, ...")
        voice_form.addRow("Primary Language:", self.voice_lang)

        self.live_headphones = QCheckBox("I use headphones: let me interrupt while it is speaking")
        self.live_headphones.setChecked(self._config.live_headphones)
        voice_form.addRow("Live Mode:", self.live_headphones)

        self.monitor_spin = QSpinBox()
        self.monitor_spin.setRange(1, 8)
        self.monitor_spin.setValue(self._config.monitor_index)
        voice_form.addRow("Monitor Index:", self.monitor_spin)

        self.enable_ocr = QCheckBox("Enable local Screen OCR grounding (Tesseract / RapidOCR)")
        self.enable_ocr.setChecked(self._config.enable_ocr_context)
        voice_form.addRow(self.enable_ocr)

        self.show_annotations = QCheckBox("Show transparent on-screen annotations & ripples")
        self.show_annotations.setChecked(self._config.show_overlay_annotations)
        voice_form.addRow(self.show_annotations)

        tabs.addTab(voice_tab, "Voice && Vision")

        # --- Tab 3: Device & Tools ---
        dev_tab = QWidget()
        dev_form = QFormLayout(dev_tab)

        self.target_combo = QComboBox()
        self.target_combo.addItem(
            "Desktop (Windows / macOS / Linux)", TargetMode.DESKTOP.value
        )
        self.target_combo.addItem("Android Phone (via USB / Wi-Fi ADB)", TargetMode.ANDROID.value)
        t_idx = self.target_combo.findData(self._config.target_mode.value)
        if t_idx >= 0:
            self.target_combo.setCurrentIndex(t_idx)
        dev_form.addRow("Target Device:", self.target_combo)

        self.android_serial = QLineEdit(self._config.android_serial)
        self.android_serial.setPlaceholderText("Optional (e.g. emulator-5554 or 192.168.1.10:5555)")
        dev_form.addRow("Android ADB Serial:", self.android_serial)

        self.max_steps_spin = QSpinBox()
        self.max_steps_spin.setRange(1, 200)
        self.max_steps_spin.setValue(self._config.max_steps_per_task)
        dev_form.addRow("Max Steps per Task:", self.max_steps_spin)

        self.cdp_port_spin = QSpinBox()
        self.cdp_port_spin.setRange(1024, 65535)
        self.cdp_port_spin.setValue(self._config.cdp_port)
        dev_form.addRow("Browser CDP Port:", self.cdp_port_spin)

        self.enable_ax = QCheckBox(
            "Enable Native UI Accessibility Tree (Windows UIA / macOS AX / Linux AT-SPI / Android)"
        )
        self.enable_ax.setChecked(self._config.enable_accessibility_tree)
        dev_form.addRow(self.enable_ax)

        self.enable_cdp = QCheckBox(
            "Enable Browser CDP Bridge (100% exact DOM click & type without mouse hijack)"
        )
        self.enable_cdp.setChecked(self._config.enable_browser_bridge)
        dev_form.addRow(self.enable_cdp)

        self.allow_shell = QCheckBox(
            "Enable hybrid shell tool (sanitized env, asks confirmation)"
        )
        self.allow_shell.setChecked(self._config.allow_shell_tool)
        dev_form.addRow(self.allow_shell)

        tabs.addTab(dev_tab, "Device && Tools")

        # --- Tab 4: Safety & Privacy ---
        safe_tab = QWidget()
        safe_form = QFormLayout(safe_tab)

        self.confirm_risky = QCheckBox(
            "Pause & ask before risky actions (delete, send, pay, mutating MCP)"
        )
        self.confirm_risky.setChecked(self._config.confirm_risky_actions)
        safe_form.addRow(self.confirm_risky)

        self.click_approval = QCheckBox(
            "Strict Click Approval (preview amber crosshair & approve every click)"
        )
        self.click_approval.setChecked(self._config.click_approval_mode)
        safe_form.addRow(self.click_approval)

        self.mouse_takeover = QCheckBox("Auto-pause immediately if I move my mouse")
        self.mouse_takeover.setChecked(self._config.pause_on_mouse_takeover)
        safe_form.addRow(self.mouse_takeover)

        self.enable_audit = QCheckBox(
            "Record redacted security audit trail (~/.aether-pilot/audit.jsonl)"
        )
        self.enable_audit.setChecked(self._config.enable_audit_log)
        safe_form.addRow(self.enable_audit)

        self.custom_instr = QPlainTextEdit()
        self.custom_instr.setPlaceholderText(
            "Optional preferences (e.g., always reply in Bahasa Indonesia)"
        )
        self.custom_instr.setPlainText(self._config.custom_instructions)
        self.custom_instr.setMaximumHeight(80)
        safe_form.addRow("Custom Instructions:", self.custom_instr)

        tabs.addTab(safe_tab, "Safety && Privacy")

        # --- Tab 5: Claude & ChatGPT ---
        apps_tab = QWidget()
        apps_layout = QVBoxLayout(apps_tab)
        intro = QLabel(
            "Let the Claude or ChatGPT desktop app use this computer through Aether Pilot. It counts "
            "toward your plan there, so no API key is needed.\n\n"
            "Screenshots are sent to the app you connect whenever it looks at your screen. Risky "
            "actions still wait for you to press Allow, and Stop or double-Esc always works."
        )
        intro.setWordWrap(True)
        apps_layout.addWidget(intro)
        self.connect_claude_btn = QPushButton("Connect Claude Desktop")
        self.connect_claude_btn.clicked.connect(lambda: self._connect("Claude", connect_claude))
        apps_layout.addWidget(self.connect_claude_btn)
        self.connect_chatgpt_btn = QPushButton("Connect ChatGPT Desktop")
        self.connect_chatgpt_btn.clicked.connect(lambda: self._connect("ChatGPT", connect_chatgpt))
        apps_layout.addWidget(self.connect_chatgpt_btn)
        self.connect_result = QLabel("")
        self.connect_result.setWordWrap(True)
        apps_layout.addWidget(self.connect_result)
        apps_layout.addStretch(1)
        tabs.addTab(apps_tab, "Claude && ChatGPT")

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _connect(self, name: str, connect) -> None:
        try:
            connect()
        except (SetupError, OSError) as exc:
            self.connect_result.setText(str(exc))
            return
        self.connect_result.setText(
            f"Connected. Quit {name} completely (also from the tray) and open it again. "
            "If you move Aether Pilot to another folder, connect it again."
        )

    @staticmethod
    def _secret_input(value: str) -> QLineEdit:
        inp = QLineEdit(value)
        inp.setEchoMode(QLineEdit.EchoMode.Password)
        return inp

    def _toggle_secret_visibility(self, visible: bool) -> None:
        mode = QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password
        for field in (self.gemini_key, self.openai_key, self.anthropic_key, self.openrouter_key):
            field.setEchoMode(mode)

    def _populate_models(self, provider: ProviderName, selected: str) -> None:
        self.model_combo.clear()
        for m in SUGGESTED_MODELS[provider]:
            self.model_combo.addItem(m)
        self.model_combo.setCurrentText(selected or DEFAULT_MODELS[provider])

    def _on_provider_changed(self) -> None:
        prov = ProviderName(self.provider_combo.currentData())
        self._populate_models(prov, DEFAULT_MODELS[prov])

    def result_config(self) -> AetherConfig:
        self._config.provider = ProviderName(self.provider_combo.currentData())
        self._config.model = (
            self.model_combo.currentText().strip() or DEFAULT_MODELS[self._config.provider]
        )
        self._config.target_mode = TargetMode(self.target_combo.currentData())
        self._config.android_serial = self.android_serial.text().strip()
        self._config.stt_backend = STTBackend(self.stt_combo.currentData())
        self._config.tts_backend = TTSBackend(self.tts_combo.currentData())
        self._config.voice_language = self.voice_lang.text().strip() or "id"
        self._config.live_headphones = self.live_headphones.isChecked()
        self._config.monitor_index = self.monitor_spin.value()
        self._config.max_steps_per_task = self.max_steps_spin.value()
        self._config.cdp_port = self.cdp_port_spin.value()
        self._config.enable_accessibility_tree = self.enable_ax.isChecked()
        self._config.enable_browser_bridge = self.enable_cdp.isChecked()
        self._config.enable_ocr_context = self.enable_ocr.isChecked()
        self._config.show_overlay_annotations = self.show_annotations.isChecked()
        self._config.gemini_api_key = self.gemini_key.text().strip()
        self._config.openai_api_key = self.openai_key.text().strip()
        self._config.anthropic_api_key = self.anthropic_key.text().strip()
        self._config.openrouter_api_key = self.openrouter_key.text().strip()
        self._config.ollama_base_url = self.ollama_url.text().strip() or "http://localhost:11434"
        self._config.confirm_risky_actions = self.confirm_risky.isChecked()
        self._config.click_approval_mode = self.click_approval.isChecked()
        self._config.pause_on_mouse_takeover = self.mouse_takeover.isChecked()
        self._config.allow_shell_tool = self.allow_shell.isChecked()
        self._config.enable_audit_log = self.enable_audit.isChecked()
        self._config.custom_instructions = self.custom_instr.toPlainText().strip()
        return self._config
