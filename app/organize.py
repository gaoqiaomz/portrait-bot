"""作者识别 + 图库归档。"""
from __future__ import annotations

import difflib
import os
import re
import shutil
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

ILLEGAL = re.compile(r'[\\/:*?"<>|\r\n\t]')
BRACKETS = "[]【】()（）{}「」『』 "
# 作者名后面常见的分隔符，用于判断“前缀匹配”的边界，避免 ABC 误吃 ABCDE
AUTHOR_BOUNDARY = set(" \t-_.[(【（,、~·|+&")


class LibraryError(RuntimeError):
    """图库不可用/不可写，需要人看一眼的那种错误。"""


def fix_mode_if_owner(path: Path, err: OSError | None = None) -> bool:
    """目录被 chmod 成 000、但属主还是自己时，自己补回 775。

    NAS 改共享文件夹权限/回收站设置时，会把这个目录及其整棵树刷成 000，
    容器进程（PUID）虽然还是属主却读写不了，表现为「图库不可写」。
    属主有权 chmod，所以这里能自愈；不是属主就无能为力，交给提示。
    """
    if err is not None and getattr(err, "errno", None) not in (1, 13, 30):
        return False
    try:
        st = path.stat()
    except OSError:
        return False
    if st.st_uid != os.getuid():
        return False
    try:
        os.chmod(path, 0o775)
    except OSError:
        return False
    return os.access(path, os.W_OK | os.R_OK | os.X_OK)


def ensure_library(root: Path) -> None:
    """确认图库存在且当前进程能写，失败时给出可操作的提示。"""
    if not root.exists():
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise LibraryError(
                f"图库目录不存在且无法创建：{root}（{e.strerror}）。"
                f"检查 docker-compose.yml 里 /library 的卷映射路径。"
            ) from e
    # 探针文件名带上 pid：以前固定叫 .write_probe，一旦留下一个别人的残文件，
    # 后面每次 touch 都会被 EACCES 挡住，误报成「图库不可写」。
    probe = root / f".write_probe_{os.getpid()}"
    last: OSError | None = None
    for attempt in range(2):
        try:
            probe.touch()
            probe.unlink()
            return
        except OSError as e:
            last = e
            if attempt == 0 and fix_mode_if_owner(root, e):
                print(f"[lib] {root} 权限是 0，已自动改回 775（属主就是本进程）", flush=True)
                continue
            break
    uid = os.getuid()
    raise LibraryError(
        f"图库不可写：{root}（容器内进程 uid={uid}，{getattr(last, 'strerror', last)}）。\n"
        f"宿主机执行：chown -R {uid}:{os.getgid()} {root}，"
        f"或把 .env 里的 PUID 改成该目录的属主后再 up -d。"
    )


def _norm_text(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "").casefold()


def library_report(cfg) -> dict:
    """图库体检：容器里能不能真的建目录、写文件，以及 /library 到底挂没挂上。

    NAS 上权限出问题的表现是「有的任务能归档、新建作者目录却失败」，
    光看 exists / os.access 分不出来，所以这里实际建一次临时目录试试。
    另外记录 dev/inode 与 ismount：容器里看到的 /library 和宿主机目录对不上时，
    这两组数字一定不同，是判断「卷没挂上」最直接的证据。
    """
    root = Path(cfg.get("paths.library_root", "/library"))
    uid, gid = os.getuid(), os.getgid()
    rep = {
        "uid": uid, "gid": gid,
        "root": str(root),
        "host": cfg.host_path(root) if hasattr(cfg, "host_path") else str(root),
        "exists": root.exists(), "writable": False,
        "owner": "", "mkdir_ok": False, "detail": "",
        "mounted": False, "dev": "", "inode": "",
    }
    if not root.exists():
        rep["detail"] = "图库路径不存在，检查 docker-compose 里 /library 的卷映射"
        return rep
    try:
        st = root.stat()
        rep["owner"] = f"uid={st.st_uid} gid={st.st_gid} 权限={oct(st.st_mode & 0o777)[2:]}"
        rep["dev"] = str(st.st_dev)
        rep["inode"] = str(st.st_ino)
        rep["mounted"] = os.path.ismount(str(root))
    except OSError as e:
        rep["detail"] = f"{type(e).__name__}: {e}"
    rep["writable"] = os.access(root, os.W_OK)
    probe = root / f".wprobe_{uid}"
    try:
        probe.mkdir(exist_ok=True)
        probe.rmdir()
        rep["mkdir_ok"] = True
    except OSError as e:
        rep["detail"] = rep["detail"] or f"无法在 {root} 下新建目录：{type(e).__name__}: {e}"
    if rep["mkdir_ok"] and not rep["mounted"]:
        rep["detail"] = ("/library 可写，但它不是挂载点——卷可能没挂上，"
                         f"写进去的内容在 {rep['host']} 里看不到")
    return rep


