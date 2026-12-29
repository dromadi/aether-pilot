#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${REPO_ROOT}"

PYTHON_BIN="${PYTHON:-$(command -v python || command -v python3)}"
"${PYTHON_BIN}" "${SCRIPT_DIR}/build_binary.py" --onedir-linux

APP_DIR="${REPO_ROOT}/AppDir"
rm -rf "${APP_DIR}"
mkdir -p "${APP_DIR}/usr/bin"

cp -r "${REPO_ROOT}/dist/AetherPilot/." "${APP_DIR}/usr/bin/"
ln -sf AetherPilot "${APP_DIR}/usr/bin/aether-pilot"
cp "${SCRIPT_DIR}/assets/icon.png" "${APP_DIR}/aether-pilot.png"
ln -sf aether-pilot.png "${APP_DIR}/.DirIcon"

cat > "${APP_DIR}/aether-pilot.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=Aether Pilot
Comment=Open-source real-time voice, vision, Accessibility & Browser CDP AI agent
Exec=aether-pilot
Icon=aether-pilot
Categories=Utility;
Terminal=false
EOF

cat > "${APP_DIR}/AppRun" <<'EOF'
#!/usr/bin/env bash
HERE="$(dirname "$(readlink -f "$0")")"
exec "${HERE}/usr/bin/AetherPilot" "$@"
EOF
chmod +x "${APP_DIR}/AppRun"

# Both end up in what users run: the tool builds the file, the runtime is its first part.
# Fixed versions with their checksums, so that nobody else can change them.
TOOL="${REPO_ROOT}/build/appimagetool-1.9.1-x86_64.AppImage"
RUNTIME="${REPO_ROOT}/build/runtime-20251108-x86_64"

fetch() { # file, SHA-256, address
  mkdir -p "$(dirname "$1")"
  [[ -f "$1" ]] || curl -fsSL -o "$1" "$3"
  if ! echo "$2  $1" | sha256sum --check --quiet -; then
    rm -f "$1"
    echo "Checksum mismatch: $3" >&2
    exit 1
  fi
}

fetch "${TOOL}" ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0 \
  "https://github.com/AppImage/appimagetool/releases/download/1.9.1/appimagetool-x86_64.AppImage"
fetch "${RUNTIME}" 2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d \
  "https://github.com/AppImage/type2-runtime/releases/download/20251108/runtime-x86_64"
chmod +x "${TOOL}"

mkdir -p "${REPO_ROOT}/dist"
OUT_APPIMAGE="${REPO_ROOT}/dist/AetherPilot-Linux-x86_64.AppImage"
ARCH=x86_64 APPIMAGE_EXTRACT_AND_RUN=1 "${TOOL}" --runtime-file "${RUNTIME}" "${APP_DIR}" "${OUT_APPIMAGE}"
chmod +x "${OUT_APPIMAGE}"
echo "Built Linux AppImage: ${OUT_APPIMAGE}"
