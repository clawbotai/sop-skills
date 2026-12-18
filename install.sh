#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
CANONICAL_DIR="${HOME}/.agents/skills"
SCENES_DEST="${HOME}/.config/agent-cast/scenes"

# Agent tool skill directories to symlink from ~/.agents/skills/<name>
AGENT_DIRS=(
  "${HOME}/.gemini/config/skills"
  "${HOME}/.codex/skills"
  "${HOME}/.claude/skills"
  "${HOME}/.zcode/skills"
  "${HOME}/.dsh/skills"
  "${HOME}/.workbuddy/skills"
  "${HOME}/.codebuddy/skills"
  "${HOME}/Doubao/skills"
)

mkdir -p "${CANONICAL_DIR}" "${SCENES_DEST}"

for skill_dir in "${REPO_DIR}"/skills/*; do
  [ -d "${skill_dir}" ] || continue
  skill_name="$(basename "${skill_dir}")"
  target="${CANONICAL_DIR}/${skill_name}"

  mkdir -p "${target}"
  rsync -a --delete --exclude 'scenes/' --exclude '__pycache__/' "${skill_dir}/" "${target}/"
  echo "[install] canonical: ${target}"

  for agent_dir in "${AGENT_DIRS[@]}"; do
    [ -d "${agent_dir}" ] || continue
    link_path="${agent_dir}/${skill_name}"
    if [ -L "${link_path}" ]; then
      rm -f "${link_path}"
    elif [ -d "${link_path}" ]; then
      rm -rf "${link_path}"
    fi
    ln -s "${target}" "${link_path}"
    echo "[install] linked:    ${link_path} -> ${target}"
  done

  if [ -d "${skill_dir}/scenes" ]; then
    rsync -a "${skill_dir}/scenes/" "${SCENES_DEST}/"
    echo "[install] scenes:    ${SCENES_DEST}/"
  fi
done

if [ -f "${CANONICAL_DIR}/sop-dev/sop_cast.py" ]; then
  echo "[install] probing installed CLI agents & models..."
  python3 "${CANONICAL_DIR}/sop-dev/sop_cast.py" probe --save || echo "[install] warning: probe failed (ensure agent-cast is set up)"
fi

echo "[install] done."
