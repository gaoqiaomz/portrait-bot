"""链接抓取：把「标题 + 图片」的网页变成一个图包目录。

用途：TG 里发来一个贴子链接（标题 + 一堆图），机器人取标题当文件夹名，
把页面里的图片按**原文件名**存进该目录，再走正常的作者识别/归档流程。

只用标准库（urllib + html.parser），不额外加依赖。
"""
from __future__ import annotations

import hashlib
import html as htmllib
import os
import re
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urljoin, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from . import organize

URL_RE = re.compile(r"https?://[^\s<>\"'）)】\]]+", re.I)
IMG_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".avif", ".heic"}
# 页面里这些后缀的地址基本不是正文图，直接跳过
SKIP_EXT = {".svg", ".ico", ".css", ".js", ".mp4", ".webm", ".m3u8"}
SKIP_HINT = ("avatar", "logo", "icon", "emoji", "smiley", "spinner", "loading",
             "blank.gif", "pixel.gif", "qrcode", "qr_code")

DEFAULT_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0 Safari/537.36")


# ---------------------------------------------------------------- 消息判断
def extract_url(text: str) -> str | None:
    """消息里「只有一个链接」时返回它。

    带一堆别的话（比如「你看这个 http://... 咋样」）不算，避免把聊天误当抓取任务。
    """
    raw = (text or "").strip()
    if not raw:
        return None
    urls = URL_RE.findall(raw)
    if not urls:
        return None
    if len(urls) > 1:
        return None
    rest = re.sub(r"[\s，,。.、~·\-—_!！?？:：;；()（）\[\]【】]+", "",
                  URL_RE.sub("", raw))
    if len(rest) > 12:          # 除了链接还夹着正经一句话 -> 当聊天，不抓
        return None
    return urls[0].rstrip(".,;")


# ---------------------------------------------------------------- 解析
class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.h1 = ""
        self.meta: dict[str, str] = {}
        self.raw_imgs: list[str] = []
        self._cap: str | None = None
        self._h1_done = False

    def handle_starttag(self, tag: str, attrs) -> None:
        a = {str(k).lower(): (v or "") for k, v in attrs}
        if tag == "title":
            self._cap = "title"
        elif tag == "h1" and not self._h1_done:
            self._cap = "h1"
        elif tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key and a.get("content"):
                self.meta.setdefault(key, a["content"].strip())
        elif tag in ("img", "source"):
            for k in ("src", "data-src", "data-original", "data-lazy-src", "data-actualsrc", "file"):
                if a.get(k):
                    self.raw_imgs.append(a[k].strip())
                    break
            srcset = a.get("srcset") or a.get("data-srcset") or ""
            if srcset:
                # "a.jpg 1x, b.jpg 2x" -> 取最后一个（通常分辨率最高）
                first = srcset.split(",")[-1].strip().split(" ")[0]
                if first:
                    self.raw_imgs.append(first)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._cap = None
        elif tag == "h1" and self._cap == "h1":
            self._cap = None
            self._h1_done = True

    def handle_data(self, data: str) -> None:
        if self._cap == "title":
            self.title += data
        elif self._cap == "h1":
            self.h1 += data


def _clean_text(s: str) -> str:
    s = htmllib.unescape(s or "")
    s = re.sub(r"[\r\n\t]+", " ", s)
    return re.sub(r"\s{2,}", " ", s).strip()


def _strip_site_suffix(title: str) -> str:
    """去掉 "标题 | 站点名" / "标题 - xxx.com" 这种尾巴。"""
    for sep in (" | ", "｜", " - ", " – ", " — "):
        if sep not in title:
            continue
        head, _, tail = title.rpartition(sep)
        tail_s = tail.strip()
        if not head.strip() or not tail_s or len(tail_s) > 16:
            continue
        if sep.strip() == "|":
            title = head.strip()                     # 「标题 | 站点名」最常见
            continue
        has_cjk = re.search(r"[\u4e00-\u9fff]", tail_s)
        if not has_cjk and ("." in tail_s or tail_s.lower() in {"home", "index"}):
            title = head.strip()                     # 「标题 - example.com」
    return title


