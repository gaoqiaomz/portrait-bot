#!/usr/bin/env bash
# 救火脚本：把宿主机 ./app 换成一份确定的代码，然后正常重建镜像。
#
#   sudo bash recover.sh                      # 用 ./portrait-bot-deploy.tar.gz
#   sudo bash recover.sh /path/to/pkg.tar.gz  # 指定包
#   sudo bash recover.sh --from-host          # 就用当前 ./app（本机已拷好文件时）
#   sudo bash recover.sh --reset              # 只清旧热更新残留 + 重启，不换代码
#
# 适用：某个页面 500 / 整站打不开 / 不确定宿主机 app 目录是不是完整的。
set -uo pipefail
cd "$(dirname "$0")" || exit 1

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
ok()  { printf '  \033[32m✓\033[0m %s\n' "$*"; }
warn(){ printf '  \033[33m!\033[0m %s\n' "$*"; }
die() { printf '\n\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }

# docker 需要 root；PB_ALLOW_NONROOT=1 仅用于自测脚本逻辑
[ "$(id -u)" -eq 0 ] || [ "${PB_ALLOW_NONROOT:-0}" = "1" ] || die "需要 root：sudo bash recover.sh"
[ -f docker-compose.yml ] || die "当前目录不是 portrait-bot"

MODEL=""; PKG=""
for a in "$@"; do
  case "$a" in
    --reset) MODEL="reset" ;;
    --from-host) MODEL="host" ;;
    -*) die "未知参数：$a" ;;
    *) PKG="$a" ;;
  esac
done

# ---------- 0. 现场 ----------
say "0/5  当前状态"
echo "  app/main.py   : $([ -f app/main.py ] && echo 有 || echo 缺失)"
echo "  app/templates : $([ -d app/templates ] && ls app/templates | tr '\n' ' ' || echo 缺失)"
echo "  热更新残留     : $([ -d data/updates ] && du -sh data/updates 2>/dev/null | cut -f1 || echo 无)"

if [ "$MODEL" = "reset" ]; then
  say "清理 + 重启"
  rm -rf data/updates
  ok "已删除 data/updates（热更新早就关了，留着只会让人误会）"
  docker restart portrait-bot >/dev/null 2>&1 && ok "已重启" || warn "重启失败，检查容器名"
  sleep 5
  docker logs --tail=20 portrait-bot 2>/dev/null || true
  exit 0
fi

# ---------- 1. 取代码 ----------
WORK=$(mktemp -d /tmp/pb-recover.XXXXXX) || die "建临时目录失败"
trap 'rm -rf "$WORK"' EXIT

if [ "$MODEL" = "host" ]; then
  say "1/5  使用宿主机现有 ./app"
  [ -f app/main.py ] || die "宿主机 ./app/main.py 不存在，请去掉 --from-host 并指定 tar 包"
  cp -a app "$WORK/app" || die "复制失败"
else
  say "1/5  解开更新包"
  if [ -z "$PKG" ]; then
    for c in ./portrait-bot-deploy.tar.gz ../portrait-bot-deploy.tar.gz /tmp/portrait-bot-deploy.tar.gz; do
      [ -f "$c" ] && { PKG="$c"; break; }
    done
  fi
  [ -n "$PKG" ] && [ -f "$PKG" ] || die "找不到 tar 包：放到本目录，或用参数指定路径"
  ok "用 $PKG"
  tar xzf "$PKG" -C "$WORK" || die "解包失败"
  SRC=""
  for c in "$WORK/portrait-bot/app" "$WORK/app"; do
    [ -f "$c/main.py" ] && { SRC="$c"; break; }
  done
  [ -n "$SRC" ] || die "包里没有 app/main.py（结构不对）"
  if [ "$SRC" != "$WORK/app" ]; then
    mv "$SRC" "$WORK/app" || die "整理目录失败"
  fi
  ok "解出 $(find "$WORK/app" -type f | wc -l | tr -d ' ') 个文件"
fi

# ---------- 2. 自检 ----------
say "2/5  自检这份代码"
MISS=""
for f in main.py web.py config.py worker.py tg.py db.py organize.py extract.py volumes.py llm.py updater.py settings.py; do
  [ -f "$WORK/app/$f" ] || MISS="$MISS $f"
done
[ -n "$MISS" ] && die "缺少模块：$MISS（包不完整）" || ok "12 个模块齐全"

T=$(ls "$WORK/app/templates" 2>/dev/null | tr '\n' ' ')
# 模板缺失是致命问题：装上去必然有页面 500，直接拦住
[ -n "$T" ] || die "这份代码里没有 templates/ 目录，装上去必然有页面打不开，已中止"
ok "模板：$T"

PY=""
for c in python3 python; do command -v "$c" >/dev/null 2>&1 && { PY="$c"; break; }; done
if [ -n "$PY" ]; then
  if "$PY" -m compileall -q "$WORK/app" >/dev/null 2>&1; then
    ok "Python 语法检查通过"
  else
    "$PY" -m compileall -q "$WORK/app" 2>&1 | head -10
    die "有语法错误，已中止（宿主机文件没动）"
  fi
else
  warn "宿主机没有 python，跳过语法检查"
fi

# ---------- 3. 覆盖宿主机 app/ ----------
say "3/5  覆盖宿主机 app/"
mkdir -p app.recover.bak
rm -rf app.recover.bak/*
[ -d app ] && cp -a app/. app.recover.bak/ 2>/dev/null || true
ok "旧 app/ 备份到 app.recover.bak/（确认没问题后可删）"
rm -rf app
cp -a "$WORK/app" app || die "覆盖失败"
find app -name '._*' -delete 2>/dev/null || true
ok "已替换 $(find app -type f | wc -l | tr -d ' ') 个文件"

# ---------- 4. 正常构建 ----------
say "4/5  重建镜像并启动（bash update.sh）"
if [ -f update.sh ]; then
  bash update.sh || die "update.sh 失败，看上面的输出"
else
  docker compose build && docker compose up -d || die "构建/启动失败"
fi

# ---------- 5. 验证 ----------
say "5/5  验证"
PORT=$(grep -E '^WEB_PORT=' .env 2>/dev/null | head -1 | cut -d= -f2- | tr -d '\r')
PORT=${PORT:-8099}
CODE=""
for i in $(seq 1 20); do
  CODE=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/healthz" 2>/dev/null)
  [ "$CODE" = "200" ] && break
  sleep 2
done
if [ "$CODE" = "200" ]; then
  ok "WebUI 就绪 http://<NAS_IP>:$PORT"
  echo "  容器里的模板："
  docker exec portrait-bot ls app/templates 2>/dev/null | sed 's/^/    /' || true
else
  warn "healthz 返回 ${CODE:-无响应}，看下面日志"
  docker logs --tail=30 portrait-bot 2>/dev/null || true
fi

echo
echo "===== 完成 ====="
echo "旧代码备份在 app.recover.bak/，确认正常后可删：rm -rf app.recover.bak"
