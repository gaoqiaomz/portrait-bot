"""下载测速：对同一条 Telegram 消息，分别用 1/4/8 个连接各下一段，比较速度。

在容器里跑（用的是机器人自己的消息，不需要新凭据）：

    docker exec -it portrait-bot python -m app.speedtest 5
    docker exec -it portrait-bot python -m app.speedtest 5 80          # 只测前 80MB
    docker exec -it portrait-bot python -m app.speedtest 5 80 1,2,4,8  # 指定连接数

它用**独立的 session 文件**（xxx.speedtest），不会和正在运行的机器人抢锁；
测完就删临时文件，不动 /data/incoming 里的任何东西。
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

from telethon import TelegramClient

from . import tgdl
from .config import load_config, parse_proxy
from .db import DB


def _mb(n: int) -> str:
    return f"{n / 1024 / 1024:.2f} MB"


async def _run(tid: int, limit_mb: int, worker_list: list[int]) -> int:
    cfg = load_config()
    db = DB(Path(cfg.get("paths.db_path", "/data/tasks.db")))
    task = db.get_task(tid)
    if not task:
        print(f"任务 #{tid} 不存在")
        return 2
    chat_id, msg_id = task.get("chat_id"), task.get("message_id")
    if not chat_id or not msg_id:
        print(f"任务 #{tid} 没有记录原始消息（chat_id={chat_id}, message_id={msg_id}）")
        print("只有通过 Telegram 发送、且数据库里存了消息号的任务才能测。")
        return 2

    token = cfg.get("tg.bot_token", "")
    api_id = int(cfg.get("tg.api_id", 0) or 0)
    api_hash = cfg.get("tg.api_hash", "")
    proxy = parse_proxy(cfg.get("tg.proxy", ""))
    if not token or not api_id or not api_hash:
        print("缺少 TG_BOT_TOKEN / TG_API_ID / TG_API_HASH")
        return 2

    sess = str(cfg.get("tg.session_path", "/data/session/portrait-bot")) + ".speedtest"
    Path(sess).parent.mkdir(parents=True, exist_ok=True)

    client = TelegramClient(sess, api_id, api_hash, proxy=proxy)
    await client.start(bot_token=token)
    try:
        msg = await client.get_messages(chat_id, ids=msg_id)
        if msg is None or not getattr(msg, "file", None):
            print("拿不到这条消息里的文件（消息可能已删除）")
            return 2

        real = int(msg.file.size or 0)
        want = min(real, limit_mb * 1024 * 1024)
        print(f"\n任务 #{tid}  {task.get('file_name')}")
        print(f"文件总大小 {_mb(real)}，本次每种方式各下载前 {_mb(want)}")
        print(f"代理 {cfg.get('tg.proxy') or '无'}\n")

        tmp = Path("/tmp") / f"speedtest_{os.getpid()}.bin"
        results: list[tuple[int, float, float]] = []
        for w in worker_list:
            if w > 1 and want < w * tgdl.CHUNK:
                print(f"  {w} 连接：文件段太小，跳过")
                continue
            t0 = time.time()
            try:
                got = await tgdl.download(client, msg, tmp, want, workers=w)
            except Exception as e:  # noqa: BLE001
                print(f"  {w} 连接：失败 {type(e).__name__}: {e}")
                continue
            dt = max(0.001, time.time() - t0)
            speed = got / dt / 1024 / 1024
            results.append((w, speed, dt))
            print(f"  {w} 连接：{speed:6.2f} MB/s   用时 {dt:6.1f}s   {_mb(got)}")

        if results:
            best = max(results, key=lambda x: x[1])
            base = next((s for w, s, _ in results if w == 1), None)
            print()
            if base and best[0] != 1:
                print(f"结论：最快是 {best[0]} 连接（{best[1]:.2f} MB/s），"
                      f"约为单连接的 {best[1] / base:.2f} 倍")
            else:
                print(f"结论：最快是 {best[0]} 连接（{best[1]:.2f} MB/s）")
            if base and best[1] / base < 1.3:
                print("     多连接没有明显收益 —— 瓶颈大概率在代理/线路本身，")
                print("     或者是 Telegram 对机器人账号的整体限速。")
        tmp.unlink(missing_ok=True)
        return 0
    finally:
        await client.disconnect()
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(sess + suffix).unlink(missing_ok=True)


def main() -> int:
    args = [a for a in sys.argv[1:]]
    if not args:
        print(__doc__)
        return 2
    try:
        tid = int(args[0])
    except ValueError:
        print("第一个参数是任务号，例如：python -m app.speedtest 5")
        return 2
    limit_mb = int(args[1]) if len(args) > 1 else 60
    workers = [int(x) for x in args[2].split(",")] if len(args) > 2 else [1, 4, 8]
    return asyncio.run(_run(tid, limit_mb, workers))


if __name__ == "__main__":
    sys.exit(main())
