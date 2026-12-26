#!/usr/bin/env bash
# 通用只读服务器健康巡检 + 配置异地快照 + 漂移检测脚本
# 铁律：只从服务器「拉」，绝不向服务器「推」任何文件
#
# 用法示例：
#   SSH_TARGET="ubuntu@your-server.example.com" \
#   SSH_KEY="$HOME/.ssh/id_ed25519" \
#   REMOTE_CONF_PARENT="/opt/your-app" \
#   REMOTE_CONF_NAME="conf" \
#   SNAP_ROOT="$HOME/.local/share/server-snapshots" \
#   bash recipes/server-health-guard/health_guard.sh
#
# 退出码：0=一切正常  1=故障  2=服务正常但检测到配置漂移
set -uo pipefail

HOST="${SSH_TARGET:-}"
KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519}"
REMOTE_CONF_PARENT="${REMOTE_CONF_PARENT:-/opt/app}"
REMOTE_CONF_NAME="${REMOTE_CONF_NAME:-conf}"
SNAP_ROOT="${SNAP_ROOT:-$HOME/.local/share/open-jarvis-snapshots}"
KEEP="${SNAPSHOT_KEEP:-30}"
CHECK_DOMAINS="${CHECK_DOMAINS:-}"

if [ -z "$HOST" ]; then
  echo "用法: SSH_TARGET=user@host [SSH_KEY=~/.ssh/id_ed25519] [REMOTE_CONF_PARENT=/opt/app] [REMOTE_CONF_NAME=conf] $0" >&2
  exit 64
fi

SSH="ssh -i $KEY -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new $HOST"
FAIL=0
DRIFT=""

fail() { FAIL=1; echo "❌ $*"; }
ok()   { echo "✅ $*"; }

mkdir -p "$SNAP_ROOT"

# 1. SSH 连通 + Docker 容器状态检查
CONTAINERS=$($SSH "sudo docker ps --format '{{.Names}}|{{.Status}}'" 2>&1)
if [ $? -ne 0 ]; then
  echo "❌ SSH 或 docker 查询失败: $CONTAINERS"
  exit 1
fi
while IFS='|' read -r name status; do
  [ -z "$name" ] && continue
  case "$status" in
    Up\ *) ok "容器 $name: $status" ;;
    *)     fail "容器 $name: $status" ;;
  esac
done <<< "$CONTAINERS"

# 2. 配置目录流式快照（不在服务器留临时文件）
TODAY=$(date +%F)
SNAP="$SNAP_ROOT/$TODAY"
mkdir -p "$SNAP"
if ! $SSH "sudo tar czf - -C '$REMOTE_CONF_PARENT' '$REMOTE_CONF_NAME'" | tar xzf - -C "$SNAP" 2>/dev/null; then
  fail "配置快照拉取失败 ($REMOTE_CONF_PARENT/$REMOTE_CONF_NAME)"
else
  file_cnt=$(find "$SNAP/$REMOTE_CONF_NAME" -type f | wc -l | tr -d ' ')
  ok "配置快照已拉取 → $SNAP/$REMOTE_CONF_NAME（${file_cnt} 个文件）"
fi

# 3. 与上一份快照对比（捕获未记录的配置漂移）
PREV=$(ls -1d "$SNAP_ROOT"/2* 2>/dev/null | grep -v "/$TODAY" | sort | tail -1 || true)
if [ -n "${PREV:-}" ] && [ -d "$SNAP/$REMOTE_CONF_NAME" ] && [ -d "$PREV/$REMOTE_CONF_NAME" ]; then
  DRIFT=$(diff -rq "$PREV/$REMOTE_CONF_NAME" "$SNAP/$REMOTE_CONF_NAME" 2>/dev/null | head -20 || true)
  if [ -n "$DRIFT" ]; then
    echo "⚠️ 配置漂移（对比 ${PREV}）:"
    echo "$DRIFT" | sed 's/^/   /'
  else
    ok "配置与上一份快照一致，无漂移"
  fi
fi

# 4. 站点 HTTP 探活（优先使用环境变量 CHECK_DOMAINS="a.com,b.com"，否则尝试从 Caddy 配置解析）
DOMAINS=""
if [ -n "$CHECK_DOMAINS" ]; then
  DOMAINS=$(printf '%s' "$CHECK_DOMAINS" | tr ',' ' ')
elif [ -d "$SNAP/$REMOTE_CONF_NAME" ]; then
  DOMAINS=$(grep -hE '^[A-Za-z0-9.*_-]+([[:space:]]*\{|:[0-9]+[[:space:]]*\{|[[:space:]]*,)' \
      "$SNAP/$REMOTE_CONF_NAME/sites/"*.caddy "$SNAP/$REMOTE_CONF_NAME/Caddyfile" 2>/dev/null \
    | sed -E 's/[[:space:]]*\{[[:space:]]*$//; s/^[[:space:]]+|[[:space:]]+$//g' \
    | tr ',' '\n' | sed -E 's#^[a-z]+://##; s/:[0-9]+$//' \
    | grep -E '^[A-Za-z0-9][A-Za-z0-9.-]*\.[A-Za-z]{2,}$' | sort -u || true)
fi

if [ -n "$DOMAINS" ]; then
  for d in $DOMAINS; do
    code=$(curl -s -m 15 -o /dev/null -w '%{http_code}' "https://$d/" || echo 000)
    case "$code" in
      000) fail "站点 $d 无响应" ;;
      5*)  fail "站点 $d HTTP $code" ;;
      *)   ok "站点 $d HTTP $code" ;;
    esac
  done
else
  echo "ℹ️ 未指定 CHECK_DOMAINS 且未发现 Caddy 站点配置，已跳过 HTTP 探活。"
fi

# 5. 旧快照自动轮转（仅删 YYYY-MM-DD 命名目录）
SNAPS=$(ls -1d "$SNAP_ROOT"/[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9] 2>/dev/null | sort || true)
TOTAL=$(printf '%s\n' "$SNAPS" | grep -c . || true)
if [ "${TOTAL:-0}" -gt "$KEEP" ]; then
  printf '%s\n' "$SNAPS" | head -n $((TOTAL - KEEP)) | while read -r old; do
    rm -rf "$old" && echo "🧹 清理旧快照 $(basename "$old")"
  done
fi

[ $FAIL -eq 1 ] && exit 1
[ -n "${DRIFT:-}" ] && exit 2
exit 0
