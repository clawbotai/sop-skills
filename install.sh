#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
SKILLS_DEST="${HOME}/.gemini/config/skills"
SCENES_DEST="${HOME}/.config/agent-cast/scenes"

mkdir -p "${SKILLS_DEST}" "${SCENES_DEST}"

for skill_dir in "${REPO_DIR}"/skills/*; do
  [ -d "${skill_dir}" ] || continue
  skill_name="$(basename "${skill_dir}")"
  mkdir -p "${SKILLS_DEST}/${skill_name}"
  rsync -a --delete --exclude 'scenes/' --exclude '__pycache__/' "${skill_dir}/" "${SKILLS_DEST}/${skill_name}/"
  echo "[install] synced skill: ${skill_name} -> ${SKILLS_DEST}/${skill_name}"

  if [ -d "${skill_dir}/scenes" ]; then
    rsync -a "${skill_dir}/scenes/" "${SCENES_DEST}/"
    echo "[install] synced scenes from ${skill_name} -> ${SCENES_DEST}"
  fi
done

echo "[install] done."
