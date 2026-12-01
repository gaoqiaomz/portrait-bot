"""链接抓取自测：本地起一个假站点，验证标题/图片/边界。

运行：python3 _selftest/test_linkgrab.py
"""
import shutil
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import linkgrab, organize  # noqa: E402
from app.config import Config  # noqa: E402
from app.db import DB  # noqa: E402
from app.worker import Pipeline  # noqa: E402

FAILS = 0
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 4000
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 4000
WEBP = b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 4000
TINY = b"\xff\xd8\xff\xe0" + b"\x00" * 50


def check(name, cond, extra=""):
    global FAILS
    print(f"  [{'ok ' if cond else 'FAIL'}] {name} {extra}")
    if not cond:
        FAILS += 1


PAGE = """<!doctype html><html><head>
<meta property="og:title" content="测试作者 - NO.001 示例图包 | 某站">
<meta property="og:image" content="/img/cover.jpg">
</head><body>
<h1>忽略这个 h1</h1>
<img src="/img/avatar.jpg">
<img src="/img/a.jpg">
<img src="/img/a.jpg">
<img data-src="/img/b.png">
<img src="/img/x.jpg">
<img src="/img/x.jpg?v=2">
<img src="/img/missing.jpg">
<img src="/img/tiny.gif">
<img src="pic/c.webp">
<img src="/img/vector.svg">
</body></html>"""

NOIMG = "<html><head><title>只有文字</title></head><body><p>hi</p></body></html>"
NOTITLE = "<html><head></head><body><img src='/img/a.jpg'></body></html>"
PLAIN = "just text"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):  # 静音
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/post":
            body, ctype = PAGE, "text/html; charset=utf-8"
        elif path == "/empty":
            body, ctype = NOIMG, "text/html; charset=utf-8"
        elif path == "/notitle/abc-def.html":
            body, ctype = NOTITLE, "text/html; charset=utf-8"
        elif path == "/plain":
            body, ctype = PLAIN, "text/plain; charset=utf-8"
        elif path in ("/img/a.jpg", "/img/cover.jpg", "/img/x.jpg", "/img/avatar.jpg",
                      "/img/b.png", "/img/missing.jpg"):
            if path == "/img/missing.jpg":
                self.send_response(404)
                self.end_headers()
                return
            body = JPEG if path.endswith(".jpg") else PNG
            ctype = "image/jpeg" if path.endswith(".jpg") else "image/png"
        elif path == "/img/tiny.gif":
            body, ctype = TINY, "image/gif"
        elif path == "/pic/c.webp":
            body, ctype = WEBP, "image/webp"
        else:
            self.send_response(404)
            self.end_headers()
            return
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def cfg_for(root: Path) -> Config:
    return Config({
        "paths": {"library_root": str(root / "lib"), "work_dir": str(root / "work"),
                  "db_path": str(root / "t.db"), "archive_dir": ""},
        "linkgrab": {"enabled": True, "min_image_bytes": 2048},
        "organize": {"author_patterns": [
            {"name": "作者 - 标题", "regex": r"^(?P<author>[^\[\]【】（）()\-–—_]{2,40}?)\s*[-–—]\s+\S"},
        ], "author_strip_suffix": [], "unknown_author": "未识别作者",
            "flatten_single_root": True, "on_conflict": "merge"},
    })


def test_extract_url():
    print("== 1. 消息里认链接 ==")
    check("只有链接", linkgrab.extract_url("https://a.com/p/1") == "https://a.com/p/1")
    check("链接带标点", linkgrab.extract_url("看这个 https://a.com/p/1 。") == "https://a.com/p/1")
    check("链接+一大段话 不抓", linkgrab.extract_url(
        "https://a.com/p/1 这个作者最近更新挺勤快的，你看看要不要也存一份到图库里") is None)
    check("两个链接 不抓", linkgrab.extract_url("https://a.com/1 https://b.com/2") is None)
    check("没链接", linkgrab.extract_url("今天天气不错") is None)


def test_grab(tmp: Path, base: str):
    print("== 2. 抓取：标题 / 图片 / 过滤 / 去重 ==")
    cfg = cfg_for(tmp)
    res = linkgrab.grab(f"{base}/post", tmp / "out", cfg)
    names = sorted(p.name for p in res.saved)
    check("抓取成功", res.ok, res.note)
    check("标题取了 og:title 并去掉站点尾巴", res.title == "测试作者 - NO.001 示例图包", res.title)
    check("文件夹名就是标题", res.folder == "测试作者 - NO.001 示例图包", res.folder)
    check("封面被收进来", "cover.jpg" in names, str(names))
    check("原文件名保留", {"a.jpg", "b.png", "c.webp"} <= set(names), str(names))
    check("同名不同图 -> __2", "x__2.jpg" in names, str(names))
    check("404 的跳过", "missing.jpg" not in names)
    check("太小的占位图跳过", "tiny.gif" not in names)
    check("头像过滤掉", "avatar.jpg" not in names)
    check("svg 过滤掉", not any(n.endswith(".svg") for n in names))
    check("同一 URL 只下一次", len([n for n in names if n.startswith("a")]) == 1, str(names))
    check("跳过/失败计数", res.skipped == 1 and res.failed == 1,
          f"skipped={res.skipped} failed={res.failed}")

    print("== 3. 边界：没有图片 / 没有标题 / 不是网页 ==")
    bad = linkgrab.grab(f"{base}/empty", tmp / "out", cfg)
    check("没图片 -> 失败并说明原因", (not bad.ok) and "没找到图片" in bad.note, bad.note)

    nt = linkgrab.grab(f"{base}/notitle/abc-def.html", tmp / "out", cfg)
    check("没标题 -> 用 URL 末段兜底", nt.ok and nt.folder == "abc-def", f"{nt.folder} {nt.note}")

    pl = linkgrab.grab(f"{base}/plain", tmp / "out", cfg)
    check("不是网页 -> 明确报错", (not pl.ok) and "不是网页" in pl.note, pl.note)

    print("== 4. 落盘：同名文件夹合并、同名图片不覆盖 ==")
    lib = tmp / "lib"
    lib.mkdir(parents=True, exist_ok=True)
    author = lib / "测试作者"
    author.mkdir()
    pack = author / "测试作者 - NO.001 示例图包"
    pack.mkdir()
    (pack / "a.jpg").write_bytes(b"OLD")          # 库里已有同名图片

    cfg2 = cfg_for(tmp)
    db = DB(tmp / "t.db")
    p = Pipeline(db, cfg2)
    tid = db.create_task(source="link", file_name=f"{base}/post", url=f"{base}/post",
                         status="queued", chat_id=1)
    p.run_link(tid, res.dir, "测试作者 - NO.001 示例图包")   # 和 tg._process_link 一致：传图片目录本身

    t = db.get_task(tid)
    check("任务完成", t["status"] == "done", f"{t['status']} {t.get('error') or ''}")
    check("作者识别正确", t["author"] == "测试作者", t["author"])
    check("已有同名图片没被覆盖", (pack / "a.jpg").read_bytes() == b"OLD")
    check("冲突图片另存 __1", (pack / "a__1.jpg").exists(),
          str(sorted(p.name for p in pack.iterdir())))
    check("新图片进来了", (pack / "b.png").exists() and (pack / "cover.jpg").exists())


def main() -> int:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tmp = Path(tempfile.mkdtemp())
    try:
        test_extract_url()
        test_grab(tmp, base)
    finally:
        srv.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n结论：{'全部通过' if FAILS == 0 else f'{FAILS} 项失败'}")
    return 0 if FAILS == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