def pick_title(page: _PageParser, url: str) -> tuple[str, str]:
    """标题优先级：og:title > twitter:title > <title> > <h1> > URL 末段 > 域名+时间。"""
    for key in ("og:title", "twitter:title", "title"):
        v = _clean_text(page.meta.get(key, ""))
        if v:
            return _strip_site_suffix(v), f"meta {key}"
    v = _clean_text(page.title)
    if v:
        return _strip_site_suffix(v), "<title>"
    v = _clean_text(page.h1)
    if v:
        return v, "<h1>"
    path = unquote(urlsplit(url).path).rstrip("/").split("/")[-1]
    path = re.sub(r"\.(s?html?|php|aspx?)$", "", path, flags=re.I)
    v = organize.clean_author(path)
    if v and re.search(r"[^\W\d_]", v):
        return v, "URL 末段"
    host = urlsplit(url).netloc.replace(":", "_")
    return f"{host}_{time.strftime('%Y%m%d_%H%M%S')}", "域名+时间（页面没有标题）"


def collect_images(page: _PageParser, base_url: str) -> list[str]:
    """按页面顺序收集图片地址：og:image 先，正文 <img> 后；同 URL 只留一次。"""
    cands: list[str] = []
    for key in ("og:image", "og:image:secure_url", "twitter:image", "twitter:image:src"):
        v = page.meta.get(key, "")
        if v:
            cands.append(v)
    cands.extend(page.raw_imgs)

    out: list[str] = []
    seen: set[str] = set()
    for raw in cands:
        u = _clean_text(raw)
        if not u or u.startswith("data:"):
            continue
        full = urljoin(base_url, u)
        low = full.lower().split("?")[0]
        ext = os.path.splitext(low)[1]
        if ext in SKIP_EXT:
            continue
        if any(h in low for h in SKIP_HINT):
            continue
        if full in seen:
            continue
        seen.add(full)
        out.append(full)
    return out


# ---------------------------------------------------------------- 网络
def _opener(cfg):
    proxy = str(cfg.get("linkgrab.proxy", "") or "").strip() or str(cfg.get("tg.proxy", "") or "").strip()
    # 国内站点走代理可能更慢甚至被拦，想直连就在配置里写 direct
    if not proxy or proxy.lower() in ("direct", "none", "off", "-"):
        return build_opener()
    if "://" not in proxy:
        proxy = "http://" + proxy
    return build_opener(ProxyHandler({"http": proxy, "https": proxy}))


def _headers(cfg, referer: str | None = None) -> dict:
    h = {
        "User-Agent": str(cfg.get("linkgrab.user_agent", "") or DEFAULT_UA),
        "Accept": "text/html,application/xhtml+xml,image/*;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept-Encoding": "identity",
    }
    if referer:
        h["Referer"] = referer
    return h


def fetch_page(url: str, cfg, log=None) -> str:
    say = log or (lambda _m: None)
    timeout = float(cfg.get("linkgrab.timeout", 20) or 20)
    limit = int(float(cfg.get("linkgrab.max_page_mb", 5) or 5) * 1024 * 1024)
    op = _opener(cfg)
    req = Request(url, headers=_headers(cfg), method="GET")
    with op.open(req, timeout=timeout) as resp:
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if ctype and "html" not in ctype and "xml" not in ctype:
            raise ValueError(f"这个链接不是网页（Content-Type={ctype}），只支持标题+图片的页面")
        buf = resp.read(limit + 1)
    if len(buf) > limit:
        buf = buf[:limit]
        say(f"页面超过 {limit // 1024 // 1024}MB，只解析前 {limit // 1024 // 1024}MB")
    for enc in ("utf-8", "gb18030", "big5"):
        try:
            return buf.decode(enc)
        except UnicodeDecodeError:
            continue
    return buf.decode("utf-8", errors="replace")


@dataclass
class GrabResult:
    ok: bool
    url: str = ""
    title: str = ""
    folder: str = ""
    dir: Path | None = None
    saved: list[Path] = field(default_factory=list)
    failed: int = 0
    skipped: int = 0
    note: str = ""


def _file_name_from_url(url: str) -> str:
    path = unquote(urlsplit(url).path)
    name = os.path.basename(path)
    return organize.safe_name(name) if name else ""


def _unique_path(dest_dir: Path, name: str) -> Path:
    """同名不覆盖：a.jpg 已存在 -> a__2.jpg、a__3.jpg。"""
    stem, ext = os.path.splitext(name)
    cand = dest_dir / name
    i = 2
    while cand.exists():
        cand = dest_dir / f"{stem}__{i}{ext}"
        i += 1
    return cand


