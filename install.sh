#!/usr/bin/env bash
# Install WayGo skill into Antigravity (~/.gemini/config/skills) and Claude Code (~/.claude/skills).
# - In an interactive terminal, launches the guided setup wizard right after linking.
# - When called by an AI Agent (non-TTY or --non-interactive / -y), finishes cleanly without blocking.
set -euo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_NAME="waygo"
NON_INTERACTIVE=0

for arg in "$@"; do
  case "$arg" in
    --non-interactive|-y|--yes)
      NON_INTERACTIVE=1
      ;;
  esac
done

if ! command -v python3 >/dev/null 2>&1 || ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
  echo "Error: python3 (>= 3.10) is required to run WayGo." >&2
  exit 1
fi

TARGETS=(
  "${HOME}/.gemini/config/skills"
  "${HOME}/.claude/skills"
)

echo "Installing WayGo from: ${SKILL_DIR}"
# Check every target before writing any link. A checkout in the skill directory
# itself, or a symlink already pointing to our checkout, needs no replacement.
for dir in "${TARGETS[@]}"; do
  link_path="${dir}/${SKILL_NAME}"
  if [[ ( -L "${link_path}" || -e "${link_path}" ) && ! "${link_path}" -ef "${SKILL_DIR}" ]]; then
    echo "Installation stopped. Existing path left untouched: ${link_path}" >&2
    exit 1
  fi
done

python3 "${SKILL_DIR}/scripts/waygo.py" status >/dev/null
for dir in "${TARGETS[@]}"; do
  link_path="${dir}/${SKILL_NAME}"
  if [[ "${link_path}" -ef "${SKILL_DIR}" ]]; then
    echo "  -> Already installed at ${link_path}"
    continue
  fi
  mkdir -p "${dir}"
  python3 -c 'import os, sys; os.symlink(*sys.argv[1:])' "${SKILL_DIR}" "${link_path}"
  echo "  -> Linked ${link_path} -> ${SKILL_DIR}"
done

echo "Installation verified:"

if [ "${NON_INTERACTIVE}" -eq 0 ] && [ -t 0 ] && [ -t 1 ]; then
  exec python3 "${SKILL_DIR}/scripts/waygo.py" setup
else
  echo "WayGo is installed and ready for your AI Agent."
fi
