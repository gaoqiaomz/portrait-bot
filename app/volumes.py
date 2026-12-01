"""分卷压缩包：识别分卷、暂存、等齐后再交给流水线。

设计取舍：不猜“一共几卷”（服务器不告诉你），而是
1) 分卷成员先收进同一个暂存目录；
2) 目录静置 settle_seconds 秒没有新卷到达，就尝试处理；
3) 解压报“缺卷”就退回等待，settle 秒后再试，直到 timeout_minutes 超时。
"""
from __future__ import annotations

import hashlib
import re
import shutil
import time
from pathlib import Path

PAT_PART = re.compile(r"^(?P<base>.+?)\.part(?P<idx>\d{1,3})\.(?P<ext>rar|zip|7z)$", re.I)
PAT_R = re.compile(r"^(?P<base>.+?)\.r(?P<idx>\d{2,3})$", re.I)
PAT_Z = re.compile(r"^(?P<base>.+?)\.z(?P<idx>\d{2,3})$", re.I)
PAT_NNN = re.compile(r"^(?P<base>.+?)\.(?P<idx>\d{3})$")
# 本程序下载时给文件加的任务前缀：tg24_xxx.z01
PAT_TG = re.compile(r"^tg\d+_", re.I)


def canonical_name(name: str) -> str:
    """去掉下载时加的 tg<任务号>_ 前缀，回到 Telegram 上的原始文件名。

    必须去掉：同一组分卷往往从 #24、#25 两条消息分别发来，前缀不同，
    解压器按「同名」去找 z01/r00 就永远找不到——2.4G 的包会一直卡在暂存目录里。
    """
    return PAT_TG.sub("", name or "")

# 明确在说“还缺别的卷”
STRONG_VOLUME_MARKERS = (
    "next volume",
    "cannot find volume",
    "can not find volume",
    "missing volume",
    "start extraction from a previous volume",
    "is required to extract",
)
# 含糊的截断提示：可能是缺卷，也可能只是文件没下完
WEAK_VOLUME_MARKERS = (
    "unexpected end of archive",
    "unexpected end of data",
)


def looks_like_missing_volume(output: str, name: str | None = None) -> bool:
    """判断是不是“缺分卷”。

    只有当输出明确提到缺卷、或者文件名本身就是分卷时才算。
    单文件报 "Unexpected end of archive" 更可能是下载残缺，不能当成缺卷去等 30 分钟。
    """
    low = (output or "").lower()
    if any(m in low for m in STRONG_VOLUME_MARKERS):
        return True
    if any(m in low for m in WEAK_VOLUME_MARKERS):
        return bool(name) and parse(name)["split"]
    return False


def parse(name: str) -> dict:
    """返回 {key, idx, split}。key 是同一组分卷共用的标识。

    key 一律基于去掉 tg<id>_ 前缀后的原始文件名，这样不同消息发来的同组分卷
    才会被认成一组。
    """
    n = canonical_name(name)
    m = PAT_PART.match(n)
    if m:
        return {"key": f"{m.group('base')}.{m.group('ext').lower()}",
                "idx": int(m.group("idx")), "split": True}
    m = PAT_R.match(n)
    if m:
        return {"key": f"{m.group('base')}.rar", "idx": int(m.group("idx")) + 1, "split": True}
    m = PAT_Z.match(n)
    if m:
        return {"key": f"{m.group('base')}.zip", "idx": int(m.group("idx")) + 1, "split": True}
    m = PAT_NNN.match(n)
    if m:
        return {"key": m.group("base"), "idx": int(m.group("idx")), "split": True}
    return {"key": n, "idx": 0, "split": False}


def order_key(p: Path) -> tuple[int, int]:
    """统一的 1 起卷序号：首卷一定是 1，便于检查连续性。"""
    n = p.name
    m = PAT_PART.match(n)
    if m:
        return (0, int(m.group("idx")))
    low = n.lower()
    if low.endswith((".rar", ".zip", ".7z")):
        return (0, 1)
    m = PAT_R.match(n)      # X.r00 是第 2 卷
    if m:
        return (0, int(m.group("idx")) + 2)
    m = PAT_Z.match(n)      # X.z01 是第 2 卷
    if m:
        return (0, int(m.group("idx")) + 1)
    m = PAT_NNN.match(n)    # X.001 是第 1 卷
    if m:
        return (0, int(m.group("idx")))
    return (1, 0)


def first_volume(files: list[Path]) -> Path | None:
    """交给解压器的那个文件。

    zip 分卷（.z01/.z02/.zip）要用 **.zip** 作为入口，解压器会自己去找前面的 z 卷；
    其他情况（rar/7z 分卷）用编号最小的那卷。
    """
    cands = [p for p in files if p.is_file()]
    if not cands:
        return None
    if zip_parts(cands):
        mains = zip_mains(cands)
        return mains[0] if len(mains) == 1 else None
    return sorted(cands, key=order_key)[0]


