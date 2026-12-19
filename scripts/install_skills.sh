#!/usr/bin/env bash
set -euo pipefail

# 将仓库内的 ai-meeting-chat skill 软链接到工作区 .agents/skills/（幂等）
# 默认目标：<ai-meeting 上级目录>/.agents/skills/ai-meeting-chat
# 也可通过参数传入自定义 skills 目录：./scripts/install_skills.sh /path/to/.agents/skills

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SKILL_NAME="ai-meeting-chat"
SRC_DIR="${PROJECT_ROOT}/skills/${SKILL_NAME}"
TARGET_BASE="${1:-$(dirname "${PROJECT_ROOT}")/.agents/skills}"

if [[ ! -f "${SRC_DIR}/SKILL.md" ]]; then
  echo "错误：未找到源 skill 文件 ${SRC_DIR}/SKILL.md" >&2
  exit 1
fi

mkdir -p "${TARGET_BASE}"
link_path="${TARGET_BASE}/${SKILL_NAME}"
if [[ -L "${link_path}" || ! -e "${link_path}" ]]; then
  ln -sfn "${SRC_DIR}" "${link_path}"
  echo "已链接：${link_path} -> ${SRC_DIR}"
else
  echo "跳过（目标已存在且非软链接）：${link_path}" >&2
fi
