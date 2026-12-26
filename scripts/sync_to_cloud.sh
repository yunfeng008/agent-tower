#!/bin/bash
# 将 Mac 本地 Markdown 知识库单向增量同步至云服务器（Mac 永远为主本，云端只读镜像）
# 用法:
#   CLOUD_SSH="ubuntu@your-server" CLOUD_SSH_KEY="$HOME/.ssh/your_key" \
#   CLOUD_KB_ROOT="/opt/open-jarvis/local/data/kb_mirror" \
#   LOCAL_KB_PAIRS="notes:$HOME/Notes|reading:$HOME/Reading" bash scripts/sync_to_cloud.sh
set -euo pipefail

: "${CLOUD_SSH:?请设置 CLOUD_SSH，例如 ubuntu@your-server}"
: "${CLOUD_KB_ROOT:?请设置 CLOUD_KB_ROOT，例如 /opt/open-jarvis/local/data/kb_mirror}"
: "${LOCAL_KB_PAIRS:?请设置 LOCAL_KB_PAIRS，格式为 id:本地路径（用 | 或空格分隔）}"

SSH_CMD="ssh -o BatchMode=yes -o ConnectTimeout=10"
if [ -n "${CLOUD_SSH_KEY:-}" ]; then
  SSH_CMD="${SSH_CMD} -i ${CLOUD_SSH_KEY}"
fi

# 支持用 | 分隔（安全支持含空格路径），兼容旧版空格分隔
if [[ "$LOCAL_KB_PAIRS" == *"|"* ]]; then
  IFS='|' read -r -a PAIRS <<< "$LOCAL_KB_PAIRS"
else
  read -r -a PAIRS <<< "$LOCAL_KB_PAIRS"
fi

for pair in "${PAIRS[@]}"; do
  [ -z "$pair" ] && continue
  kb_id="${pair%%:*}"
  src_dir="${pair#*:}"
  if [ ! -d "$src_dir" ]; then
    echo "跳过不存在的目录: $src_dir"
    continue
  fi
  echo "同步知识库 [${kb_id}]: ${src_dir} -> ${CLOUD_SSH}:${CLOUD_KB_ROOT}/${kb_id}/"
  $SSH_CMD "$CLOUD_SSH" "mkdir -p '${CLOUD_KB_ROOT}/${kb_id}'"
  rsync -avz --delete -e "$SSH_CMD" --include='*/' --include='*.md' --exclude='*' "${src_dir}/" "${CLOUD_SSH}:${CLOUD_KB_ROOT}/${kb_id}/"
done
echo "全部知识库同步完成。"