def volume_seqs(files: list[Path]) -> list[int]:
    return sorted(order_key(p)[1] for p in files if p.is_file())


def zip_parts(files: list[Path]) -> list[Path]:
    return [p for p in files if p.is_file() and PAT_Z.match(p.name)]


def zip_mains(files: list[Path]) -> list[Path]:
    return [p for p in files
            if p.is_file() and not PAT_Z.match(p.name) and p.name.lower().endswith(".zip")]


def layout(files: list[Path]) -> dict:
    """判断一组文件是否构成完整分卷。

    `X.z01 + X.z02 + X.zip` 是 WinRAR/7z 的 zip 分卷：
    **.z01 是第 1 卷，.zip 是最后一卷**（解压入口也是 .zip）。
    所以不能像 rar 那样把 .zip 当第 1 卷，否则第 2 个分卷一到就"看起来齐了"。
    """
    files = [p for p in files if p.is_file()]
    if not files:
        return {"kind": "none", "nums": [], "has_last": False, "mains": [],
                "ok": False, "note": "还没有文件"}
    zs = zip_parts(files)
    if zs:
        nums = sorted(int(PAT_Z.match(p.name).group("idx")) for p in zs)
        mains = zip_mains(files)
        contiguous = nums == list(range(1, len(nums) + 1))
        ok = contiguous and len(mains) == 1
        if not contiguous:
            note = f"z 卷编号不连续（{nums[:8]}）"
        elif not mains:
            note = "缺末卷 .zip"
        elif len(mains) > 1:
            note = f"有 {len(mains)} 个同名 .zip，无法判断哪个是末卷"
        else:
            note = ""
        return {"kind": "zip", "nums": nums, "has_last": len(mains) == 1,
                "mains": [p.name for p in mains], "ok": ok, "note": note}

    seqs = sorted(order_key(p)[1] for p in files)
    ok = bool(seqs) and seqs[0] == 1 and seqs == list(range(1, len(seqs) + 1))
    return {"kind": "num", "nums": seqs, "has_last": True, "mains": [],
            "ok": ok, "note": "" if ok else f"卷号不连续（{seqs[:8]}）"}


def is_contiguous(files: list[Path]) -> bool:
    """卷是否齐全：zip 分卷看 z 卷连续 + 恰好一个 .zip；其他看 1..N 连续。"""
    return layout(files)["ok"]


def repair_names(d: Path) -> list[str]:
    """把暂存目录里带 tg<id>_ 前缀的文件改名回原始文件名。

    老版本会把这个前缀连同文件一起搬进暂存目录，导致同一组的两卷前缀不同、
    解压器找不到同名 z01/r00。每次巡检顺手修正，已经卡住的老组也能自救。
    返回改动说明（用于日志）。
    """
    changed: list[str] = []
    try:
        items = sorted(p for p in d.iterdir() if p.is_file())
    except OSError:
        return changed
    for p in items:
        want = canonical_name(p.name)
        if want == p.name:
            continue
        dest = d / want
        try:
            if dest.exists():
                if dest.stat().st_size == p.stat().st_size:
                    p.unlink()          # 同一个文件重复落盘，删掉多出来的那份
                    changed.append(f"{p.name}（重复，已删除）")
                    continue
                dest = d / f"{p.stem}__{int(time.time())}{p.suffix}"
            p.rename(dest)
            changed.append(f"{p.name} -> {dest.name}")
        except OSError as e:
            changed.append(f"{p.name} 改名失败：{e}")
    return changed


