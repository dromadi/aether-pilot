#!/usr/bin/env bash
set -euo pipefail

INSTALL_HOME="${HOME}/.aether-pilot"
VENV_DIR="${INSTALL_HOME}/venv"
BIN_DIR="${HOME}/.local/bin"
ICON_DIR="${HOME}/.local/share/icons"
DESKTOP_DIR="${HOME}/.local/share/applications"

SCRIPT_DIR=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "[Aether Pilot] Error: python3 (3.10+) is required." >&2
  exit 1
fi

echo "[Aether Pilot] Setting up environment in ${VENV_DIR}..."
mkdir -p "${INSTALL_HOME}" "${BIN_DIR}" "${ICON_DIR}"
python3 -m venv "${VENV_DIR}"

"${VENV_DIR}/bin/pip" install -q --upgrade pip
if [[ -n "${SCRIPT_DIR}" && -f "${SCRIPT_DIR}/pyproject.toml" ]]; then
  echo "[Aether Pilot] Installing from local checkout: ${SCRIPT_DIR}"
  "${VENV_DIR}/bin/pip" install -q "${SCRIPT_DIR}"
else
  echo "[Aether Pilot] Installing from GitHub (dromadi/aether-pilot)..."
  "${VENV_DIR}/bin/pip" install -q "git+https://github.com/dromadi/aether-pilot.git"
fi

ln -sf "${VENV_DIR}/bin/aether-pilot" "${BIN_DIR}/aether-pilot"

"${VENV_DIR}/bin/python" - <<'PY'
from pathlib import Path
from PIL import Image, ImageDraw

size = 256
img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
draw = ImageDraw.Draw(img)
draw.ellipse((10, 10, size - 10, size - 10), fill=(15, 23, 42, 245))
draw.ellipse((36, 36, size - 36, size - 36), outline=(56, 189, 248, 255), width=12)
draw.ellipse((62, 62, size - 62, size - 62), fill=(14, 165, 233, 110))
draw.ellipse((88, 88, size - 88, size - 88), fill=(125, 211, 252, 255))

out = Path.home() / ".local" / "share" / "icons" / "aether-pilot.png"
out.parent.mkdir(parents=True, exist_ok=True)
img.save(out, format="PNG")
PY

if [[ "$(uname -s)" == "Linux" ]]; then
  mkdir -p "${DESKTOP_DIR}"
  DESKTOP_FILE="${DESKTOP_DIR}/aether-pilot.desktop"
  cat > "${DESKTOP_FILE}" <<EOF
[Desktop Entry]
Type=Application
Name=Aether Pilot
Comment=Open-source real-time voice, vision, Accessibility & Browser CDP AI agent
Exec=${VENV_DIR}/bin/aether-pilot
Icon=${ICON_DIR}/aether-pilot.png
Categories=Utility;Development;
Terminal=false
EOF
  chmod +x "${DESKTOP_FILE}"
  echo "[Aether Pilot] Created Linux App Launcher entry: ${DESKTOP_FILE}"
fi

echo "[Aether Pilot] Installed! Run 'aether-pilot' (ensure ${BIN_DIR} is on PATH)."