def library_dirs(root: Path) -> list[tuple[str, str]]:
    """库里已有的作者目录：[(原样名, 归一化名)]，太短的忽略（容易误匹配）。"""
    out: list[tuple[str, str]] = []
    if not root.is_dir():
        return out
    for p in root.iterdir():
        if p.is_dir() and not p.name.startswith("."):
            n = _norm_text(p.name)
            if len(n) >= 2:
                out.append((p.name, n))
    return out


def match_library(filename: str, root: Path, strip_suffix: list[str] | None = None,
                  regex_author: str | None = None) -> list[dict]:
    """拿库里已有的目录名去匹配文件名，按证据强弱打分。

    分数含义：
      100 库里有和规则结果同名的目录（最强证据）
       90 目录名是文件名开头（`痴猫ss NO.236 ...` 这种）
       80 目录名出现在文件名中间，前后是分隔符
       70 目录名与规则结果高度相似（错一个字、简繁差异）

    返回按分数降序排列，同分时长名字优先（更具体）。
    """
    stem = Path(filename).stem
    plain = _norm_text(stem)                  # 保留分隔符，用于边界判断
    squeezed = norm_key(stem, strip_suffix)   # 去掉空格/下划线等，用于前缀判断
    ra = norm_key(regex_author, strip_suffix) if regex_author else ""

    results: list[dict] = []
    for name, nname in library_dirs(root):
        raw_norm = _norm_text(name)
        score, how = 0, ""

        if ra and nname == ra:
            score, how = 100, "库内同名目录"
        elif squeezed.startswith(nname):
            rest = plain[len(raw_norm):]
            if rest == "" or rest[0] in AUTHOR_BOUNDARY:
                score, how = 90, "库内目录前缀"
        if not score and len(nname) >= 3 and nname in plain:
            i = plain.index(nname)
            before = plain[i - 1] if i else ""
            after = plain[i + len(nname): i + len(nname) + 1]
            if (not before or before in AUTHOR_BOUNDARY) and (not after or after in AUTHOR_BOUNDARY):
                score, how = 80, "库内目录出现在文件名"
        if not score and ra:
            r = difflib.SequenceMatcher(None, nname, ra).ratio()
            if r >= 0.90:
                score, how = 70, f"与规则结果相近 {r:.2f}"

        if score:
            results.append({"name": name, "how": how, "score": score})

    results.sort(key=lambda x: (-x["score"], -len(x["name"])))
    return results


def match_known_author(filename: str, root: Path,
                       strip_suffix: list[str] | None = None) -> tuple[str | None, str]:
    """兼容旧接口：只取最强的一条库匹配。"""
    cands = match_library(filename, root, strip_suffix)
    if cands:
        return cands[0]["name"], cands[0]["how"]
    return None, ""


@dataclass
class AuthorDecision:
    author: str | None
    how: str = ""
    score: int = 0
    conflict: str = ""
    candidates: list[dict] = field(default_factory=list)


def find_similar_folder(name: str, root: Path, strip: list[str] | None = None,
                        threshold: float = 0.86) -> tuple[str, float] | None:
    """某个作者名是否其实等于库里已有的目录（错字 / 简繁 / 多一个后缀）。

    用来兜住大模型「提取出作者名但写法不同」的情况，避免同一作者裂成两个目录。
    返回 (库里的原样目录名, 相似度) 或 None。
    """
    key = norm_key(name, strip)
    if not key:
        return None
    best: tuple[str, float] | None = None
    for real, _norm in library_dirs(root):
        nk = norm_key(real, strip)
        if not nk:
            continue
        if nk == key:
            return real, 1.0
        r = difflib.SequenceMatcher(None, key, nk).ratio()
        if r >= threshold and (best is None or r > best[1]):
            best = (real, r)
    return best


def shortlist(filename: str, root: Path, scored: list[dict] | None = None,
              n: int = 30) -> list[str]:
    """给大模型的候选目录：库小就全发，库大就用本地打分 + 词重叠挑前 N 个。"""
    names = sorted(name for name, _ in library_dirs(root))
    if len(names) <= n:
        return names
    picked: list[str] = []
    for c in scored or []:
        if c.get("name") in names and c["name"] not in picked:
            picked.append(c["name"])
    rest = [x for x in names if x not in picked]
    tokens = {t for t in re.split(r"[\s_\-\.[\]()（）【】,、]+", _norm_text(Path(filename).stem))
              if len(t) >= 2}

    def overlap(d: str) -> int:
        nd = _norm_text(d)
        return sum(1 for t in tokens if t in nd)

    rest.sort(key=lambda d: (-overlap(d), d))
    return (picked + rest)[:n]


