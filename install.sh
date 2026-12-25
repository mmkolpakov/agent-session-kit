#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX_DIR="${ASKIT_PREFIX:-${PREFIX:-$HOME/.local}}"
BIN_DIR="${ASKIT_BIN_DIR:-${AGENT_BIN_DIR:-$PREFIX_DIR/bin}}"
SYSTEMD_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
INSTALL_TIMER=0

usage() {
  cat <<'EOF'
Usage: ./install.sh [--prefix <dir>] [--with-systemd]

Installs `agent-session-kit` (and short alias `askit`) into $PREFIX/bin
(default: ~/.local/bin, or $ASKIT_PREFIX / $PREFIX / $ASKIT_BIN_DIR)
using the local checkout with zero external dependencies (Python >= 3.10).

Options:
  --prefix <dir>   Install prefix (sets BIN_DIR=<dir>/bin, e.g. --prefix "$WORK/.local").
  --with-systemd   Install user systemd service + 12h backup timer templates.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --prefix)
      [[ $# -ge 2 ]] || { echo "--prefix requires a path" >&2; exit 1; }
      PREFIX_DIR="$2"
      BIN_DIR="$PREFIX_DIR/bin"
      shift 2
      ;;
    --with-systemd) INSTALL_TIMER=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 1 ;;
  esac
done

python3 -c 'import sys; assert sys.version_info >= (3, 10), "Python 3.10+ required"'

mkdir -p "$BIN_DIR"

cat > "${BIN_DIR}/agent-session-kit" <<EOF
#!/usr/bin/env bash
set -euo pipefail
PYTHONPATH="${REPO_DIR}\${PYTHONPATH:+:\$PYTHONPATH}" exec python3 -m agent_session_kit "\$@"
EOF
chmod 755 "${BIN_DIR}/agent-session-kit"
ln -sf "${BIN_DIR}/agent-session-kit" "${BIN_DIR}/askit"

echo "Installed: ${BIN_DIR}/agent-session-kit (alias: ${BIN_DIR}/askit)"

if [[ "$INSTALL_TIMER" -eq 1 ]]; then
  mkdir -p "$SYSTEMD_DIR"
  sed "s|__BIN_DIR__|${BIN_DIR}|g" \
    "${REPO_DIR}/systemd/agent-session-backup.service.template" \
    > "${SYSTEMD_DIR}/agent-session-backup.service"
  cp "${REPO_DIR}/systemd/agent-session-backup.timer" \
    "${SYSTEMD_DIR}/agent-session-backup.timer"
  echo "Installed systemd units in ${SYSTEMD_DIR}."
  echo "Enable with: systemctl --user daemon-reload && systemctl --user enable --now agent-session-backup.timer"
fi