class VolumeManager:
    def __init__(self, db, cfg, enqueue=None):
        self.db = db
        self.cfg = cfg
        self.enabled = bool(cfg.get("volumes.enabled", True))
        self.settle = int(cfg.get("volumes.settle_seconds", 90))
        self.timeout = int(cfg.get("volumes.timeout_minutes", 30)) * 60
        self.staging = Path(cfg.get("volumes.staging_dir", "/data/incoming/_groups"))
        self.enqueue = enqueue or (lambda _tid: None)

    # ---------- 目录 ----------
    def dir_for(self, key: str) -> Path:
        h = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
        d = self.staging / h
        d.mkdir(parents=True, exist_ok=True)
        return d

    # ---------- 收卷 ----------
    def attach(self, src: Path, name: str | None = None,
               chat_id: int | None = None, message_id: int | None = None) -> tuple[int, str]:
        """把一卷放进暂存组，返回 (组任务ID, 动作)。

        动作：new=新建组 / add=并进已有组 / duplicate=同一个文件重复发送 /
              standalone=同名但内容不同，不能并组（调用方按普通任务处理）
        """
        name = canonical_name(name or src.name)
        stored = canonical_name(src.name) or name   # 落盘用原始文件名，别带 tg<id>_ 前缀
        info = parse(name)
        key = info["key"]
        d = self.dir_for(key)
        size = src.stat().st_size if src.exists() else 0

        # 同名文件要先分辨是"同一个文件重发"还是"另一个同名文件"。
        # 后者并进来会让卷号重复（比如两个 .zip 都算末卷），整组永远凑不齐。
        same_name = [p for p in d.iterdir() if p.is_file() and p.name == stored] \
            if d.exists() else []
        if same_name:
            if any(p.stat().st_size == size for p in same_name):
                task = self.db.active_group_task(key)
                return (int(task["id"]) if task else 0), "duplicate"
            return 0, "standalone"

        dest = d / stored
        if src.exists() and src.resolve() != dest.resolve():
            shutil.move(str(src), str(dest))

        now = time.time()
        task = self.db.active_group_task(key)
        created = False
        parts = len([p for p in d.iterdir() if p.is_file()])
        action = "add" if task else "new"
        if task:
            tid = int(task["id"])
            patch = {"vol_parts": parts, "vol_deadline": now + self.timeout}
            if chat_id and not task.get("chat_id"):
                patch["chat_id"] = chat_id
            self.db.update_task(tid, **patch)
            self.db.log(tid, f"收到新卷：{name}（当前 {parts} 卷）")
        else:
            tid = self.db.create_task(
                source="tg-group", file_name=key, status="collecting",
                stage="等待其余分卷", group_key=key, group_dir=str(d),
                vol_parts=parts, vol_deadline=now + self.timeout, file_size=size,
                chat_id=chat_id, message_id=message_id,
            )
            self.db.log(tid, f"新建分卷组 {key}，收到：{name}（当前 {parts} 卷）")
        return tid, action

    def adopt(self, tid: int) -> bool:
        """解压发现缺卷：把已下好的包纳入暂存组，等其余卷。"""
        task = self.db.get_task(tid)
        if not task:
            return False
        local = task.get("local_path")
        src = Path(local) if local else None
        name = canonical_name(task.get("file_name") or (src.name if src else ""))
        info = parse(name)
        key = info["key"]

        existing = self.db.active_group_task(key)
        if existing and int(existing["id"]) != tid:
            # 已经有同组分卷任务在等：并进去，别开第二个组
            gid = int(existing["id"])
            gdir = Path(existing.get("group_dir") or self.dir_for(key))
            gdir.mkdir(parents=True, exist_ok=True)
            if src and src.exists():
                dest = gdir / canonical_name(src.name)
                if dest.exists() and dest.stat().st_size != src.stat().st_size:
                    dest = gdir / f"{dest.stem}__{int(time.time())}{dest.suffix}"
                if dest.exists():
                    dest.unlink(missing_ok=True)
                shutil.move(str(src), str(dest))
            files = [p for p in gdir.iterdir() if p.is_file()]
            self.db.update_task(gid, vol_parts=len(files), vol_deadline=time.time() + self.timeout)
            self.db.update_task(tid, status="merged", stage="已并入分卷组", target_path=f"#{gid}")
            self.db.log(gid, f"并入 {name}（当前 {len(files)} 卷）")
            return True

        d = self.dir_for(key)

        if src and src.exists() and src.parent.resolve() != d.resolve():
            dest = d / canonical_name(src.name)
            if dest.exists() and dest.stat().st_size != src.stat().st_size:
                dest = d / f"{dest.stem}__{int(time.time())}{dest.suffix}"
            shutil.move(str(src), str(dest))
        repair_names(d)

        files = [p for p in d.iterdir() if p.is_file()]
        now = time.time()
        old_deadline = float(task.get("vol_deadline") or 0)
        deadline = old_deadline or (now + self.timeout)
        self.db.update_task(
            tid, status="waiting_volumes", stage="等待其余分卷",
            group_key=key, group_dir=str(d), vol_parts=len(files),
            local_path=str(first_volume(files)) if files else None,
            vol_deadline=deadline,
        )
        self.db.log(tid, f"缺分卷，转入等待（{len(files)} 卷在暂存目录，{self.timeout // 60} 分钟内到齐可继续）")
        return True

    # ---------- 巡检 ----------
    def tick(self) -> list[int]:
        """返回本轮应该丢进队列的任务 id。"""
        if not self.enabled:
            return []
        now = time.time()
        ready: list[int] = []
        rows = self.db.query(
            "SELECT * FROM tasks WHERE status IN ('collecting','waiting_volumes') ORDER BY id"
        )
        for t in rows:
            tid = int(t["id"])
            d = Path(t.get("group_dir") or "")
            if not t.get("group_dir") or not d.exists():
                self.db.update_task(tid, status="failed", error="分卷暂存目录不见了")
                continue

            # 老版本把下载前缀一起搬进来了：先改回原始名，否则 z01/zip 前缀不同，
            # 解压器找不到同名的分卷，这一组永远凑不齐。
            for line in repair_names(d):
                self.db.log(tid, f"修正分卷文件名：{line}")

            files = [p for p in d.iterdir() if p.is_file()]
            if not files:
                self.db.update_task(tid, status="failed", error="分卷暂存目录为空")
                continue

            # 分卷组是靠「卷号连续」判断的，必须用最后一卷到达时间算静置
            newest = max(p.stat().st_mtime for p in files)
            deadline = float(t.get("vol_deadline") or 0)
            if deadline and now > deadline:
                self.db.log(tid, f"超过 {self.timeout // 60} 分钟仍未集齐，放弃")
                self.db.update_task(
                    tid, status="failed", stage="分卷超时",
                    error=f"分卷不齐（{len(files)} 卷），超过 {self.timeout // 60} 分钟未收到其余卷",
                )
                continue

            if now - newest < self.settle:
                continue  # 还有卷在路上，先等
            retry_gap = max(5, self.settle)
            if t["status"] == "waiting_volumes" and now - float(t.get("updated_at") or 0) < retry_gap:
                continue  # 刚试过一次，等下一个窗口

            lay = layout(files)
            if not lay["ok"]:
                self.db.update_task(tid, stage=f"等待补卷：{lay['note']}（当前 {len(files)} 个文件）")
                continue
            first = first_volume(files)
            if not first:
                self.db.update_task(tid, stage="分卷已齐但找不到入口文件")
                continue
            self.db.update_task(
                tid, status="queued", local_path=str(first),
                stage=f"分卷已齐（{len(files)} 卷），开始处理", progress=0,
            )
            ready.append(tid)
        return ready

    # ---------- 遗留分卷组收编 ----------
    ACTIVE = ("collecting", "waiting_volumes", "queued", "downloading",
              "extracting", "organizing")

    def adopt_orphans(self) -> list[int]:
        """把暂存目录里「没有活任务」的分卷组重新挂上任务。

        容器重启、任务失败、老版本把组写死之后再也没人处理，文件就一直躺在
        /data/incoming/_groups 里不动。启动时收编一遍，避免「发过了却没归档」。
        """
        if not self.enabled or not self.staging.exists():
            return []
        out: list[int] = []
        for d in sorted(self.staging.iterdir()):
            if not d.is_dir():
                continue
            try:
                files = [p for p in d.iterdir() if p.is_file()]
            except OSError:
                continue
            if not files:
                shutil.rmtree(d, ignore_errors=True)   # 空壳目录，清掉
                continue
            repair_names(d)
            files = [p for p in d.iterdir() if p.is_file()]
            if not files:
                continue
            key = parse(files[0].name)["key"]

            marks = ",".join("?" * len(self.ACTIVE))
            alive = self.db.one(
                f"SELECT * FROM tasks WHERE group_dir=? AND status IN ({marks}) "
                f"ORDER BY id DESC LIMIT 1", (str(d), *self.ACTIVE))
            if alive:
                continue                            # 有任务在跑，别插手

            entry = first_volume(files)
            deadline = time.time() + self.timeout
            old = self.db.one(
                "SELECT * FROM tasks WHERE group_key=? AND status!='done' "
                "ORDER BY id DESC LIMIT 1", (key,))
            if old and old.get("status") == "failed" and layout(files)["ok"]:
                text = f"{old.get('stage') or ''}\n{old.get('error') or ''}"
                if "分卷" not in text and not looks_like_missing_volume(text, key):
                    # 卷是齐的，上次失败跟分卷无关（密码错/包损坏）：重试没意义，
                    # 留给用户在 WebUI 修好密码后点「重新处理」
                    continue
            if old:
                tid = int(old["id"])
                self.db.update_task(
                    tid, status="waiting_volumes", stage="重启收编分卷组", error=None,
                    group_key=key, group_dir=str(d), vol_parts=len(files),
                    vol_deadline=deadline, local_path=str(entry) if entry else None,
                )
                self.db.log(tid, f"重启收编：暂存目录里还有 {len(files)} 卷，重新检查是否齐全")
            else:
                tid = self.db.create_task(
                    source="tg-group", file_name=key, status="waiting_volumes",
                    stage="重启收编分卷组", group_key=key, group_dir=str(d),
                    vol_parts=len(files), vol_deadline=deadline,
                    local_path=str(entry) if entry else None,
                )
                self.db.log(tid, f"重启收编新分卷组 {key}（{len(files)} 卷）")
            out.append(tid)
        return out