def decide_author(filename: str, root: Path, cfg, regex_author: str | None = None,
                  strip: list[str] | None = None) -> AuthorDecision:
    """综合“规则猜的”和“库里的目录”，给出最终作者。

    优先级：库里有同名目录 > 规则没猜出来时用库匹配 > 规则结果
    强证据冲突（前缀 90 分 vs 规则）不硬选，交给人确认。
    """
    strip = strip if strip is not None else (cfg.get("organize.author_strip_suffix", []) or [])
    min_score = int(cfg.get("organize.library_min_score", 80) or 80)
    cands = match_library(filename, root, strip, regex_author=regex_author) \
        if cfg.get("organize.library_match", True) else []
    best = cands[0] if cands else None

    if best and best["score"] >= min_score:
        same = regex_author and (norm_key(regex_author, strip) == norm_key(best["name"], strip))
        if same:
            return AuthorDecision(regex_author, best["how"], best["score"], "", cands)
        if not regex_author:
            return AuthorDecision(best["name"], best["how"], best["score"], "", cands)
        if best["score"] >= 90:
            return AuthorDecision(
                regex_author, "", best["score"],
                f"规则识别为「{regex_author}」，但库里更像「{best['name']}」（{best['how']}），请确认",
                cands,
            )
        return AuthorDecision(
            regex_author,
            f"规则（库里「{best['name']}」{best['score']}分只是沾边，未采用）",
            best["score"], "", cands,
        )

    if not regex_author and cands:
        return AuthorDecision(cands[0]["name"], cands[0]["how"], cands[0]["score"], "", cands)
    return AuthorDecision(regex_author, "规则" if regex_author else "", 0, "", cands)


def clean_author(raw: str, strip_suffix: list[str] | None = None) -> str:
    s = unicodedata.normalize("NFKC", raw or "").strip()
    s = s.strip(BRACKETS)
    s = re.sub(r"\s+", " ", s).strip()
    # 去掉尾部噪声词
    for word in strip_suffix or []:
        if not word:
            continue
        s = re.sub(rf"(?i)[\s_\-·]*{re.escape(word)}\s*$", "", s).strip()
    s = ILLEGAL.sub("_", s)
    s = s.strip(" ._~-")
    return s[:100]


def _has_letter(text: str) -> bool:
    """纯数字/纯符号不算作者名：`154_标题`、`236` 这种是期号，不是作者。"""
    return bool(re.search(r"[^\W\d_]", text or ""))


def norm_key(name: str, strip_suffix: list[str] | None = None) -> str:
    s = unicodedata.normalize("NFKC", name or "").casefold()
    for word in strip_suffix or []:
        if word:
            s = s.replace(word.casefold(), "")
    s = re.sub(r"[\s_\-·.,、()（）\[\]【】{}「」『』~]+", "", s)
    return s


def detect_author(filename: str, patterns: list[dict],
                  strip_suffix: list[str] | None = None,
                  aliases: dict | None = None) -> tuple[str | None, str]:
    """返回 (作者, 命中的规则名)。"""
    stem = Path(filename).stem if Path(filename).suffix.lower() in {
        ".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".iso", ".001"
    } else filename
    for idx, p in enumerate(patterns or []):
        regex = p.get("regex") if isinstance(p, dict) else None
        if not regex:
            continue
        try:
            m = re.search(regex, stem, re.IGNORECASE)
        except re.error:
            continue
        if not m:
            continue
        try:
            author = m.group("author")
        except IndexError:
            continue
        if not author:
            continue
        author = clean_author(author, strip_suffix)
        if not author or not _has_letter(author):
            continue
        for old, new in (aliases or {}).items():
            if norm_key(old, strip_suffix) == norm_key(author, strip_suffix):
                author = new
                break
        return author, (p.get("name") or f"rule#{idx + 1}")
    return None, ""


@dataclass
class Target:
    path: Path | None
    author: str
    how: str                      # exact / normalized / fuzzy / new / ambiguous / unknown
    candidates: list[tuple[str, float]] = field(default_factory=list)
    note: str = ""


def scan_existing(root: Path, strip_suffix: list[str] | None = None) -> dict[str, Path]:
    index: dict[str, Path] = {}
    if not root.exists():
        return index
    for p in root.iterdir():
        if p.is_dir() and not p.name.startswith("."):
            index[norm_key(p.name, strip_suffix)] = p
    return index


