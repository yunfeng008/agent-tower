#!/bin/bash
# Open-Jarvis 5 分钟快速初始化脚本
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mkdir -p "$ROOT/local/data" "$ROOT/local/materials" "$ROOT/local/kb/notes" "$ROOT/local/kb/reading"

[ -f "$ROOT/local/config.json" ] || cp "$ROOT/config.example.json" "$ROOT/local/config.json"
[ -f "$ROOT/local/profile.json" ] || cp "$ROOT/profile.example.json" "$ROOT/local/profile.json"
[ -f "$ROOT/local/projects.md" ] || cp "$ROOT/projects.example.md" "$ROOT/local/projects.md"
[ -f "$ROOT/local/events.json" ] || cp "$ROOT/events.example.json" "$ROOT/local/events.json"

echo "✅ 已在 $ROOT/local/ 初始化私有配置（已由 .gitignore 永久隔离，不会提交到 Git）。"
echo ""
echo "下一步："
echo "  1. 将你的 OpenAI 兼容模型 API Key 写入 local/api.key（或设置 OPEN_JARVIS_API_KEY 环境变量）"
echo "  2. 按需编辑 local/profile.json 与 local/projects.md"
echo "  3. 启动服务：python3 -m open_jarvis serve"
echo ""
echo "正在执行本机环境自检："
python3 -m open_jarvis check
