"""入口：WebUI 与 Telegram 客户端同进程运行。"""
from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path

import uvicorn

from .config import load_config
from .db import DB
from . import organize
from .tg import TG
from .volumes import VolumeManager
from .web import create_app
from .worker import Pipeline


def start_web(app, host: str, port: int) -> uvicorn.Server:
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port,
                                           log_level="info", access_log=False))
    threading.Thread(target=server.run, daemon=True, name="web").start()
    return server


async def maintenance(vm: VolumeManager, tg: TG) -> None:
    """每 10 秒巡检一次分卷组：齐了就丢进队列。"""
    interval = 10
    while True:
        await asyncio.sleep(interval)
        try:
            ready = await asyncio.to_thread(vm.tick)
            for tid in ready:
                print(f"[vol] 分卷已齐，入队 #{tid}", flush=True)
                await tg.queue.put(tid)
        except Exception as e:  # noqa: BLE001
            print(f"[vol] 巡检异常：{e}", flush=True)


async def recover_pending(db, put) -> list[int]:
    """重启/更新后，把中断的任务重新排队。

    没有这一步的话，容器重启时正在排队或下载的任务会永远停在「排队」——
    WebUI 上看着正常，日志一片空白，只有点进去才发现不动了。
    """
    rows = db.query(
        "SELECT id, status, file_name FROM tasks "
        "WHERE status IN ('queued','downloading','extracting','organizing') ORDER BY id")
    ids: list[int] = []
    for r in rows:
        tid = int(r["id"])
        db.log(tid, f"重启恢复：上次停在「{r['status']}」，重新排队")
        db.update_task(tid, status="queued", stage="重启后重新排队",
                       progress=0, error=None)
        ids.append(tid)
    for tid in ids:
        await put(tid)
    return ids


async def amain() -> None:
    cfg = load_config()
    cfg.ensure_dirs()

    db = DB(Path(cfg.get("paths.db_path", "/data/tasks.db")))
    pipeline = Pipeline(db, cfg)
    vm = VolumeManager(db, cfg)
    pipeline.vol = vm
    tg = TG(cfg, db, pipeline, vm)
    pipeline.notify = tg.notify

    app = create_app(db, cfg, pipeline, tg)
    start_web(app, cfg.get("web.host", "0.0.0.0"), int(cfg.get("web.port", 8080)))
    print(f"[web] http://0.0.0.0:{cfg.get('web.port', 8080)}", flush=True)

    # 启动就体检一次图库：权限不对的任务最后都会卡在归档，早说比晚说好
    try:
        rep = organize.library_report(cfg)
        print(f"[env] 图库 {rep['host']}（容器内 {rep['root']}）"
              f" 属主 {rep['owner'] or '?'} / 进程 uid={rep['uid']} gid={rep['gid']}"
              f" / dev={rep['dev']} inode={rep['inode']} / 挂载点={rep['mounted']}"
              f" / 可建目录={rep['mkdir_ok']}", flush=True)
        if not rep["mkdir_ok"]:
            print(f"[env] ⚠️ 图库不可写：{rep['detail']}\n"
                  f"[env]    在 NAS 上：chown {rep['uid']}:{rep['gid']} '{rep['host']}'"
                  f" 或 setfacl -m u:{rep['uid']}:rwx '{rep['host']}'", flush=True)
        elif not rep["mounted"]:
            print(f"[env] ⚠️ {rep['detail']}\n"
                  f"[env]    对照：stat -c '%d:%i %n' '{rep['host']}'", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[env] 图库体检失败：{e}", flush=True)

    # 链接抓取是否开着，启动时说明一句，省得发链接没反应还要翻配置
    try:
        if cfg.get("linkgrab.enabled", True):
            px = (str(cfg.get("linkgrab.proxy", "") or "").strip()
                  or str(cfg.get("tg.proxy", "") or "").strip())
            if px.lower() in ("direct", "none", "off", "-"):
                px = "直连"
            print(f"[linkgrab] 已启用：最多 {cfg.get('linkgrab.max_images', 80)} 张 / 单张 "
                  f"{cfg.get('linkgrab.max_image_mb', 30)}MB，出口 {px or '直连'}", flush=True)
        else:
            print("[linkgrab] 未启用（linkgrab.enabled=false）", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[linkgrab] 配置读不出来：{e}", flush=True)

    # 先把中断的任务重新排队：即使 Telegram 连不上（只跑 WebUI），
    # 这些任务也要回到「排队」状态，而不是永远停在原地
    try:
        recovered = await recover_pending(db, tg.queue.put)
        if recovered:
            print(f"[recover] 重新排队 {len(recovered)} 个中断的任务：{recovered}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[recover] 恢复中断任务失败：{e}", flush=True)

    # 暂存目录里没人管的分卷组（重启 / 失败 / 老版本遗留）重新挂上任务
    try:
        adopted = await asyncio.to_thread(vm.adopt_orphans)
        if adopted:
            print(f"[vol] 收编遗留分卷组 {len(adopted)} 个：{adopted}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[vol] 收编遗留分卷组失败：{e}", flush=True)

    try:
        await tg.start()
    except (SystemExit, Exception) as e:  # noqa: BLE001
        print(f"[tg] 启动失败，仅运行 WebUI：{e}", flush=True)
        print("[tg] 常见原因：.env 里 TG_BOT_TOKEN/TG_API_ID/TG_API_HASH 未填，或代理不通", flush=True)
        while True:
            await asyncio.sleep(3600)

    asyncio.create_task(tg.watch_incoming(), name="watch-incoming")
    asyncio.create_task(maintenance(vm, tg), name="volume-maintenance")
    await tg.run_forever()


def main() -> None:
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        print("bye", flush=True)
        sys.exit(0)


if __name__ == "__main__":
    main()
