#!/usr/bin/env bash
# Install WayGo skill into Antigravity (~/.gemini/config/skills) and Claude Code (~/.claude/skills) via symlinks.
set -euo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_NAME="waygo"

TARGETS=(
  "${HOME}/.gemini/config/skills"
  "${HOME}/.claude/skills"
)

echo "Installing WayGo skill from: ${SKILL_DIR}"
chmod +x "${SKILL_DIR}/scripts/waygo.py" "${SKILL_DIR}/scripts/mcp_server.py" "${SKILL_DIR}/scripts/http_bridge.py"

for dir in "${TARGETS[@]}"; do
  mkdir -p "${dir}"
  link_path="${dir}/${SKILL_NAME}"
  if [ -L "${link_path}" ] || [ -e "${link_path}" ]; then
    rm -rf "${link_path}"
  fi
  ln -s "${SKILL_DIR}" "${link_path}"
  echo "  -> Linked ${link_path} -> ${SKILL_DIR}"
done

echo "Done! Verify with: python3 \"${SKILL_DIR}/scripts/waygo.py\" status"
