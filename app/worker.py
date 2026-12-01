"""任务流水线：解压 -> 识别作者 -> 归档。在工作线程中运行。"""
from __future__ import annotations

import os
import re
import shutil
import threading
import time
import traceback
from pathlib import Path
from typing import Callable

from . import extract, llm, organize, volumes


def human_size(n: int | float) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024
    return f"{n:.1f}TB"


def _glob_key(name: str, keep: int = 12) -> str:
    """从目录名里取一段用作通配符，绕开不可见字符（NFD / 尾随空格 / 全半角）。

    `Son Ye Eun` -> `Son*Ye*Eun`，`阿半今天很开心` -> 原样截断。
    名字里的空格用 * 代替，避免通配符匹配不上带空格的真名。
    """
    parts = [p for p in re.split(r"\s+", (name or "").strip()) if p]
    if not parts:
        return ""
    out = parts[0]
    for p in parts[1:]:
        if len(out) + len(p) + 1 > keep:
            break
        out += "*" + p
    return out[:keep].rstrip("*")


class Pipeline:
    def __init__(self, db, cfg, notifier: Callable[[int, str], None] | None = None):
        self.db = db
        self.cfg = cfg
        self.notify = notifier or (lambda _tid, _text: None)
        self.vol = None  # VolumeManager，main 里注入
        # 每个任务一把锁：同一任务被两个请求同时改作者时，后到的直接返回「忙」，
        # 不会两边同时搬目录（搬一半的文件比报错更难收拾）
        self._locks: dict[int, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    # ---------- 工具 ----------
    def _log(self, tid: int, msg: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.db.log(tid, f"[{stamp}] {msg}")
        print(f"[task {tid}] {msg}", flush=True)

    def _progress(self, tid: int, value: int) -> None:
        self.db.update_task(tid, progress=max(0, min(100, value)))

    def _fail_text(self, res, file_name: str) -> tuple[str, str]:
        """把失败原因翻成一句人话，返回（阶段名, 通知正文）。"""
        tail = (res.note or "")[-260:]
        if res.reason == "wrong_password":
            return "密码错误", (
                f"密码错误\n{file_name}\n"
                f"已试 {res.tried} 个密码（外加无密码）全都没解开。\n"
                f"到 WebUI → 密码本 补上正确密码，然后点『重新处理』，不用重发文件。"
            )
        if res.reason == "no_passwords":
            return "密码错误", (
                f"需要密码，但密码本是空的\n{file_name}\n"
                f"到 WebUI → 密码本 添加后再点『重新处理』。"
            )
        if res.reason == "truncated":
            return "文件不完整", (
                f"文件没下完整\n{file_name}\n"
                f"删掉本地残包后点『重新处理』会重新从 Telegram 下载。"
            )
        if res.reason == "corrupt":
            return "压缩包损坏", (
                f"压缩包损坏或不是有效压缩包\n{file_name}\n{tail}"
            )
        if res.reason == "tool_error":
            return "解压工具缺失", f"容器里没有解压工具\n{res.note}"
        if res.reason == "missing_volume":
            return "缺少分卷", f"缺少分卷\n{file_name}\n{tail}"
        return "解压失败", f"解压失败\n{file_name}\n{tail}"

    def _place_single_file(self, tid: int, task: dict, src: Path) -> None:
        """非压缩包：直接按作者丢进目录。"""
        cfg = self.cfg
        file_name = task.get("file_name") or src.name
        patterns = cfg.get("organize.author_patterns", []) or []
        strip = cfg.get("organize.author_strip_suffix", []) or []
        aliases = cfg.get("organize.author_aliases", {}) or {}

        author, rule = organize.detect_author(file_name, patterns, strip, aliases)
        if author:
            self._log(tid, f"作者识别：{author}（规则 {rule}）")
        else:
            author, _ = organize.match_known_author(file_name, Path(cfg.library_root), strip)
            if author:
                self._log(tid, f"作者识别（库内已有目录前缀）：{author}")
            else:
                author = cfg.get("organize.unknown_author", "未识别作者")
                self._log(tid, "未识别作者，放入占位目录")

        root = Path(cfg.library_root)
        target = organize.resolve_target(root, author, cfg)
        dest_dir = target.path
        if dest_dir is None:
            dest_dir = root / organize.safe_name(author)
            self._log(tid, f"新建作者目录：{dest_dir.name}（{target.note}）")
        dest_dir.mkdir(parents=True, exist_ok=True)

        dest = dest_dir / organize.safe_name(src.name)
        i = 1
        while dest.exists():
            dest = dest_dir / f"{Path(organize.safe_name(src.name)).stem}__{i}{src.suffix}"
            i += 1
        shutil.move(str(src), str(dest))
        self.db.update_task(tid, status="done", author=author, target_path=str(dest),
                            stage="完成", progress=100)
        self._log(tid, f"单文件归档：{dest}")
        self.notify(tid, f"✅ 任务 #{tid} 完成\n作者：{author}\n位置：{dest}")

    # ---------- 主流程 ----------
    def run(self, tid: int) -> None:
        task = self.db.get_task(tid)
        if not task:
            return
        try:
            self._do(tid, task)
        except Exception as e:  # noqa: BLE001
            self._log(tid, f"异常：{e}")
            self._log(tid, traceback.format_exc(limit=3))
            self.db.update_task(tid, status="failed", stage="异常", error=str(e)[:800])
            self.notify(tid, f"❌ 任务 #{tid} 失败：{e}")

    def _do(self, tid: int, task: dict) -> None:
        archive = Path(task.get("local_path") or "")
        file_name = task.get("file_name") or archive.name
        if not task.get("local_path"):
            self.db.update_task(tid, status="failed", error="没有可处理的文件（分卷未到齐或已被清理）")
            return
        if not archive.exists():
            self.db.update_task(tid, status="failed", error="压缩包不存在")
            self.notify(tid, f"❌ 任务 #{tid}：压缩包不见了")
            return

        # 图库不可写就别白忙一场（解压很贵）
        try:
            organize.ensure_library(Path(self.cfg.library_root))
        except organize.LibraryError as e:
            msg = str(e)
            self.db.update_task(tid, status="failed", error=msg[:800], stage="图库不可写")
            self._log(tid, msg)
            self.notify(tid, f"❌ 任务 #{tid} 图库不可写\n{msg}")
            return

        cfg = self.cfg
        if not extract.is_archive_name(file_name):
            self._place_single_file(tid, task, archive)
            return

        self.db.update_task(tid, status="extracting", stage="解压", progress=0)
        self._log(tid, f"开始解压 {file_name}（{human_size(task.get('file_size'))}）")

        outdir = Path(cfg.work_dir) / f"task_{tid}" / "extracted"
        passwords = cfg.passwords()
        fp = ""
        cached = None
        try:
            fp = extract.fingerprint(archive)
            cached = self.db.cached_password(fp)
            if cached is not None:
                self._log(tid, "使用上次成功的密码（按包指纹缓存）")
        except OSError:
            pass

        last_emit = [0.0]

        def on_prog(v: int) -> None:
            if time.time() - last_emit[0] > 0.8:
                last_emit[0] = time.time()
                self._progress(tid, v)

        res = extract.extract_archive(
            archive, outdir, passwords,
            codepage=int(cfg.get("extract.zip_codepage", 936) or 0),
            cached=cached,
            on_progress=on_prog,
            log=lambda m: self._log(tid, m),
        )
        if not res.ok:
            # 缺分卷：转入等待队列，等其余卷到齐后自动继续
            if (self.vol and self.vol.enabled
                    and (res.reason == "missing_volume"
                         or volumes.looks_like_missing_volume(res.note, file_name))):
                self.vol.adopt(tid)
                self.db.update_task(tid, stage="等待其余分卷")
                self.notify(
                    tid,
                    f"⏳ 任务 #{tid} 缺分卷\n{file_name}\n"
                    f"已转入等待（{self.vol.timeout // 60} 分钟内到齐会自动继续）",
                )
                return

            stage, human = self._fail_text(res, file_name)
            self.db.update_task(tid, status="failed", error=res.note[:800], stage=stage)
            self._log(tid, res.note)
            self.notify(tid, f"❌ 任务 #{tid} {human}")
            return

        if fp:
            self.db.cache_password(fp, res.password)
        pwd_desc = "无密码" if res.password is None else "密码命中"
        self._log(tid, f"解压完成（{pwd_desc}，{res.files} 个文件）")
        self.db.update_task(tid, password=res.password or "", progress=100)

        if cfg.get("extract.recursive", True):
            n = extract.extract_nested(
                outdir, res.password,
                max_depth=int(cfg.get("extract.max_depth", 2)),
                delete_nested=bool(cfg.get("extract.delete_nested", True)),
                codepage=int(cfg.get("extract.zip_codepage", 936) or 0),
                log=lambda m: self._log(tid, m),
            )
            if n:
                self._log(tid, f"嵌套包展开 {n} 个")

        dest = self._organize(tid, task, outdir, file_name)
        if dest is None:
            return

        # ---- 原包留档（分卷组整组留档）----
        author = (self.db.get_task(tid) or {}).get("author") or "未识别作者"
        group_dir = task.get("group_dir")
        originals: list[Path] = []
        if group_dir and Path(group_dir).exists():
            originals = [p for p in Path(group_dir).iterdir() if p.is_file()]
        elif archive.exists():
            originals = [archive]

        if cfg.get("extract.keep_archive", True) and originals:
            arc_home = str(cfg.get("paths.archive_dir", "") or "")
            if arc_home:
                keep = Path(arc_home) / organize.safe_name(author)
            else:
                keep = (dest if dest.is_dir() else dest.parent) / "_archives"
            try:
                keep.mkdir(parents=True, exist_ok=True)
                for p in originals:
                    shutil.move(str(p), str(keep / p.name))
                self._log(tid, f"原压缩包已留档：{keep}（{len(originals)} 个文件）")
            except OSError as e:
                self._log(tid, f"原包留档失败（不影响结果）：{e}")
        else:
            for p in originals:
                p.unlink(missing_ok=True)
        if group_dir and Path(group_dir).exists():
            shutil.rmtree(group_dir, ignore_errors=True)

        # ---- 清理工作目录 ----
        shutil.rmtree(Path(cfg.work_dir) / f"task_{tid}", ignore_errors=True)

        self.notify(
            tid,
            f"✅ 任务 #{tid} 完成\n作者：{author}\n文件：{file_name}\n位置：{dest}",
        )

    def _author_target(self, author: str) -> organize.Target:
        """人工指定作者时的目标解析：只认精确/归一化同名目录，其余按输入新建。

        刻意不做相似度自动采用 —— 用户已经把名字写出来了，系统不该擅自改成
        库里另一个「看起来像」的目录（那正是错归档的来源）。相似目录只作为
        提示返回，让用户自己决定。
        """
        cfg = self.cfg
        root = Path(cfg.library_root)
        strip = cfg.get("organize.author_strip_suffix", []) or []
        if not root.exists():
            return organize.Target(path=None, author=author, how="new",
                                   note=f"图库根目录不存在：{root}")
        dirs = {q.name: q for q in root.iterdir()
                if q.is_dir() and not q.name.startswith(".")}
        if author in dirs:
            return organize.Target(path=dirs[author], author=author, how="exact")
        lower = {n.casefold(): q for n, q in dirs.items()}
        if author.casefold() in lower:
            q = lower[author.casefold()]
            return organize.Target(path=q, author=author, how="normalized",
                                   note=f"大小写不同，用库内目录「{q.name}」")
        index = {organize.norm_key(n, strip): q for n, q in dirs.items()}
        key = organize.norm_key(author, strip)
        if key and key in index:
            q = index[key]
            return organize.Target(path=q, author=author, how="normalized",
                                   note=f"归一化后与库内目录「{q.name}」相同，复用它")
        sim = organize.find_similar_folder(author, root, strip)
        note = "库里没有同名目录，将新建"
        if sim and sim[0]:
            note += f"（库内有相近目录「{sim[0]}」，相似度 {sim[1]:.2f}；要并进去请把名字改成它）"
        return organize.Target(path=None, author=author, how="new", note=note)

    def _author_dir(self, author: str) -> tuple[Path, str, str]:
        """人工指定的作者目录，不存在就按名字新建。返回 (目录, 方式, 提示)。"""
        t = self._author_target(author)
        if t.path is not None:
            return t.path, t.how, t.note
        return Path(self.cfg.library_root) / organize.safe_name(author), "new", t.note

    def _detect(self, tid: int, task: dict, outdir: Path, file_name: str) -> organize.Target | None:
        """自动识别作者（原 _organize 的前半段）。返回 None 表示已转入「待确认」。"""
        cfg = self.cfg
        root = Path(cfg.library_root)
        unknown = cfg.get("organize.unknown_author", "未识别作者")
        patterns = cfg.get("organize.author_patterns", []) or []
        strip = cfg.get("organize.author_strip_suffix", []) or []
        aliases = cfg.get("organize.author_aliases", {}) or {}

        author, rule = organize.detect_author(file_name, patterns, strip, aliases)
        if author:
            self._log(tid, f"作者识别：{author}（规则 {rule}）")
        else:
            # 退一步 1：看解压出来的根目录名
            tops = [q for q in outdir.iterdir() if not q.name.startswith(".")]
            if len(tops) == 1 and tops[0].is_dir():
                author, rule = organize.detect_author(tops[0].name, patterns, strip, aliases)
                if author:
                    self._log(tid, f"作者识别（根目录回退）：{author}（规则 {rule}）")

        # ---- 以库为准：拿已有目录名去匹配文件名 ----
        decision = organize.decide_author(file_name, root, cfg, regex_author=author, strip=strip)
        cands = decision.candidates

        # ---- 要不要问大模型：本地已匹配到库内目录就不问，需要新建才问 ----
        want_model, why = llm.should_ask(decision, cfg)
        if cfg.get("llm.enabled", False):
            self._log(tid, ("调用大模型：" if want_model else "不调用大模型：") + why)

        if want_model:
            picked = organize.shortlist(file_name, root, cands,
                                        int(cfg.get("llm.max_candidates", 30) or 30))
            self._log(tid, f"候选目录 {len(picked)} 个")
            ans = llm.choose(file_name, picked, cfg, log=lambda m: self._log(tid, m))
            if ans:
                real = llm.pick_folder(ans, picked, organize.norm_key)
                if real:
                    decision.author = real
                    decision.how = f"大模型选择（置信度 {ans['confidence']}）"
                    decision.score = 100
                    decision.conflict = ""
                elif ans.get("new_author"):
                    name = organize.clean_author(ans["new_author"], strip)
                    # 模型给的新名字，可能只是库里已有目录的另一种写法 -> 复用，别新建
                    sim = organize.find_similar_folder(name, root, strip)
                    if sim:
                        decision.author = sim[0]
                        decision.how = (f"大模型给「{name}」，与库内「{sim[0]}」"
                                        f"相似度 {sim[1]:.2f}，复用已有目录")
                        decision.score = 100
                    else:
                        decision.author = name
                        decision.how = f"大模型提取作者（置信度 {ans['confidence']}）"
                        decision.score = 60
                    decision.conflict = ""

        if decision.conflict:
            self.db.update_task(tid, author=decision.author or "", extract_dir=str(outdir))
            tips = "、".join(f"{c['name']}({c['score']})" for c in cands[:5])
            self.db.update_task(tid, status="waiting", stage="等待确认作者",
                                author_note=f"{decision.conflict}；候选：{tips}")
            self._log(tid, decision.conflict)
            self.notify(
                tid,
                f"⚠️ 任务 #{tid} 作者有歧义\n{file_name}\n{decision.conflict}\n"
                f"候选：{tips}\n\n在 WebUI 里点一下正确的那个即可",
            )
            return None

        author = decision.author or unknown
        if decision.score:
            self._log(tid, f"作者确定：{author}（{decision.how}，{decision.score}分）")
        elif decision.author:
            self._log(tid, f"作者确定：{author}（{decision.how}）")
        else:
            author = unknown
            self._log(tid, "未能识别作者，归入占位目录，可在 WebUI 里改名归档")

        target = organize.resolve_target(root, author, cfg)
        if target.path is None and target.how == "new" and author != unknown:
            # 库里没有这个作者 -> 按作者名新建目录
            target.path = root / organize.safe_name(author)
            self._log(tid, f"未找到同名作者目录，新建：{target.path.name}")
        target.author = author
        return target

    def _organize(self, tid: int, task: dict, outdir: Path, file_name: str,
                  pack_name: str | None = None) -> Path | None:
        """作者识别 + 落盘。压缩包和链接抓取共用这一段。

        返回最终路径；返回 None 表示已经进「待确认/失败/跳过」，调用方不要再往下走。
        """
        cfg = self.cfg
        unknown = cfg.get("organize.unknown_author", "未识别作者")
        self.db.update_task(tid, status="organizing", stage="识别作者")

        # 人工指定过作者：以数据库为准，跳过全部自动识别（含大模型）。
        # 这条分支让「下载/解压途中就填好作者」在归档阶段也能生效。
        fresh = self.db.get_task(tid) or task
        manual = organize.clean_author(
            fresh.get("author") or "",
            cfg.get("organize.author_strip_suffix", []) or []) \
            if fresh.get("author_locked") else ""

        if manual:
            author = manual
            self._log(tid, f"使用人工指定作者：{author}（跳过自动识别）")
            target = self._author_target(author)
            if target.path is None:
                target.path = Path(cfg.library_root) / organize.safe_name(author)
                target.how = "manual"
                self._log(tid, f"按人工指定新建作者目录：{target.path.name}")
            else:
                self._log(tid, f"人工指定匹配到库内目录：{target.path.name}（{target.how}）")
            self.db.update_task(tid, author=author, extract_dir=str(outdir))
        else:
            target = self._detect(tid, task, outdir, file_name)
            if target is None:
                return None
            author = target.author
            self.db.update_task(tid, author=author, extract_dir=str(outdir))

        if target.path is None:
            if author == unknown:
                why = "作者名未识别，请在 WebUI 填写正确作者名后归档"
            else:
                why = target.note or "需要人工确认作者目录"
            self._log(tid, f"待确认：{why}")
            if target.candidates:
                cand = "、".join(f"{n}({s:.2f})" for n, s in target.candidates)
                self._log(tid, f"候选目录：{cand}")
            self.db.update_task(tid, status="waiting", author_note=why,
                                stage="等待确认作者")
            self.notify(
                tid,
                f"⚠️ 任务 #{tid} 已解压，但作者目录需确认\n"
                f"文件：{file_name}\n识别作者：{author}\n{why}\n\n"
                f"在 WebUI 填写正确作者名即可完成归档",
            )
            return None

        # 链接标题里可能带 "NO.001" 这种点号，Path().stem 会把 ".001 示例图包" 当后缀切掉，
        # 所以压缩包才用 stem，链接抓取直接把标题原样传进来
        dest, note, is_error = self._place(outdir, target.path,
                                           pack_name or Path(file_name).stem, file_name)
        if dest is None:
            if is_error:
                self.db.update_task(tid, status="failed", error=note[:800],
                                    author_note=note, stage="归档失败")
                self._log(tid, note)
                self.notify(tid, f"❌ 任务 #{tid} 归档失败\n{note}")
            else:
                self.db.update_task(tid, status="skipped", author_note=note, stage="跳过")
                self._log(tid, note)
                self.notify(tid, f"⚠️ 任务 #{tid} 跳过：{note}")
            return None

        self._log(tid, f"归档完成：{dest}（{note}）")
        self.db.update_task(tid, status="done", target_path=str(dest),
                            stage="完成", progress=100, author_note=note)
        return dest

    def run_link(self, tid: int, outdir: Path, name: str) -> None:
        """链接抓取出来的目录：不解压，直接识别作者 + 落盘。"""
        task = self.db.get_task(tid)
        if not task:
            return
        try:
            self.db.update_task(tid, status="organizing", stage="识别作者",
                                extract_dir=str(outdir))
            dest = self._organize(tid, task, outdir, name, pack_name=name)
        except Exception as e:  # noqa: BLE001
            self._log(tid, f"异常：{e}")
            self.db.update_task(tid, status="failed", stage="异常", error=str(e)[:800])
            self.notify(tid, f"❌ 任务 #{tid} 失败：{e}")
            return
        if dest is None:
            return                      # 待确认 / 跳过，素材留在原处等人工确认
        self._log(tid, f"链接归档完成：{dest}")
        shutil.rmtree(Path(self.cfg.work_dir) / f"task_{tid}", ignore_errors=True)
        self.notify(tid, f"✅ 任务 #{tid} 完成（链接）\n标题：{name}\n位置：{dest}")

    # ---------- 人工改作者 ----------
    # 还没解压完的状态：这时候归档没有素材，必须拦住
    NOT_READY = {
        "queued": "排队中", "downloading": "下载中", "extracting": "解压中",
        "organizing": "归档中", "collecting": "收集中", "waiting_volumes": "等待分卷",
    }

    def _perm_hint(self, path: Path, e: OSError | None = None) -> str:
        """落盘失败的可操作提示。

        两个坑都要避开：
        1) 要写的目录可能还不存在（新建作者目录），这时让用户 chown 那个不存在的
           路径只会得到 `No such file or directory`；
        2) 库里的目录名可能带不可见字符（从 Mac 经 SMB 建的目录常是 NFD 组合字符、
           或尾部带空格），手打的名字在 ls 里找不到。所以给出 -b 和 repr 的精确名。
        """
        try:
            uid, gid = os.getuid(), os.getgid()
        except Exception:  # noqa: BLE001
            uid = gid = "?"
        host = self.cfg.host_path
        target_host = host(path)

        exist = path
        for _ in range(20):
            if exist.exists() or exist.parent == exist:
                break
            exist = exist.parent
        exist_host = host(exist)
        owner = ""
        ids = ""
        try:
            st = exist.stat()
            owner = f"（uid={st.st_uid} gid={st.st_gid} 权限={oct(st.st_mode & 0o777)[2:]}）"
            ids = f"dev={st.st_dev} inode={st.st_ino}"
        except OSError:
            pass

        errno = getattr(e, "errno", None)
        perm = e is None or isinstance(e, PermissionError) or errno in (1, 13, 30)
        detail = (f"{type(e).__name__}: {getattr(e, 'strerror', e)}" if e else "目标目录不可写")
        head = "归档失败（权限）" if perm else "归档失败"
        target_exists = path.exists()
        lines = [
            f"{head}：{detail}",
            f"目标目录：{target_host}" + ("" if target_exists else "（还不存在，需要新建）"),
            f"目录名原样：{path.name!r}",
            f"最近的存在上级：{exist_host}{owner}" + (f"  {ids}" if ids else ""),
            f"容器内进程：uid={uid} gid={gid}",
        ]
        if perm:
            lines += [
                "在 NAS 的 root 终端执行：",
                f"  ls -lb '{exist_host}'                      # -b 会显示不可见字符",
                f"  stat -c '%d:%i %U:%G %a %n' '{exist_host}'",
                f"  chown {uid}:{gid} '{exist_host}'           # 只改这一层，不动里面的文件",
                "不想改属主就用 ACL（绿联/群晖的共享目录更推荐）：",
                f"  setfacl -m u:{uid}:rwx '{exist_host}'",
            ]
            key = _glob_key(path.name)
            if target_exists and key:
                lines += [
                    "名字里可能带看不见的字符（Mac 经 SMB 建的目录常这样），手打会找不到，用通配符：",
                    f"  chown {uid}:{gid} '{host(path.parent)}'/*{key}*",
                ]
            lines += [
                "如果这个目录是你在 NAS 管理端用别的账号建的（属主显示 1000 或 root）：",
                "  重启容器即可 —— 启动时会把图库顶层目录的属主改回 PUID；",
                "  然后回本页点「按此作者归档」，解压内容还在，不用重新下载。",
                f"如果整个图库都不可写：把 .env 的 PUID/PGID 改成上面那个上级目录的属主，再 up -d。",
                "如果上面那条 stat 报「没有这个文件」，说明容器里的 /library 不是这个宿主机目录：",
                "  在容器里看 dev：docker exec portrait-bot stat -c '%d:%i %n' /library",
                "  两边的设备号/inode 不一致 = 卷没挂对（检查 docker-compose.yml 的 volumes 段）",
            ]
        else:
            lines += [f"空间/文件系统问题，先看：df -h '{exist_host}'"]
        return "\n".join(lines)

    def _place(self, outdir: Path, author_dir: Path, pack_name: str, file_name: str
               ) -> tuple[Path | None, str, bool]:
        """落盘。返回 (路径, 说明, 是否属于"环境错误")。

        环境错误（权限/空间）要标 failed 并给出可操作的命令，不能当成"跳过"糊过去。
        """
        if not author_dir.exists():
            # 作者目录要新建：这一步失败最常见（父目录不属于容器进程）
            try:
                author_dir.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                # 父目录被 chmod 成 000 但属主是自己时，先自愈再试一次
                if organize.fix_mode_if_owner(author_dir.parent, e):
                    print(f"[worker] {author_dir.parent} 权限是 0，已改回 775 后重试", flush=True)
                    try:
                        author_dir.mkdir(parents=True, exist_ok=True)
                    except OSError as e2:
                        print(f"[worker] 新建作者目录仍失败：{type(e2).__name__}: {e2}", flush=True)
                        return None, self._perm_hint(author_dir, e2), True
                else:
                    print(f"[worker] 新建作者目录失败：{type(e).__name__}: {e}", flush=True)
                    return None, self._perm_hint(author_dir, e), True
        elif not os.access(author_dir, os.W_OK):
            # 同上：作者目录本身被刷成 000（NAS 改共享权限时整棵树都会中招）
            if organize.fix_mode_if_owner(author_dir):
                print(f"[worker] {author_dir} 权限是 0，已改回 775", flush=True)
            else:
                return None, self._perm_hint(author_dir), True
        try:
            dest, note = organize.place_pack(outdir, author_dir, pack_name, self.cfg)
            return dest, note, False
        except OSError as e:
            print(f"[worker] 归档落盘失败：{type(e).__name__}: {e}\n"
                  f"{traceback.format_exc()}", flush=True)
            return None, self._perm_hint(author_dir, e), True

    # ---------- 人工指定作者（任意阶段）----------
    # 正在跑：改库里的 author + locked，_organize 读库时会用上
    ACTIVE = {"downloading", "extracting", "organizing"}
    # 可以重来：有解压内容就直接归档，没素材就回排队
    RETRYABLE = {"waiting", "failed", "skipped", "cancelled"}
    QUEUED = {"queued", "collecting", "waiting_volumes"}

    STAGE_WORD = {
        "queued": "排队", "collecting": "收集分卷", "downloading": "下载",
        "extracting": "解压", "organizing": "归档", "waiting": "待确认",
        "waiting_volumes": "等待分卷", "done": "完成", "failed": "失败",
        "skipped": "跳过", "cancelled": "已取消", "merged": "已并入",
    }

    def _task_lock(self, tid: int) -> threading.Lock:
        with self._locks_guard:
            lk = self._locks.get(tid)
            if lk is None:
                lk = threading.Lock()
                self._locks[tid] = lk
            return lk

    def _container_path(self, raw: str | None) -> Path:
        """target_path 可能是历史数据里的宿主机路径，翻回容器内路径再判断存在性。"""
        s = (raw or "").strip()
        if not s:
            return Path("")
        lib = Path(self.cfg.library_root)
        host = str(self.cfg.get("paths.host_library_root", "") or "").strip().rstrip("/")
        if host:
            if s == host:
                return lib
            if s.startswith(host + "/"):
                return lib / s[len(host) + 1:]
        return Path(s)

    def apply_author(self, tid: int, author: str) -> dict:
        """任意阶段人工指定作者，返回结构化结果（WebUI 与 TG 共用）。

        action：
          reorganized  已归档的搬到新作者目录（修正归档结果，不重新解压）
          archived     有解压内容，当场重新归档
          queued       已记录作者并重新排队（会重新下载/解压）
          deferred     正在跑，已记录，归档阶段自动生效
          unchanged    已经是这个作者，什么都没动
          blocked      任务已并入别的任务，不能单独操作
          busy         这个任务上一次归档操作还没结束
          not_found / error
        """
        lock = self._task_lock(tid)
        if not lock.acquire(blocking=False):
            return {"ok": False, "action": "busy", "status": "",
                    "info": "这个任务上一次归档操作还没结束，等几秒再试"}
        try:
            return self._apply_author(tid, author)
        except Exception as e:  # noqa: BLE001
            print(f"[worker] 指定作者 #{tid} 异常：{e}\n{traceback.format_exc()}", flush=True)
            try:
                self.db.update_task(tid, status="failed", stage="指定作者失败",
                                    error=f"{type(e).__name__}: {e}"[:800])
            except Exception:  # noqa: BLE001
                pass
            return {"ok": False, "action": "error", "status": "",
                    "info": f"指定作者失败：{type(e).__name__}: {e}"}
        finally:
            lock.release()

    def _apply_author(self, tid: int, raw_author: str) -> dict:
        cfg = self.cfg
        strip = cfg.get("organize.author_strip_suffix", []) or []
        task = self.db.get_task(tid)
        if not task:
            return {"ok": False, "action": "not_found", "status": "",
                    "info": f"任务 #{tid} 不存在（可能已被删除）"}

        status = (task.get("status") or "").strip()
        word = self.STAGE_WORD.get(status, status)

        # ---- 作者名校验：先把「根本不能当目录名」的挡掉，再清洗 ----
        raw = (raw_author or "").strip()
        if not raw:
            return {"ok": False, "action": "error", "status": status,
                    "info": "作者名不能为空"}
        if len(raw) > 120:
            return {"ok": False, "action": "error", "status": status,
                    "info": f"作者名太长（{len(raw)} 字），请控制在 100 字内"}
        if raw in (".", "..") or re.search(r'[\\/:*?"<>|\x00-\x1f]', raw):
            return {"ok": False, "action": "error", "status": status,
                    "info": '作者名里有不能做目录名的字符（/ \\ : * ? " < > |）'}
        author = organize.clean_author(raw, strip)
        if not author:
            return {"ok": False, "action": "error", "status": status,
                    "info": "作者名无效（去掉符号后是空的）"}
        if author.startswith("."):
            return {"ok": False, "action": "error", "status": status,
                    "info": "作者名不能以 . 开头"}

        root = Path(cfg.library_root)
        if not root.exists():
            return {"ok": False, "action": "error", "status": status,
                    "info": f"图库根目录不存在：{root}（检查 compose 的卷映射）"}

        same = bool(task.get("author")) and \
            organize.norm_key(task.get("author"), strip) == organize.norm_key(author, strip)

        if status == "merged":
            return {"ok": False, "action": "blocked", "status": status,
                    "info": f"这个任务已并入别的任务（{task.get('target_path') or '-'}），"
                            f"请在主任务上指定作者"}

        # ---- 已完成：搬目录，修正归档结果 ----
        if status == "done":
            return self._reorg_done(tid, task, author)

        # ---- 正在跑：记下来，_organize 读库时生效 ----
        if status in self.ACTIVE:
            self.db.update_task(tid, author=author, author_locked=1, error=None,
                                author_note=f"已人工指定作者：{author}（{word}中，归档时生效）")
            self._log(tid, f"人工指定作者：{author}（当前{word}，归档阶段使用）")
            return {"ok": True, "action": "deferred", "status": status, "author": author,
                    "info": f"已记录作者「{author}」。任务正在{word}，归档时会直接用这个名字"}

        # ---- 待确认 / 失败 / 跳过 / 取消：有素材就当场归档 ----
        if status in self.RETRYABLE:
            raw_dir = (task.get("extract_dir") or "").strip()
            outdir = Path(raw_dir) if raw_dir else None
            if outdir and outdir.is_dir():
                return self._archive_from_extract(tid, task, author)
            tail = "，会重新下载原文件" if status in ("failed", "cancelled") else ""
            return self._requeue(tid, author,
                                 f"已指定作者「{author}」并重新排队{tail}")

        # ---- 排队中：等轮到它时直接用 ----
        if status in self.QUEUED:
            self.db.update_task(tid, author=author, author_locked=1, error=None,
                                author_note=f"已指定作者：{author}")
            self._log(tid, f"人工指定作者：{author}（{word}，处理时直接使用）")
            return {"ok": True, "action": "deferred", "status": status, "author": author,
                    "info": f"已记录作者「{author}」，轮到它时会直接归档到这里"}

        # 未知状态：只记下来，不动流程
        self.db.update_task(tid, author=author, author_locked=1, error=None,
                            author_note=f"已指定作者：{author}")
        return {"ok": True, "action": "deferred", "status": status, "author": author,
                "info": f"已记录作者「{author}」（当前状态：{word}）"}

    def _requeue(self, tid: int, author: str, info: str) -> dict:
        self.db.update_task(tid, author=author, author_locked=1, status="queued",
                            stage="已指定作者，等待处理", error=None, progress=0,
                            author_note=f"已指定作者：{author}")
        self._log(tid, f"人工指定作者：{author}（{info}）")
        return {"ok": True, "action": "queued", "status": "queued", "author": author,
                "info": info}

    def _reorg_done(self, tid: int, task: dict, author: str) -> dict:
        """已归档的任务改作者：搬目录，不重新解压、不重新下载。

        两种走法：
        - 目标作者目录下没有同名包 -> shutil.move（同盘 rename，瞬间完成）
        - 已有同名包 -> 合并（重名文件自动加 __1 后缀，绝不覆盖）
        失败一律回滚到原位置，任务状态回到 done，不留半搬状态。
        """
        strip = self.cfg.get("organize.author_strip_suffix", []) or []
        if not str(task.get("target_path") or "").strip():
            return self._requeue(tid, author, "这个任务没有记录归档路径，已按新作者重新排队")

        old = self._container_path(task.get("target_path"))
        if not old.exists():
            return self._requeue(tid, author,
                                 f"原归档位置不在了（{old}），已按「{author}」重新排队处理")

        author_dir, how, hint = self._author_dir(author)
        dest = author_dir / old.name

        if dest == old:
            self.db.update_task(tid, author=author, author_locked=1,
                                author_note=f"人工指定（{how}）" + (f"：{hint}" if hint else ""))
            return {"ok": True, "action": "unchanged", "status": "done", "author": author,
                    "target_path": str(old),
                    "info": f"已经归档在「{author}」下，不用改"}

        # 乐观锁：只有状态还是 done 才动手，避免和别的归档/删除操作打架
        if not self.db.update_task_if(
                tid, ("done",), status="organizing", stage="重新归档", author=author,
                author_locked=1, reorg_from=str(old), reorg_at=time.time(), error=None):
            return {"ok": False, "action": "busy", "status": "",
                    "info": "任务状态刚被别的操作改了，请刷新页面后重试"}

        note = ""
        try:
            author_dir.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                organize.merge_move(old, dest)
                note = "内容合并到已有目录"
            else:
                shutil.move(str(old), str(dest))
                note = "已移动到新作者目录"
        except OSError as e:
            # 回滚：把搬走的东西送回原位，别让用户在两个地方都找不到
            rolled = ""
            try:
                if dest.exists() and not old.exists():
                    old.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(dest), str(old))
                    rolled = "，已回滚到原位置"
            except OSError as e2:  # noqa: BLE001
                rolled = f"，回滚失败（{e2}），文件现在在 {dest}"
            msg = self._perm_hint(dest, e)
            self.db.update_task(tid, status="done", stage="重新归档失败",
                                error=f"{type(e).__name__}: {e}"[:800], author_note=msg)
            self._log(tid, f"重新归档失败：{e}{rolled}")
            self.notify(tid, f"❌ 任务 #{tid} 重新归档失败\n{dest}\n{rolled}")
            return {"ok": False, "action": "error", "status": "done",
                    "info": f"移动失败：{e}{rolled}"}

        self._log(tid, f"重新归档：{task.get('target_path')} -> {dest}（{note}，{how}）")
        self.db.update_task(tid, status="done", target_path=str(dest), author=author,
                            stage="完成", progress=100, error=None,
                            author_note=f"人工指定（{how}）{note}"
                                        + (f"；{hint}" if hint else ""))
        self.notify(tid, f"✅ 任务 #{tid} 已改归档到「{author}」\n位置：{dest}")
        return {"ok": True, "action": "reorganized", "status": "done", "author": author,
                "target_path": str(dest),
                "info": f"已归档到「{author}」：{dest}" + (f"（{hint}）" if hint else "")}

    def _archive_from_extract(self, tid: int, task: dict, author: str) -> dict:
        """有解压内容时直接重新归档（不下载、不解压）。"""
        cfg = self.cfg
        outdir = Path((task.get("extract_dir") or "").strip())
        file_name = task.get("file_name") or ""
        # 压缩包用 stem（去掉扩展名）；链接抓取的标题原样用，否则 "NO.001" 会被当后缀切掉
        pack = file_name if (task.get("source") or "") == "link" else Path(file_name).stem
        pack = pack or outdir.name

        if not self.db.update_task_if(
                tid, tuple(self.RETRYABLE), status="organizing", stage="人工归档",
                author=author, author_locked=1, error=None):
            return {"ok": False, "action": "busy", "status": "",
                    "info": "任务状态刚被别的操作改了，请刷新后重试"}

        author_dir, how, hint = self._author_dir(author)
        dest, note, is_error = self._place(outdir, author_dir, pack, file_name)
        if dest is None:
            self.db.update_task(tid, status="failed" if is_error else "skipped",
                                error=note[:800] if is_error else None,
                                author_note=note,
                                stage="归档失败" if is_error else "跳过")
            return {"ok": False, "action": "error",
                    "status": "failed" if is_error else "skipped", "info": note}

        self._log(tid, f"人工归档：{author} -> {dest}（{how}）")
        self.db.update_task(tid, status="done", target_path=str(dest), author=author,
                            stage="完成", progress=100, error=None,
                            author_note=f"人工指定（{how}）{note}")
        shutil.rmtree(Path(cfg.work_dir) / f"task_{tid}", ignore_errors=True)
        self.notify(tid, f"✅ 任务 #{tid} 已人工归档\n作者：{author}\n位置：{dest}")
        return {"ok": True, "action": "archived", "status": "done", "author": author,
                "target_path": str(dest),
                "info": f"已归档到「{author}」：{dest}"}

    def reassign(self, tid: int, author: str, create_new: bool = True) -> tuple[bool, str]:
        """旧接口（TG 命令仍在用），内部走 apply_author。"""
        res = self.apply_author(tid, author)
        return bool(res.get("ok")), str(res.get("info") or "")
