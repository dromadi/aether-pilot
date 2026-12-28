#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${REPO_ROOT}"

python3 -m build_tools.build_binary --onedir-linux

APP_DIR="${REPO_ROOT}/AppDir"
rm -rf "${APP_DIR}"
mkdir -p "${APP_DIR}/usr/bin"

cp -r "${REPO_ROOT}/dist/AetherPilot/." "${APP_DIR}/usr/bin/"
cp "${SCRIPT_DIR}/assets/icon.png" "${APP_DIR}/aether-pilot.png"

cat > "${APP_DIR}/aether-pilot.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=Aether Pilot
Comment=Open-source real-time voice, vision, Accessibility & Browser CDP AI agent
Exec=aether-pilot
Icon=aether-pilot
Categories=Utility;Development;
Terminal=false
EOF

cat > "${APP_DIR}/AppRun" <<'EOF'
#!/usr/bin/env bash
HERE="$(dirname "$(readlink -f "$0")")"
exec "${HERE}/usr/bin/AetherPilot" "$@"
EOF
chmod +x "${APP_DIR}/AppRun"

if command -v appimagetool >/dev/null 2>&1; then
  TOOL="appimagetool"
else
  TOOL="${REPO_ROOT}/build/appimagetool-x86_64.AppImage"
  mkdir -p "${REPO_ROOT}/build"
  if [[ ! -x "${TOOL}" ]]; then
    curl -fsSL -o "${TOOL}" \
      "https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage"
    chmod +x "${TOOL}"
  fi
fi

mkdir -p "${REPO_ROOT}/dist"
OUT_APPIMAGE="${REPO_ROOT}/dist/AetherPilot-Linux-x86_64.AppImage"
ARCH=x86_64 APPIMAGE_EXTRACT_AND_RUN=1 "${TOOL}" "${APP_DIR}" "${OUT_APPIMAGE}"
chmod +x "${OUT_APPIMAGE}"
echo "Built Linux AppImage: ${OUT_APPIMAGE}"
