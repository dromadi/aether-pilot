"""First-run 1-Click Setup Wizard (OnboardingWizard) for Aether Pilot."""

from __future__ import annotations

import sys
import threading

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from aether_pilot.config import (
    DEFAULT_MODELS,
    SUGGESTED_MODELS,
    AetherConfig,
    ProviderName,
    TTSBackend,
)
from aether_pilot.doctor import run_doctor_checks
from aether_pilot.onboarding_probe import verify_provider_connection

_WIZARD_STYLESHEET = """
QDialog {
    background-color: #0F172A;
    color: #F8FAFC;
}
QLabel {
    color: #E2E8F0;
    font-size: 12px;
}
QLabel#HeaderTitle {
    color: #38BDF8;
    font-size: 20px;
    font-weight: 700;
}
QLabel#HeaderSubtitle {
    color: #94A3B8;
    font-size: 12px;
}
QGroupBox {
    border: 1px solid rgba(56, 189, 248, 95);
    border-radius: 10px;
    margin-top: 10px;
    padding: 12px 10px 10px 10px;
    font-weight: 600;
    color: #7DD3FC;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 6px;
}
QLineEdit, QComboBox {
    background-color: #1E293B;
    color: #F8FAFC;
    border: 1px solid rgba(148, 163, 184, 90);
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 12px;
}
QLineEdit:focus, QComboBox:focus {
    border-color: #38BDF8;
}
QCheckBox {
    color: #E2E8F0;
    font-size: 12px;
    spacing: 8px;
}
QPushButton {
    background-color: #1E293B;
    color: #E2E8F0;
    border: 1px solid rgba(148, 163, 184, 90);
    border-radius: 8px;
    padding: 7px 14px;
    font-size: 12px;
    font-weight: 600;
}
QPushButton:hover {
    background-color: #334155;
    border-color: #38BDF8;
}
QPushButton#PrimaryBtn {
    background-color: #0284C7;
    border-color: #38BDF8;
    color: #FFFFFF;
}
QPushButton#PrimaryBtn:hover {
    background-color: #0369A1;
}
"""

_PROVIDER_LABELS: list[tuple[ProviderName, str]] = [
    (ProviderName.GEMINI, "Gemini (Recommended)"),
    (ProviderName.OLLAMA, "Ollama (100% Free Local Offline)"),
    (ProviderName.OPENAI, "OpenAI"),
    (ProviderName.ANTHROPIC, "Anthropic"),
    (ProviderName.OPENROUTER, "OpenRouter"),
]


class _ProbeSignals(QObject):
    finished = Signal(bool, str)


