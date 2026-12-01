#!/usr/bin/env bash
# 清理归档的原压缩包：bash clean_archives.sh [天数] [--dry-run]
#   默认保留 7 天
set -euo pipefail
cd "$(dirname "$0")"

DAYS=7
DRY=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY=1 ;;
    ''|*[!0-9]*) ;;
    *) DAYS="$arg" ;;
  esac
done

DIR="${ARCHIVE_DIR:-$(pwd)/data/archives}"
LOG="${LOG_FILE:-$(pwd)/data/logs/clean.log}"
mkdir -p "$(dirname "$LOG")"

if [ ! -d "$DIR" ]; then
  echo "归档目录不存在：$DIR" | tee -a "$LOG"
  exit 0
fi

COUNT=$(find "$DIR" -type f -mtime +"$DAYS" 2>/dev/null | wc -l | tr -d ' ')
SIZE=$(find "$DIR" -type f -mtime +"$DAYS" -exec du -ck {} + 2>/dev/null | tail -1 | awk '{printf "%.1f", $1/1024}')

STAMP=$(date '+%Y-%m-%d %H:%M:%S')
if [ "$DRY" = "1" ]; then
  echo "[$STAMP] 试运行：$DAYS 天前的文件 $COUNT 个，共 ${SIZE:-0}MB" | tee -a "$LOG"
  find "$DIR" -type f -mtime +"$DAYS" -exec ls -lh {} + 2>/dev/null | head -20 || true
  echo "（共 $COUNT 个，上面最多显示 20 个）"
  exit 0
fi

find "$DIR" -type f -mtime +"$DAYS" -delete >/dev/null 2>&1 || true
# 顺手清掉变空的作者目录（保留 archives 根目录本身）
find "$DIR" -mindepth 1 -type d -empty -delete >/dev/null 2>&1 || true
echo "[$STAMP] 已清理 $DAYS 天前的归档 $COUNT 个，释放 ${SIZE:-0}MB" | tee -a "$LOG"

# 日志超过 500 行就截断
if [ -f "$LOG" ] && [ "$(wc -l < "$LOG")" -gt 500 ]; then
  tail -300 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
fi
