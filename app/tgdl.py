"""Telegram 文件下载：多 worker 分块并行。

关键细节（踩过坑，别改回去）：

1. **不要给 iter_download 传 file_size**。
   传了 file_size，Telethon 会算出 `limit`，然后因为
   `offset % limit == 0` 不成立而退化到 `_GenericDownloadIter`——
   那个迭代器每取一块都要先按 request 大小对齐、再裁掉多余字节，
   相当于多请求、多拷贝。实测里这是「并行没效果」的主要原因。
   现在不传 file_size、也不传 limit，offset/stride/chunk_size 全是 4096 的倍数，
   Telethon 会走 `_DirectDownloadIter`（每块一次请求，零裁剪）。

2. **每个 worker 自己数块**，取够就 break。
   这样永远不会请求超出文件末尾的偏移，不依赖"返回短块"来判断 EOF。

3. **chunk_size 必须等于 request_size**，否则 Telethon 也会走通用路径。
   Telegram 单次 upload.getFile 上限就是 512KB（MAX_CHUNK_SIZE）。
"""
from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Callable

# Telegram 单次 getFile 请求上限；也是 Telethon 的 MAX_CHUNK_SIZE
CHUNK = 512 * 1024
MIN_CHUNK = 32 * 1024


def plan(total: int, workers: int, chunk: int = CHUNK) -> tuple[int, int, int]:
    """(总块数, 实际 worker 数, stride)。按 4096 对齐，避免退化。"""
    chunk = max(MIN_CHUNK, min(int(chunk), CHUNK))
    chunk -= chunk % 4096
    chunks = (total + chunk - 1) // chunk
    workers = max(1, min(int(workers), max(1, chunks)))
    return chunks, workers, chunk * workers


async def download(client, msg, dest: Path, total: int, *,
                   workers: int = 4, chunk: int = CHUNK,
                   on_progress: Callable[[int, int, int], None] | None = None) -> int:
    """把 msg 对应的文件下载到 dest（并行）。返回写入字节数，不完整会抛 IOError。"""
    if total <= 0:
        raise ValueError("文件大小未知，无法并行下载")

    chunks, workers, stride = plan(total, workers, chunk)
    chunk = stride // workers
    done = 0
    errs: list[BaseException] = []
    started = time.time()
    last = [started]
    lock = asyncio.Lock()

    dest.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(dest), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.ftruncate(fd, total)

        async def worker(i: int) -> None:
            nonlocal done
            need = (chunks - i + workers - 1) // workers  # 这个 worker 该拿几块
            idx = 0
            try:
                async for piece in client.iter_download(
                        msg, offset=i * chunk, stride=stride,
                        chunk_size=chunk, request_size=chunk):
                    off = i * chunk + idx * stride
                    if off < total:
                        data = piece[: total - off]
                        if data:
                            os.pwrite(fd, data, off)
                            async with lock:
                                done += len(data)
                                now = time.time()
                                if on_progress and now - last[0] >= 1.0:
                                    last[0] = now
                                    on_progress(done, total, workers)
                    idx += 1
                    if idx >= need:
                        break
            except BaseException as e:  # noqa: BLE001
                errs.append(e)

        await asyncio.gather(*[worker(i) for i in range(workers)])
    finally:
        os.close(fd)

    if errs:
        raise errs[0]
    if done != total:
        raise IOError(f"下载不完整：{done}/{total} 字节（{workers} 线程）")
    if on_progress:
        on_progress(done, total, workers)
    return done


async def download_single(client, msg, dest: Path, *,
                          on_progress: Callable[[int, int], None] | None = None) -> int:
    """单连接兜底：Telethon 原生 download_media。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    await client.download_media(msg, file=str(dest), progress_callback=on_progress)
    return dest.stat().st_size if dest.exists() else 0
