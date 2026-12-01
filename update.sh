#!/usr/bin/env bash
# 增量更新：代码改了之后在 NAS 上跑这个（不用重传 .env / config）
#   sudo bash update.sh               # 只重建重启
#   sudo bash update.sh 2944813055    # 顺便把这个 Telegram ID 加进白名单
set -euo pipefail
cd "$(dirname "$0")"

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
ok()  { printf '  \033[32m✓\033[0m %s\n' "$*"; }
die() { printf '\n\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "需要 root：sudo bash update.sh"
[ -f docker-compose.yml ] || die "当前目录不是 portrait-bot"
[ -f .env ] || die ".env 不见了"

if docker compose version >/dev/null 2>&1; then DC="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then DC="docker-compose"
else die "找不到 docker compose"; fi

getenv() { grep -E "^$1=" .env 2>/dev/null | head -1 | cut -d= -f2- | tr -d '\r'; }
PORT=$(getenv WEB_PORT); PORT=${PORT:-8099}

say "1/4  备份 .env"
cp -a .env ".env.bak.$(date +%Y%m%d-%H%M%S)"
ok "已备份（出问题 cp 回来即可）"

if [ "$#" -gt 0 ]; then
  say "2/4  合并白名单"
  CUR=$(getenv TG_ALLOWED_USER_IDS)
  NEW="$CUR"
  for id in "$@"; do
    case ",$NEW," in
      *",$id,"*) ok "$id 已在白名单" ;;
      *) NEW="${NEW:+$NEW,}$id"; ok "$id 已加入" ;;
    esac
  done
  sed -i "s|^TG_ALLOWED_USER_IDS=.*|TG_ALLOWED_USER_IDS=$NEW|" .env
  echo "  现在：TG_ALLOWED_USER_IDS=$NEW"
else
  say "2/4  白名单"
  echo "  未指定新的 ID，保持：$(getenv TG_ALLOWED_USER_IDS)"
fi

say "3/4  重建镜像（依赖层有缓存，只重跑 COPY 之后的层）"
$DC build
$DC up -d
ok "已启动"

say "4/4  健康检查"
if command -v curl >/dev/null 2>&1; then
  for i in $(seq 1 30); do
    curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1 && { ok "WebUI 就绪"; break; }
    sleep 2
    [ "$i" -eq 30 ] && echo "  60 秒没起来，看日志"
  done
fi

echo
$DC ps || true
echo
echo "===== 最近 25 行日志 ====="
$DC logs --tail=25 || true

cat <<EOF

===== 更新完成 =====
WebUI   http://<NAS_IP>:$PORT
新增页   /passwords  在线编辑密码本
日志关键行：[tg] 已登录 bot @... 出现即正常

常用的：
  sudo $DC logs -f --tail=100
  sudo $DC restart
  cp .env.bak.* .env && sudo $DC up -d     # 配置改错了回滚
EOF
