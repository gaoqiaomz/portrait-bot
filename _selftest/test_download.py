"""并行下载自测：不连 Telegram，用假客户端验证切片数学 + 参数是否走对路径。

重点断言（对应一次真实踩坑）：
- 不给 iter_download 传 file_size / limit（传了会退化成 _GenericDownloadIter）
- chunk_size == request_size（否则也退化）
- 请求次数正好等于块数（不多请求、不越界）
"""
import asyncio
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import tgdl  # noqa: E402

ROOT = Path(__file__).resolve().parent / "dl"
FAILS = 0


def check(name, cond, extra=""):
    global FAILS
    print(f"  [{'ok ' if cond else 'FAIL'}] {name} {extra}")
    if not cond:
        FAILS += 1


def expected(size):
    return bytes((i % 251) for i in range(size))


class FakeMsg:
    def __init__(self, size):
        class F:
            pass
        self.file = F()
        self.file.size = size


class FakeClient:
    """模拟 Telethon：每次 yield 一块，offset 前进 stride，块大小 = chunk_size。"""

    def __init__(self, size, truncate=False):
        self.size = size
        self.truncate = truncate
        self.calls = []      # 每次 iter_download 的参数
        self.requests = 0    # 实际发出的"块请求"次数
        self.bad = []        # 不合规的调用

    def iter_download(self, msg, *, offset=0, stride=None, limit=None,
                      chunk_size=None, request_size=None, file_size=None):
        self.calls.append({"offset": offset, "stride": stride, "limit": limit,
                           "chunk_size": chunk_size, "request_size": request_size,
                           "file_size": file_size})
        if file_size is not None or limit is not None:
            self.bad.append("传了 file_size/limit，会退化成通用迭代器")
        if chunk_size != request_size:
            self.bad.append("chunk_size != request_size，会退化成通用迭代器")
        if offset % 4096 or (stride or 0) % 4096:
            self.bad.append(f"offset/stride 未 4096 对齐：{offset}/{stride}")

        async def gen():
            pos = offset
            while pos < self.size:
                n = min(chunk_size, self.size - pos)
                data = bytes(((pos + j) % 251) for j in range(n))
                self.requests += 1
                yield data if not self.truncate else data[: len(data) // 2]
                if self.truncate:
                    return
                pos += stride

        return gen()


def run_case(label, size, workers, part_kb=512):
    cfg_workers = workers
    chunk = part_kb * 1024
    client = FakeClient(size)
    msg = FakeMsg(size)
    dest = ROOT / f"{label}.bin"
    # 先按 plan 算实际 worker 数，确保断言用同一套数字
    chunks, real_workers, stride = tgdl.plan(size, cfg_workers, chunk)
    asyncio.run(tgdl.download(client, msg, dest, size, workers=cfg_workers, chunk=chunk))
    got = dest.read_bytes()
    ok_fill = got == expected(size)
    ok_calls = len(client.calls) == real_workers
    ok_req = client.requests == chunks
    ok_bad = not client.bad
    check(f"{label}: {size}B / {real_workers}线 / {part_kb}KB",
          ok_fill and ok_calls and ok_req and ok_bad,
          f"落盘={len(got)}B 调用={len(client.calls)}(应{real_workers}) "
          f"请求={client.requests}(应{chunks}) {client.bad[:1]}")
    return ok_fill and ok_calls and ok_req and ok_bad


def main() -> int:
    shutil.rmtree(ROOT, ignore_errors=True)
    ROOT.mkdir(parents=True, exist_ok=True)

    print("== 1. 切片数学 ==")
    run_case("整除", 32 * 1024 * 4 * 3, workers=4, part_kb=32)
    run_case("不整除", 32 * 1024 * 4 * 3 + 1234, workers=4, part_kb=32)
    run_case("单线程", 32 * 1024 * 3 + 7, workers=1, part_kb=32)
    run_case("块比文件大", 500, workers=4, part_kb=32)
    run_case("小文件", 10, workers=4, part_kb=32)
    run_case("worker数超过块数", 32 * 1024 * 2, workers=9, part_kb=32)

    print("== 2. 参数走对路径（这次踩的坑）==")
    client = FakeClient(4 * 1024 * 1024)
    asyncio.run(tgdl.download(client, FakeMsg(4 * 1024 * 1024),
                              ROOT / "args.bin", 4 * 1024 * 1024,
                              workers=4, chunk=512 * 1024))
    c0 = client.calls[0]
    check("没传 file_size", c0["file_size"] is None, str(c0["file_size"]))
    check("没传 limit", c0["limit"] is None, str(c0["limit"]))
    check("chunk_size == request_size == 512KB",
          c0["chunk_size"] == c0["request_size"] == 512 * 1024,
          f"{c0['chunk_size']}/{c0['request_size']}")
    check("4 个 worker 的 offset 是 0/512K/1M/1.5M",
          [c["offset"] for c in client.calls] == [i * 512 * 1024 for i in range(4)],
          str([c["offset"] for c in client.calls]))
    check("stride = 块 × worker 数", c0["stride"] == 512 * 1024 * 4, str(c0["stride"]))
    check("没有不合规调用", not client.bad, str(client.bad[:2]))

    print("== 3. 完整性 ==")
    client = FakeClient(256 * 1024, truncate=True)
    try:
        asyncio.run(tgdl.download(client, FakeMsg(256 * 1024), ROOT / "trunc.bin",
                                 256 * 1024, workers=2, chunk=32 * 1024))
        check("缺数据时应当报错", False, "没有抛异常")
    except IOError as e:
        check("缺数据时报错", True, str(e)[:60])

    print("== 4. 未知大小 / 非法调用 ==")
    try:
        asyncio.run(tgdl.download(FakeClient(0), FakeMsg(0), ROOT / "z.bin", 0))
        check("total=0 应当报错", False)
    except ValueError as e:
        check("total=0 报错", True, str(e)[:40])

    chunks, w, stride = tgdl.plan(10 * 1024 * 1024, 4, 512 * 1024)
    check("plan: 10MB/4线程", (chunks, w, stride) == (20, 4, 2 * 1024 * 1024),
          f"{chunks}/{w}/{stride}")
    chunks, w, _ = tgdl.plan(3 * 1024 * 1024, 8, 512 * 1024)
    check("plan: worker 数不超过块数", w == 6, f"{chunks}/{w}")

    print(f"\n结论：{'全部通过' if FAILS == 0 else f'{FAILS} 项失败'}")
    return 0 if FAILS == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
