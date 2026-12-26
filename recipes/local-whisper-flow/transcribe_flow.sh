#!/usr/bin/env bash
# 通用本地语音转写流水线：上传音频 → 轮询本地转写服务 → 导出 docx / txt / 可选摘要
# 兼容任意提供 POST /api/jobs、GET /api/jobs/<id>、GET /api/jobs/<id>/download/<fmt> 的本地服务
#
# 用法:
#   TRANSCRIBE_URL="http://127.0.0.1:8765" \
#   bash recipes/local-whisper-flow/transcribe_flow.sh [-d general|meeting|lecture] [-o 输出目录] [-t 超时秒] [-f docx|txt|both] [-s] [-p] <音频文件>
set -euo pipefail

BASE="${TRANSCRIBE_URL:-http://127.0.0.1:8765}"
DOMAIN="general"
OUTDIR=""
KIND="docx"
SUMMARIZE="false"
POLISH="false"
TIMEOUT=14400
PY_BIN="${PYTHON_BIN:-python3}"

while getopts "d:o:t:f:sp" opt; do
  case "$opt" in
    d) DOMAIN="$OPTARG" ;;
    o) OUTDIR="$OPTARG" ;;
    t) TIMEOUT="$OPTARG" ;;
    f) KIND="$OPTARG" ;;
    s) SUMMARIZE="true" ;;
    p) POLISH="true" ;;
    *) echo "用法: $0 [-d domain] [-o outdir] [-t timeout_sec] [-f docx|txt|both] [-s] [-p] <audio>" >&2; exit 64 ;;
  esac
done
shift $((OPTIND - 1))
[ $# -ge 1 ] || { echo "缺音频文件参数" >&2; exit 64; }
AUDIO="$1"
[ -f "$AUDIO" ] || { echo "文件不存在: $AUDIO" >&2; exit 66; }

case "${KIND}" in
  docx|txt) ;;
  both) KIND="txt docx" ;;
  *) KIND="docx" ;;
esac

log() { echo "[flow $(date '+%H:%M:%S')] $*" >&2; }

if ! curl -sf -m 3 "$BASE/api/jobs" >/dev/null 2>&1; then
  echo "❌ 无法连接本地转写服务: $BASE（请先启动服务或设置 TRANSCRIBE_URL）" >&2
  exit 69
fi

log "上传: $(basename "$AUDIO") (domain=$DOMAIN, polish=$POLISH, summarize=$SUMMARIZE)"
JOB_JSON=$(curl -sf -F "file=@$AUDIO" -F "domain=$DOMAIN" -F "polish=$POLISH" -F "summarize=$SUMMARIZE" "$BASE/api/jobs")
JOB_ID=$(printf '%s' "$JOB_JSON" | "$PY_BIN" -c 'import json,sys; print(json.load(sys.stdin)["id"])')
log "任务 ID: $JOB_ID"

start=$(date +%s)
while :; do
  sleep 20
  J=$(curl -sf -m 10 "$BASE/api/jobs/$JOB_ID") || { log "查询失败，重试"; continue; }
  ST=$(printf '%s' "$J" | "$PY_BIN" -c 'import json,sys; d=json.load(sys.stdin); print(d.get("status",""))')
  PG=$(printf '%s' "$J" | "$PY_BIN" -c 'import json,sys; d=json.load(sys.stdin); print(str(d.get("progress",""))+","+str(d.get("stage",""))+","+str(d.get("message","")))')
  log "状态: $ST ($PG)"
  [ "$ST" = "done" ] && break
  if [ "$ST" = "failed" ]; then
    ERR=$(printf '%s' "$J" | "$PY_BIN" -c 'import json,sys; print(json.load(sys.stdin).get("error",""))')
    echo "转写失败: $ERR" >&2
    exit 1
  fi
  [ $(( $(date +%s) - start )) -gt "$TIMEOUT" ] && { echo "超时（${TIMEOUT}s）" >&2; exit 1; }
done

[ -n "$OUTDIR" ] || OUTDIR="$(dirname "$AUDIO")"
mkdir -p "$OUTDIR"
base=$(basename "${AUDIO%.*}")
ts=$(date +%Y%m%d-%H%M%S)
for kind in $KIND; do
  OUT="$OUTDIR/$base.$kind"
  if [ -e "$OUT" ]; then
    OUT="$OUTDIR/$base.$ts.$kind"
    log "同名 $kind 已存在，改存: $(basename "$OUT")"
  fi
  curl -sf -m 300 "$BASE/api/jobs/$JOB_ID/download/$kind" -o "$OUT"
  [ -s "$OUT" ] || { echo "$kind 下载为空" >&2; exit 1; }
  log "完成: $OUT"
  case $kind in docx) echo "DOCX=$OUT" ;; txt) echo "TXT=$OUT" ;; esac
done

if [ "$SUMMARIZE" = "true" ]; then
  SUM_OUT="$OUTDIR/${base}_摘要.md"
  if [ -e "$SUM_OUT" ]; then
    SUM_OUT="$OUTDIR/${base}_摘要.$ts.md"
  fi
  if curl -sf -m 60 "$BASE/api/jobs/$JOB_ID/download/summary_md" -o "$SUM_OUT" && [ -s "$SUM_OUT" ]; then
    log "摘要完成: $SUM_OUT"
    echo "SUMMARY=$SUM_OUT"
  else
    rm -f "$SUM_OUT"
    log "摘要未生成（请检查转写服务摘要配置）"
  fi
fi
