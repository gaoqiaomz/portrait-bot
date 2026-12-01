#!/usr/bin/env bash
# 部署前自检：在 NAS 上、docker compose up 之前跑一次。
#   bash preflight.sh
set -u
cd "$(dirname "$0")" || exit 1

FAIL=0
WARN=0
ok()   { printf '  \033[32m OK \033[0m %s\n' "$1"; }
bad()  { printf '  \033[31mFAIL\033[0m %s\n' "$1"; FAIL=$((FAIL+1)); }
warn() { printf '  \033[33mWARN\033[0m %s\n' "$1"; WARN=$((WARN+1)); }
hdr()  { printf '\n%s\n' "$1"; }

get_env() { grep -E "^$1=" .env 2>/dev/null | head -1 | cut -d= -f2- | tr -d '\r' ; }
human_gb() { awk -v k="$1" 'BEGIN{printf "%.1f", k/1024/1024}'; }

hdr "1. .env"
if [ ! -f .env ]; then
  bad ".env 不存在（先 cp .env.example .env 再填）"
else
  ok ".env 存在"
  TOKEN=$(get_env TG_BOT_TOKEN)
  API_ID=$(get_env TG_API_ID)
  API_HASH=$(get_env TG_API_HASH)
  PROXY=$(get_env TG_PROXY)
  WEBPASS=$(get_env WEB_PASSWORD)
  ALLOW=$(get_env TG_ALLOWED_USER_IDS)

  case "$TOKEN" in
    [0-9]*:[A-Za-z0-9_-]*) ok "TG_BOT_TOKEN 格式正常" ;;
    "") bad "TG_BOT_TOKEN 为空" ;;
    *) bad "TG_BOT_TOKEN 格式可疑（应是 数字:字母数字）" ;;
  esac

  case "$API_ID" in
    "" ) bad "TG_API_ID 为空（https://my.telegram.org）" ;;
    *[!0-9]*) bad "TG_API_ID 必须是纯数字" ;;
    *) ok "TG_API_ID = $API_ID" ;;
  esac

  if printf '%s' "$API_HASH" | grep -Eq '^[0-9a-f]{32}$'; then
    ok "TG_API_HASH 32 位十六进制"
  else
    bad "TG_API_HASH 应为 32 位小写十六进制"
  fi

  case "$PROXY" in
    "") warn "TG_PROXY 为空：容器会直连 Telegram，大陆网络下大概率连不上" ;;
    http://*|socks5://*|socks4://*) ok "TG_PROXY = $PROXY" ;;
    *) bad "TG_PROXY 需写成 http://IP:端口 或 socks5://IP:端口" ;;
  esac

  if [ -z "$WEBPASS" ] || [ "$WEBPASS" = "change-me" ]; then
    bad "WEB_PASSWORD 为空或还是 change-me，WebUI 会暴露在图库上"
  else
    ok "WEB_PASSWORD 已设置（${#WEBPASS} 位）"
  fi

  [ -z "$ALLOW" ] && warn "TG_ALLOWED_USER_IDS 为空：任何搜到 bot 的人都能往你 NAS 丢文件"
fi

hdr "2. 图库路径与权限"
LIB=$(grep -E '^[[:space:]]*-[[:space:]]*/[^:]+:/library' docker-compose.yml 2>/dev/null \
      | head -1 | sed -E 's/^[[:space:]]*-[[:space:]]*([^:]+):.*/\1/')
if [ -z "$LIB" ]; then
  bad "在 docker-compose.yml 里找不到 /library 的挂载行"
elif [ ! -d "$LIB" ]; then
  bad "宿主机路径不存在：$LIB"
else
  ok "图库路径存在：$LIB"
  if touch "$LIB/.preflight_write" 2>/dev/null; then
    rm -f "$LIB/.preflight_write"
    ok "图库可写"
  else
    bad "图库不可写（chown -R <PUID>:<PGID> \"$LIB\"）"
  fi
  AVAIL=$(df -Pk "$LIB" 2>/dev/null | awk 'NR==2{print $4}')
  if [ -n "${AVAIL:-}" ]; then
    GB=$(human_gb "$AVAIL")
    if awk -v g="$GB" 'BEGIN{exit (g<20)?0:1}'; then
      warn "剩余空间 ${GB}GB，3GB 包峰值要 6~9GB"
    else
      ok "剩余空间 ${GB}GB"
    fi
  fi
fi

hdr "3. 目录与规则文件"
[ -d config ] && ok "config/ 存在" || bad "config/ 不存在"
[ -f config/config.yaml ] && ok "config/config.yaml 存在" || bad "config/config.yaml 缺失"
[ -f config/passwords.txt ] && ok "config/passwords.txt 存在" || bad "config/passwords.txt 缺失"
if [ -f config/passwords.txt ]; then
  N=$(grep -vcE '^[[:space:]]*($|#)' config/passwords.txt 2>/dev/null)
  N=${N:-0}
  [ "$N" -gt 0 ] && ok "密码本 $N 条" || warn "密码本为空：加密包会解不开"
fi
mkdir -p data 2>/dev/null && ok "data/ 存在" || bad "data/ 建不了"

hdr "4. 运行环境"
if command -v docker >/dev/null 2>&1; then
  ok "docker $(docker --version 2>/dev/null | awk '{print $3}' | tr -d ,)"
  if docker compose version >/dev/null 2>&1; then
    ok "docker compose 可用"
  elif command -v docker-compose >/dev/null 2>&1; then
    warn "只有 docker-compose（旧版），命令要写 docker-compose 而不是 docker compose"
  else
    bad "docker compose 不可用"
  fi
else
  warn "没找到 docker（如果你不在 NAS 上跑这条检查，忽略）"
fi

PORT=$(get_env WEB_PORT)
PORT=${PORT:-8099}
if command -v ss >/dev/null 2>&1; then
  ss -ltn 2>/dev/null | grep -q ":$PORT " && bad "$PORT 已被占用，在 .env 里改 WEB_PORT" || ok "$PORT 空闲"
elif command -v netstat >/dev/null 2>&1; then
  netstat -ltn 2>/dev/null | grep -q ":$PORT " && bad "$PORT 已被占用，在 .env 里改 WEB_PORT" || ok "$PORT 空闲"
else
  warn "没有 ss/netstat，跳过端口检查"
fi

hdr "结论"
if [ "$FAIL" -eq 0 ]; then
  printf '  \033[32m可以启动了\033[0m（警告 %d 条）\n\n' "$WARN"
  printf '  docker compose up -d --build\n  docker compose logs -f --tail=40\n'
  exit 0
else
  printf '  \033[31m有 %d 项必须先修\033[0m（警告 %d 条）\n' "$FAIL" "$WARN"
  exit 1
fi
