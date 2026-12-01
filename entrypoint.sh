#!/bin/sh
set -e

PUID="${PUID:-0}"
PGID="${PGID:-0}"

mkdir -p /data/work /data/incoming /data/session /data/logs /config

# 说明：2026-11 起不再做「叠加式热更新」。
# 之前的做法是启动时把 /data/updates/applied/app 盖到 /app/app 上，
# 但一旦更新包和镜像版本不同步，就会出现「有的文件新、有的旧」，
# 表现为整站 500，且很难查。现在代码只来自镜像，更新一律：
#     cd /volume1/docker/portrait-bot && bash update.sh
# 数据盘里历史遗留的 /data/updates 不再读取，可以删掉。

if [ "$PUID" != "0" ]; then
  # 容器自有的可写目录：每次都校正（NAS 一侧改过属主时靠这一步自愈）
  chown -R "$PUID:$PGID" /data /config 2>/dev/null || true

  # 图库顶层：属主不是 PUID 的目录改回来。用 NAS 管理端（uid 1000）或 root
  # 手动建过作者目录时会出现，容器写不进去 → 归档直接失败。
  # 只看顶层、只处理属主不对的：#recycle 之类的系统目录跳过，正常情况下零开销。
  if [ -d /library ]; then
    find /library -mindepth 1 -maxdepth 1 -type d ! -user "$PUID" ! -name '#*' \
      -exec chown -R "$PUID:$PGID" {} + -print 2>/dev/null \
      | sed 's/^/[entrypoint] 修正图库目录属主：/'
  fi

  exec gosu "$PUID:$PGID" python -m app.main
else
  exec python -m app.main
fi