def download_one(url: str, dest_dir: Path, cfg, referer: str) -> Path | None:
    timeout = float(cfg.get("linkgrab.timeout", 20) or 20)
    max_bytes = int(float(cfg.get("linkgrab.max_image_mb", 30) or 30) * 1024 * 1024)
    min_bytes = int(cfg.get("linkgrab.min_image_bytes", 2048) or 0)
    op = _opener(cfg)
    req = Request(url, headers=_headers(cfg, referer), method="GET")
    with op.open(req, timeout=timeout) as resp:
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if ctype and not ctype.startswith("image/"):
            return None
        data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        return None
    if len(data) < min_bytes:
        return None

    name = _file_name_from_url(url)
    if not name or os.path.splitext(name)[1].lower() not in IMG_EXT:
        ext = {
            "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
            "image/webp": ".webp", "image/avif": ".avif", "image/bmp": ".bmp",
        }.get(ctype.split(";")[0].strip(), "")
        if not ext:
            # 实在判断不出来就看文件头
            if data[:3] == b"\xff\xd8\xff":
                ext = ".jpg"
            elif data[:8] == b"\x89PNG\r\n\x1a\n":
                ext = ".png"
            elif data[:6] in (b"GIF87a", b"GIF89a"):
                ext = ".gif"
            elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
                ext = ".webp"
        if not ext:
            return None
        base = os.path.splitext(name)[0] if name else ""
        name = organize.safe_name((base or "image") + ext)

    dest = _unique_path(dest_dir, name)
    tmp = dest.with_name(dest.name + ".part")
    tmp.write_bytes(data)
    os.replace(tmp, dest)
    return dest


def grab(url: str, dest_root: Path, cfg, log=None) -> GrabResult:
    """抓一个链接：返回标题、目录、保存的文件列表。"""
    say = log or (lambda _m: None)
    try:
        html_text = fetch_page(url, cfg, say)
    except (HTTPError, URLError, TimeoutError, ValueError, OSError) as e:
        return GrabResult(False, url=url, note=f"打不开这个链接：{type(e).__name__}: {e}")

    page = _PageParser()
    try:
        page.feed(html_text)
        page.close()
    except Exception as e:  # noqa: BLE001  解析器很宽容，真炸了也别整任务失败
        say(f"页面解析有异常（继续）：{e}")

    title, how = pick_title(page, url)
    folder = organize.safe_name(title) or f"link_{int(time.time())}"
    say(f"标题：{title}（来自 {how}）")
    say(f"文件夹名：{folder}")

    urls = collect_images(page, url)
    say(f"页面里找到 {len(urls)} 个图片候选")
    if not urls:
        return GrabResult(False, url=url, title=title, folder=folder,
                          note="这个链接里没找到图片（只有文字，或图片是脚本动态加载的）")

    limit = int(cfg.get("linkgrab.max_images", 80) or 80)
    if len(urls) > limit:
        say(f"超过上限 {limit} 张，只下前 {limit} 张")
        urls = urls[:limit]

    dest_dir = dest_root / folder
    dest_dir.mkdir(parents=True, exist_ok=True)

    saved: list[Path] = []
    failed = 0
    skipped = 0
    for i, u in enumerate(urls, 1):
        try:
            p = download_one(u, dest_dir, cfg, referer=url)
        except (HTTPError, URLError, TimeoutError, OSError) as e:
            failed += 1
            say(f"[{i}/{len(urls)}] 失败：{type(e).__name__} {os.path.basename(urlsplit(u).path)[:40]}")
            continue
        except ValueError:
            skipped += 1
            continue
        if p is None:
            skipped += 1
            say(f"[{i}/{len(urls)}] 跳过（不是图片/太小/太大）：{os.path.basename(urlsplit(u).path)[:50]}")
            continue
        saved.append(p)
        say(f"[{i}/{len(urls)}] 保存 {p.name}（{p.stat().st_size // 1024}KB）")

    if not saved:
        return GrabResult(False, url=url, title=title, folder=folder, dir=dest_dir,
                          failed=failed, skipped=skipped,
                          note=f"{len(urls)} 个图片地址一个都没下下来（可能防盗链/需要登录）")

    # 文件名去重校验：万一站点给了同名不同图，这里再兜一层
    seen_hash: dict[str, str] = {}
    for p in list(saved):
        h = hashlib.sha1(p.read_bytes()[:262144]).hexdigest()
        if h in seen_hash:
            p.unlink(missing_ok=True)
            saved.remove(p)
            skipped += 1
    return GrabResult(True, url=url, title=title, folder=folder, dir=dest_dir,
                      saved=saved, failed=failed, skipped=skipped,
                      note=f"保存 {len(saved)} 张")
