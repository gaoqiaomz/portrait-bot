#!/usr/bin/env bash
# 一键部署：sudo bash install.sh
# 在 NAS 上、portrait-bot 目录里执行。幂等，可反复跑。
set -euo pipefail
cd "$(dirname "$0")"

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
ok()  { printf '  \033[32m✓\033[0m %s\n' "$*"; }
die() { printf '\n\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "需要 root 权限，请用：sudo bash install.sh"
[ -f docker-compose.yml ] || die "当前目录没有 docker-compose.yml，确认你 cd 到 portrait-bot 里了"
[ -f .env ] || die ".env 不存在（Mac 上的 .env 没传过来？）"

getenv() { grep -E "^$1=" .env 2>/dev/null | head -1 | cut -d= -f2- | tr -d '\r'; }
PUID=$(getenv PUID); PUID=${PUID:-1026}
PGID=$(getenv PGID); PGID=${PGID:-100}
PORT=$(getenv WEB_PORT); PORT=${PORT:-8099}
PROJECT_DIR=$(pwd)

if docker compose version >/dev/null 2>&1; then
  DC="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
  DC="docker-compose"
else
  die "找不到 docker compose（群晖：套件中心装「容器管理器」，或用 docker-compose）"
fi

say "0/5  环境"
echo "  项目目录 : $PROJECT_DIR"
echo "  文件归属 : $PUID:$PGID"
echo "  WebUI    : http://<NAS_IP>:$PORT"
echo "  命令     : $DC"

say "1/5  准备目录与权限"
mkdir -p data config
chown -R "$PUID:$PGID" data config
chmod 600 .env 2>/dev/null || true
ok "data/ config/ 就绪"

say "2/5  部署前自检"
if bash preflight.sh; then
  ok "自检通过"
else
  die "自检有 FAIL 项，按上面的提示修掉后再跑一次"
fi

say "3/5  构建镜像（首次要拉 python:3.11-slim，可能几分钟）"
$DC build
ok "镜像构建完成"

say "4/5  启动容器"
$DC up -d
ok "已启动"

say "5/5  等待 WebUI 起来"
if command -v curl >/dev/null 2>&1; then
  READY=0
  for i in $(seq 1 30); do
    if curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then READY=1; break; fi
    sleep 2
  done
  [ "$READY" -eq 1 ] && ok "WebUI 已就绪" || echo "  WebUI 60 秒内没起来，看下面的日志"
else
  echo "  没有 curl，跳过就绪检测"
fi

echo
$DC ps || true
echo
echo "===== 最近 40 行日志 ====="
$DC logs --tail=40 || true

cat <<EOF

===== 接下来 =====
1. 浏览器打开  http://<NAS_IP>:$PORT
   账号 $(getenv WEB_USER) / 密码 $(getenv WEB_PASSWORD)

2. 日志里应出现：
     [web] http://0.0.0.0:8080
     [tg] 已登录 bot @... (id=...)
   没有 [tg] 这行就说明 token / api_id / 代理有问题。

3. 私聊 bot 发 /id，把数字填进 .env 的 TG_ALLOWED_USER_IDS，然后
     sudo $DC up -d

4. 常用排查：
     sudo $DC logs -f --tail=100
     sudo $DC restart

EOF