class OnboardingWizard(QDialog):
    """Dark Jarvis-themed 1-Click First-Run Setup Wizard."""

    def __init__(self, config: AetherConfig, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Aether Pilot — 1-Click Setup Wizard")
        self.setMinimumWidth(560)
        self.setStyleSheet(_WIZARD_STYLESHEET)

        self._config = config.model_copy(deep=True)
        self._probe_signals = _ProbeSignals()
        self._probe_signals.finished.connect(self._on_probe_finished)

        root = QVBoxLayout(self)
        root.setSpacing(12)
        root.setContentsMargins(18, 18, 18, 18)

        # Header
        title = QLabel("Welcome to Aether Pilot")
        title.setObjectName("HeaderTitle")
        root.addWidget(title)

        subtitle = QLabel(
            "1-Click Setup — Choose your AI brain, check permissions, and start piloting."
        )
        subtitle.setObjectName("HeaderSubtitle")
        subtitle.setWordWrap(True)
        root.addWidget(subtitle)

        # Section 1: AI Brain
        ai_box = QGroupBox("1. AI Brain")
        ai_layout = QVBoxLayout(ai_box)
        ai_form = QFormLayout()

        self.provider_combo = QComboBox()
        for prov, label in _PROVIDER_LABELS:
            self.provider_combo.addItem(label, prov.value)
        idx = self.provider_combo.findData(self._config.provider.value)
        if idx >= 0:
            self.provider_combo.setCurrentIndex(idx)
        self.provider_combo.currentIndexChanged.connect(self._on_provider_changed)
        ai_form.addRow("Provider:", self.provider_combo)

        self.model_combo = QComboBox()
        self.model_combo.setEditable(True)
        self._populate_models(self._config.provider, self._config.model)
        ai_form.addRow("Model:", self.model_combo)

        self.api_key_label = QLabel("API Key:")
        self.api_key_edit = QLineEdit()
        self.api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key_edit.setPlaceholderText("Paste your API key here...")
        ai_form.addRow(self.api_key_label, self.api_key_edit)

        self.ollama_url_label = QLabel("Ollama Base URL:")
        self.ollama_url_edit = QLineEdit(self._config.ollama_base_url)
        self.ollama_url_edit.setPlaceholderText("http://localhost:11434")
        ai_form.addRow(self.ollama_url_label, self.ollama_url_edit)

        ai_layout.addLayout(ai_form)

        probe_row = QHBoxLayout()
        self.test_btn = QPushButton("Test Connection")
        self.test_btn.clicked.connect(self._on_test_connection)
        probe_row.addWidget(self.test_btn)

        self.probe_status = QLabel("Not tested yet.")
        self.probe_status.setTextFormat(Qt.TextFormat.PlainText)
        self.probe_status.setWordWrap(True)
        probe_row.addWidget(self.probe_status, stretch=1)
        ai_layout.addLayout(probe_row)

        root.addWidget(ai_box)

        # Section 2: System & Permissions Check
        sys_box = QGroupBox("2. System && Permissions Check")
        sys_layout = QVBoxLayout(sys_box)
        self.checks_label = QLabel(self._build_checks_summary())
        self.checks_label.setWordWrap(True)
        sys_layout.addWidget(self.checks_label)

        if sys.platform == "darwin":
            mac_btn = QPushButton("Open macOS Privacy && Accessibility Settings")
            mac_btn.clicked.connect(
                lambda: QDesktopServices.openUrl(
                    QUrl(
                        "x-apple.systempreferences:"
                        "com.apple.preference.security?Privacy_Accessibility"
                    )
                )
            )
            sys_layout.addWidget(mac_btn)

        root.addWidget(sys_box)

        # Section 3: Quick Preferences
        pref_box = QGroupBox("3. Quick Preferences")
        pref_layout = QVBoxLayout(pref_box)

        self.tts_checkbox = QCheckBox("Enable Jarvis Spoken Voice Replies (System TTS)")
        self.tts_checkbox.setChecked(self._config.tts_backend != TTSBackend.OFF)
        pref_layout.addWidget(self.tts_checkbox)

        self.approval_checkbox = QCheckBox(
            "Enable Strict Click Approval (preview crosshair before every click)"
        )
        self.approval_checkbox.setChecked(self._config.click_approval_mode)
        pref_layout.addWidget(self.approval_checkbox)

        root.addWidget(pref_box)

        # Footer buttons
        footer = QHBoxLayout()
        footer.addStretch(1)

        self.skip_btn = QPushButton("Skip for Now")
        self.skip_btn.clicked.connect(self._on_skip)
        footer.addWidget(self.skip_btn)

        self.start_btn = QPushButton("Start Aether Pilot")
        self.start_btn.setObjectName("PrimaryBtn")
        self.start_btn.clicked.connect(self._on_start)
        footer.addWidget(self.start_btn)

        root.addLayout(footer)

        self._sync_credential_row()

    def _populate_models(self, provider: ProviderName, selected: str) -> None:
        self.model_combo.clear()
        for model_name in SUGGESTED_MODELS[provider]:
            self.model_combo.addItem(model_name)
        self.model_combo.setCurrentText(selected or DEFAULT_MODELS[provider])

    def _current_provider(self) -> ProviderName:
        return ProviderName(self.provider_combo.currentData())

    def _load_key_for_provider(self, provider: ProviderName) -> str:
        mapping = {
            ProviderName.GEMINI: self._config.gemini_api_key,
            ProviderName.OPENAI: self._config.openai_api_key,
            ProviderName.ANTHROPIC: self._config.anthropic_api_key,
            ProviderName.OPENROUTER: self._config.openrouter_api_key,
            ProviderName.OLLAMA: "",
        }
        return mapping[provider]

    def _save_active_key_to_copy(self, provider: ProviderName, value: str) -> None:
        cleaned = value.strip()
        if provider == ProviderName.GEMINI:
            self._config.gemini_api_key = cleaned
        elif provider == ProviderName.OPENAI:
            self._config.openai_api_key = cleaned
        elif provider == ProviderName.ANTHROPIC:
            self._config.anthropic_api_key = cleaned
        elif provider == ProviderName.OPENROUTER:
            self._config.openrouter_api_key = cleaned

    def _sync_credential_row(self) -> None:
        provider = self._current_provider()
        is_ollama = provider == ProviderName.OLLAMA
        self.api_key_label.setVisible(not is_ollama)
        self.api_key_edit.setVisible(not is_ollama)
        self.ollama_url_label.setVisible(is_ollama)
        self.ollama_url_edit.setVisible(is_ollama)
        if not is_ollama:
            self.api_key_edit.setText(self._load_key_for_provider(provider))
        self.adjustSize()

    def _on_provider_changed(self) -> None:
        self._save_active_key_to_copy(self._config.provider, self.api_key_edit.text())
        prov = self._current_provider()
        self._config.provider = prov
        self._populate_models(prov, DEFAULT_MODELS[prov])
        self._sync_credential_row()
        self.probe_status.setText("Not tested yet.")
        self.probe_status.setStyleSheet("color: #94A3B8;")

    def _build_checks_summary(self) -> str:
        wanted = {"Native Accessibility", "Browser CDP Bridge", "Jarvis System TTS"}
        lines: list[str] = []
        for check in run_doctor_checks(self._config):
            if check.name in wanted:
                icon = "✓" if check.status == "OK" else "i"
                lines.append(f"[{icon}] {check.name}: {check.detail}")
        return "\n".join(lines) if lines else "System checks ready."

    def _snapshot_config(self) -> AetherConfig:
        prov = self._current_provider()
        self._save_active_key_to_copy(prov, self.api_key_edit.text())
        cfg = self._config.model_copy(deep=True)
        cfg.provider = prov
        cfg.model = self.model_combo.currentText().strip() or DEFAULT_MODELS[prov]
        cfg.ollama_base_url = self.ollama_url_edit.text().strip() or "http://localhost:11434"
        cfg.tts_backend = TTSBackend.SYSTEM if self.tts_checkbox.isChecked() else TTSBackend.OFF
        cfg.click_approval_mode = self.approval_checkbox.isChecked()
        cfg.onboarding_completed = True
        return cfg

    def _on_test_connection(self) -> None:
        probe_cfg = self._snapshot_config()
        self.test_btn.setEnabled(False)
        self.probe_status.setText("Testing connection...")
        self.probe_status.setStyleSheet("color: #38BDF8;")

        def _worker() -> None:
            ok, msg = verify_provider_connection(probe_cfg)
            self._probe_signals.finished.emit(ok, msg)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_probe_finished(self, ok: bool, message: str) -> None:
        self.test_btn.setEnabled(True)
        color = "#34D399" if ok else "#F87171"
        self.probe_status.setText(message)
        self.probe_status.setStyleSheet(f"color: {color};")

    def _on_skip(self) -> None:
        self._config = self._snapshot_config()
        self.accept()

    def _on_start(self) -> None:
        self._config = self._snapshot_config()
        self.accept()

    def result_config(self) -> AetherConfig:
        self._config.onboarding_completed = True
        return self._config
