"""Settings dialog for Aether Pilot (multi-provider API keys, Ollama, Android, STT, and safety)."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLineEdit,
    QPlainTextEdit,
    QVBoxLayout,
)

from aether_pilot.config import (
    DEFAULT_MODELS,
    SUGGESTED_MODELS,
    AetherConfig,
    ProviderName,
    STTBackend,
    TargetMode,
)


class SettingsDialog(QDialog):
    """Modal configuration window for Aether Pilot."""

    def __init__(self, config: AetherConfig, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Aether Pilot — Settings")
        self.setMinimumWidth(500)
        self._config = config.model_copy(deep=True)

        root = QVBoxLayout(self)
        form = QFormLayout()

        # Provider selector (Gemini, OpenAI, Anthropic, OpenRouter, Ollama Local)
        self.provider_combo = QComboBox()
        for prov in ProviderName:
            label = "Ollama (Local Offline)" if prov == ProviderName.OLLAMA else prov.value.capitalize()
            self.provider_combo.addItem(label, prov.value)
        idx = self.provider_combo.findData(self._config.provider.value)
        if idx >= 0:
            self.provider_combo.setCurrentIndex(idx)
        self.provider_combo.currentIndexChanged.connect(self._on_provider_changed)
        form.addRow("AI Provider:", self.provider_combo)

        # Model combo (editable so users can enter any custom/new model ID)
        self.model_combo = QComboBox()
        self.model_combo.setEditable(True)
        self._populate_models(self._config.provider, self._config.model)
        form.addRow("Model:", self.model_combo)

        # Target device mode (Desktop vs Android ADB)
        self.target_combo = QComboBox()
        self.target_combo.addItem("Desktop (Windows / macOS / Linux)", TargetMode.DESKTOP.value)
        self.target_combo.addItem("Android Phone (via ADB)", TargetMode.ANDROID.value)
        t_idx = self.target_combo.findData(self._config.target_mode.value)
        if t_idx >= 0:
            self.target_combo.setCurrentIndex(t_idx)
        form.addRow("Target Device:", self.target_combo)

        # STT backend selector
        self.stt_combo = QComboBox()
        for stt in STTBackend:
            self.stt_combo.addItem(stt.value.replace("_", " ").title(), stt.value)
        s_idx = self.stt_combo.findData(self._config.stt_backend.value)
        if s_idx >= 0:
            self.stt_combo.setCurrentIndex(s_idx)
        form.addRow("Voice STT Backend:", self.stt_combo)

        # API keys & Ollama URL
        self.gemini_key = self._secret_input(self._config.gemini_api_key)
        self.openai_key = self._secret_input(self._config.openai_api_key)
        self.anthropic_key = self._secret_input(self._config.anthropic_api_key)
        self.openrouter_key = self._secret_input(self._config.openrouter_api_key)
        self.ollama_url = QLineEdit(self._config.ollama_base_url)

        form.addRow("Gemini API Key:", self.gemini_key)
        form.addRow("OpenAI API Key:", self.openai_key)
        form.addRow("Anthropic API Key:", self.anthropic_key)
        form.addRow("OpenRouter API Key:", self.openrouter_key)
        form.addRow("Ollama Base URL:", self.ollama_url)

        # Safety checkboxes
        self.confirm_risky = QCheckBox("Pause & ask before risky actions (delete, send, pay)")
        self.confirm_risky.setChecked(self._config.confirm_risky_actions)
        form.addRow(self.confirm_risky)

        self.click_approval = QCheckBox("Strict Click Approval (preview crosshair & approve every click)")
        self.click_approval.setChecked(self._config.click_approval_mode)
        form.addRow(self.click_approval)

        self.mouse_takeover = QCheckBox("Auto-pause if I move my mouse")
        self.mouse_takeover.setChecked(self._config.pause_on_mouse_takeover)
        form.addRow(self.mouse_takeover)

        self.allow_shell = QCheckBox("Enable hybrid shell tool (faster automation, asks confirmation)")
        self.allow_shell.setChecked(self._config.allow_shell_tool)
        form.addRow(self.allow_shell)

        # Custom instructions
        self.custom_instr = QPlainTextEdit()
        self.custom_instr.setPlaceholderText("Optional preferences (e.g., always reply in Bahasa Indonesia)")
        self.custom_instr.setPlainText(self._config.custom_instructions)
        self.custom_instr.setMaximumHeight(72)
        form.addRow("Custom Instructions:", self.custom_instr)

        root.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    @staticmethod
    def _secret_input(value: str) -> QLineEdit:
        inp = QLineEdit(value)
        inp.setEchoMode(QLineEdit.EchoMode.Password)
        return inp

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
        self._config.model = self.model_combo.currentText().strip() or DEFAULT_MODELS[self._config.provider]
        self._config.target_mode = TargetMode(self.target_combo.currentData())
        self._config.stt_backend = STTBackend(self.stt_combo.currentData())
        self._config.gemini_api_key = self.gemini_key.text().strip()
        self._config.openai_api_key = self.openai_key.text().strip()
        self._config.anthropic_api_key = self.anthropic_key.text().strip()
        self._config.openrouter_api_key = self.openrouter_key.text().strip()
        self._config.ollama_base_url = self.ollama_url.text().strip() or "http://localhost:11434"
        self._config.confirm_risky_actions = self.confirm_risky.isChecked()
        self._config.click_approval_mode = self.click_approval.isChecked()
        self._config.pause_on_mouse_takeover = self.mouse_takeover.isChecked()
        self._config.allow_shell_tool = self.allow_shell.isChecked()
        self._config.custom_instructions = self.custom_instr.toPlainText().strip()
        return self._config