def resolve_target(root: Path, author: str, cfg, auto_fuzzy: bool | None = None) -> Target:
    strip = cfg.get("organize.author_strip_suffix", []) or []
    threshold = float(cfg.get("organize.fuzzy_threshold", 0.90))
    if auto_fuzzy is None:
        auto_fuzzy = bool(cfg.get("organize.auto_use_fuzzy", False))
    root.mkdir(parents=True, exist_ok=True)
    dirs = {p.name: p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")}

    # 1) 原样同名目录
    if author in dirs:
        return Target(dirs[author], author, "exact")

    # 2) 忽略大小写
    lower = {n.casefold(): p for n, p in dirs.items()}
    if author.casefold() in lower:
        return Target(lower[author.casefold()], author, "normalized",
                      note=f"大小写不同，匹配到 {lower[author.casefold()].name}")

    # 3) 归一化同名目录（去空格/下划线/全半角差异）
    index = {norm_key(n, strip): p for n, p in dirs.items()}
    key = norm_key(author, strip)
    if key in index:
        return Target(index[key], author, "normalized", note=f"归一化匹配到 {index[key].name}")

    # 4) 相似度兜底
    scored = [
        (p.name, difflib.SequenceMatcher(None, key, k).ratio())
        for k, p in index.items() if k and key
    ]
    scored.sort(key=lambda x: x[1], reverse=True)
    best = [s for s in scored if s[1] >= threshold]
    if best:
        if len(best) > 1 and abs(best[0][1] - best[1][1]) < 0.02:
            return Target(None, author, "ambiguous", candidates=best[:5],
                          note="多个目录相似度接近，需要人工确认")
        name, score = best[0]
        if auto_fuzzy:
            return Target(root / name, author, "fuzzy", candidates=best[:5],
                          note=f"相似度 {score:.2f} 匹配到 {name}")
        return Target(None, author, "fuzzy", candidates=best[:5],
                      note=f"疑似已有目录 {name}（相似度 {score:.2f}），需确认")

    return Target(None, author, "new", candidates=best[:5], note="库中无同名作者，将新建目录")


def safe_name(name: str) -> str:
    s = ILLEGAL.sub("_", name).strip(" .")
    return s[:120] or "untitled"


def _merge_move(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for child in list(src.iterdir()):
        target = dst / child.name
        if not target.exists():
            shutil.move(str(child), str(target))
        elif child.is_dir() and target.is_dir():
            _merge_move(child, target)
        else:
            i = 1
            while True:
                alt = dst / f"{child.stem}__{i}{child.suffix}"
                if not alt.exists():
                    shutil.move(str(child), str(alt))
                    break
                i += 1
    shutil.rmtree(src, ignore_errors=True)


# 公开别名：改作者时要把已归档的目录并进另一个作者目录
merge_move = _merge_move


def place_pack(src: Path, author_dir: Path, pack_name: str, cfg) -> tuple[Path | None, str]:
    """把解压出来的内容放进作者目录，返回 (最终路径, 说明)。"""
    flatten = bool(cfg.get("organize.flatten_single_root", True))
    on_conflict = str(cfg.get("organize.on_conflict", "merge"))

    entries = [p for p in src.iterdir() if not p.name.startswith(".")]
    if not entries:
        return None, "解压目录为空"

    src_root = src
    name = pack_name
    if flatten and len(entries) == 1 and entries[0].is_dir():
        src_root = entries[0]
        name = entries[0].name

    author_dir.mkdir(parents=True, exist_ok=True)
    strip = cfg.get("organize.author_strip_suffix", []) or []
    if norm_key(name, strip) == norm_key(author_dir.name, strip):
        # 避免 author/author/ 这种嵌套
        if src_root.is_dir():
            _merge_move(src_root, author_dir)
            shutil.rmtree(src, ignore_errors=True) if src != src_root else None
            return author_dir, "内容并入作者目录"
        dest = author_dir / safe_name(name)
    else:
        dest = author_dir / safe_name(name)

    if dest.exists():
        if on_conflict == "skip":
            return None, f"目标已存在，按配置跳过：{dest}"
        if on_conflict == "rename":
            i = 2
            while dest.exists():
                dest = author_dir / f"{safe_name(name)}_{i}"
                i += 1
        else:
            if src_root.is_dir() and dest.is_dir():
                _merge_move(src_root, dest)
                return dest, "合并到已有目录"
            i = 2
            while dest.exists():
                dest = author_dir / f"{safe_name(name)}_{i}"
                i += 1

    if src_root.is_dir():
        shutil.move(str(src_root), str(dest))
    else:
        dest.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src_root), str(dest / src_root.name))
    return dest, "已归档"
