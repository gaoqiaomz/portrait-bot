"""Telegram 侧：用 bot token 走 MTProto（可走代理、无 20MB 下载限制）。"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path

from telethon import TelegramClient, events
from telethon.errors import FloodWaitError

from . import extract, linkgrab, organize, tgdl, volumes
from .config import parse_proxy
from .worker import human_size

HELP = (
    "把压缩包（zip/rar/7z）作为文件发给我，我会：\n"
    "1. 通过代理下载\n"
    "2. 用密码本自动解密解压\n"
    "3. 按作者归档到图库\n\n"
    "命令：\n"
    "/list  最近任务\n"
    "/status <id>  任务详情\n"
    "/retry <id>  重跑\n"
    "/author <id> <作者名>  人工指定作者并归档\n"
    "/id  查看自己的 ID（用于白名单）\n"
    "/grab <链接>  抓取「标题+图片」的贴子链接并归档\n"
    "也可以直接发单个图片/文件，我会按作者直接放入对应目录；\n"
    "直接发一个贴子链接（消息里基本只有链接）我会自动抓取标题和图片。"
)


def sanitize_file_name(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name).strip()
    return name[:180] or "file.bin"


def _probe_writable(d: Path, tid: int) -> None:
    """在下载目录里真写一次。权限问题要在这里就报清楚，别等下到一半才 errno 13。"""
    probe = d / f".wprobe_{tid}"
    probe.write_bytes(b"")
    probe.unlink()


def _writable_dest(dest: Path, log=None) -> Path:
    """目标文件已存在且不是自己的（root 留下的残包），换个名字写，别让整个任务失败。"""
    say = log or (lambda _m: None)
    if not dest.exists():
        return dest
    try:
        dest.unlink()
        say(f"清掉了上次留下的残包：{dest.name}")
        return dest
    except OSError:
        pass
    for i in range(2, 50):
        alt = dest.with_name(f"{dest.stem}.retry{i}{dest.suffix}")
        if not alt.exists():
            say(f"{dest.name} 属主不是本进程且删不掉，改用 {alt.name} 下载")
            return alt
    return dest


# 防重启循环的标记。放容器内的临时目录而不是任务库：任务库只读时恰恰写不了，
# 而 docker restart 会保留容器文件系统，这个文件能活过一次重启（重建容器则清零）。
SELF_RESTART_MARK = Path(tempfile.gettempdir()) / "portrait_bot_self_restart"


def _dir_owner(d: Path) -> tuple[int | None, int | None]:
    try:
        st = d.stat()
        return st.st_uid, st.st_gid
    except OSError:
        return None, None


def _should_self_restart(cfg, busy: int, last_at: float, now: float) -> tuple[bool, str]:
    """目录/数据库对容器进程不可写了，要不要自己退出让 docker 把容器拉起来。

    这件事进程自己修不了：不是属主就没法 chown。但容器一重启，entrypoint 会以 root
    把 /data、/config 的属主改回 PUID —— 所以「重启」本身就是完整的修复。
    两个前提：现在没有正在跑的任务（半截下载/解压会白做），且半小时内没重启过
    （否则修不好就变成无限重启）。
    """
    if not cfg.get("paths.self_fix_restart", True):
        return False, "已关闭自动重启（paths.self_fix_restart=false）"
    if busy:
        return False, f"有 {busy} 个任务在跑，等它们结束再自动重启"
    if last_at and now - last_at < 1800:
        return False, "半小时内已经自动重启过一次，问题没解决，不再重启"
    return True, ""


class TG:
    def __init__(self, cfg, db, pipeline, vm=None):
        self.cfg = cfg
        self.db = db
        self.pipeline = pipeline
        self.vm = vm
        self.client: TelegramClient | None = None
        self.queue: asyncio.Queue = asyncio.Queue()
        self._messages: dict[int, object] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    # ---------- 生命周期 ----------
    async def start(self) -> None:
        cfg = self.cfg
        token = cfg.get("tg.bot_token", "")
        api_id = int(cfg.get("tg.api_id", 0) or 0)
        api_hash = cfg.get("tg.api_hash", "")
        missing = [
            name for name, val in (
                ("TG_BOT_TOKEN", token), ("TG_API_ID", api_id), ("TG_API_HASH", api_hash),
            ) if not val
        ]
        if missing:
            raise SystemExit(
                "缺少 " + " / ".join(missing) + "，请检查 .env。\n"
                "  TG_BOT_TOKEN：Telegram 找 @BotFather 获取\n"
                "  TG_API_ID / TG_API_HASH：https://my.telegram.org -> API development tools"
            )

        self._loop = asyncio.get_running_loop()
        self.client = TelegramClient(
            str(cfg.get("tg.session_path", "/data/session/portrait-bot")),
            api_id,
            api_hash,
            proxy=parse_proxy(cfg.get("tg.proxy", "")),
            connection_retries=None,
            retry_delay=3,
            request_retries=5,
            timeout=40,
            device_model="portrait-bot",
            system_version="docker",
            app_version="1.0",
        )
        await self.client.start(bot_token=token)
        me = await self.client.get_me()
        print(f"[tg] 已登录 bot @{getattr(me, 'username', '?')} (id={me.id})", flush=True)
        if cfg.get("tg.proxy"):
            print(f"[tg] 代理：{cfg.get('tg.proxy')}", flush=True)

        self.client.add_event_handler(self._on_message, events.NewMessage(incoming=True))
        asyncio.create_task(self._worker(), name="task-worker")

    async def run_forever(self) -> None:
        assert self.client
        await self.client.run_until_disconnected()

    async def stop(self) -> None:
        if self.client:
            await self.client.disconnect()

    # ---------- 环境自愈 ----------
    def env_restart(self, why: str) -> None:
        """目录或任务库对容器进程不可写了（NAS 把属主改成了别的用户）。

        进程自己改不回来；容器重启时 entrypoint 会修正属主，所以空闲时退出让
        docker 重新拉起。忙的时候、或刚重启过，就只打日志不动。
        """
        try:
            # 库只读时查询仍然能跑（读是允许的）；连查询都挂了就当作没有在跑的任务
            row = self.db.one(
                "SELECT COUNT(*) c FROM tasks WHERE status IN "
                "('downloading','extracting','organizing')") or {}
            busy = int(row.get("c") or 0)
        except Exception as e:  # noqa: BLE001
            print(f"[tg] 任务库连查询都失败（{e}）", flush=True)
            busy = 0
        try:
            last = SELF_RESTART_MARK.stat().st_mtime if SELF_RESTART_MARK.exists() else 0
        except OSError:
            last = 0
        ok, why_not = _should_self_restart(self.cfg, busy, last, time.time())
        if ok:
            try:  # 先落标记再重启：写不进去就不重启，避免循环
                SELF_RESTART_MARK.write_text(str(time.time()))
            except OSError as e:
                print(f"[tg] 标记写不进去（{e}），不自动重启", flush=True)
                return
        if not ok:
            print(f"[tg] {why}；暂不自动重启：{why_not}", flush=True)
            return
        print(f"[tg] {why}；当前空闲，3 秒后退出让 docker 重启容器（entrypoint 会修正属主）",
              flush=True)

        def _bye():
            print("[tg] 退出进程，等待 docker 重新拉起", flush=True)
            os._exit(1)

        try:
            asyncio.get_running_loop().call_later(3, _bye)
        except RuntimeError:
            threading.Timer(3, _bye).start()

    # ---------- 线程安全通知 ----------
    def notify(self, tid: int, text: str) -> None:
        task = self.db.get_task(tid)
        if not task or not task.get("chat_id"):
            return
        if self._loop is None:
            return
        asyncio.run_coroutine_threadsafe(
            self._send(int(task["chat_id"]), text), self._loop
        )

    async def _send(self, chat_id: int, text: str) -> None:
        if not self.client:
            return
        try:
            await self.client.send_message(chat_id, text[:3900])
        except FloodWaitError as e:
            await asyncio.sleep(min(e.seconds, 30))
        except Exception as e:  # noqa: BLE001
            print(f"[tg] 发送消息失败: {e}", flush=True)

    # ---------- 收消息 ----------
    def _allowed(self, uid: int | None) -> bool:
        allow = self.cfg.get("tg.allowed_user_ids", []) or []
        if not allow:
            return True
        return uid in allow

    async def _on_message(self, event) -> None:
        msg = event.message
        if msg is None or getattr(msg, "out", False):
            return
        try:
            sender = await event.get_sender()
        except Exception:  # noqa: BLE001
            sender = None
        uid = getattr(sender, "id", None)

        text = (msg.text or "").strip()
        if text.startswith("/"):
            await self._command(msg, text, uid)
            return

        if not self._allowed(uid):
            await self._send(msg.chat_id, f"未授权的账号（你的 ID：{uid}）")
            return

        if msg.document is None:
            url = linkgrab.extract_url(text)
            if url and self.cfg.get("linkgrab.enabled", True):
                await self._accept_link(msg, url)
                return
            await self._send(msg.chat_id,
                             "请把压缩包当作“文件”发送；也可以直接发一个「标题+图片」的贴子链接，"
                             "我会抓标题和图片后归档。用法见 /help")
            return

        await self._accept(msg)

    async def _command(self, msg, text: str, uid: int | None) -> None:
        parts = text.split()
        cmd = parts[0].split("@")[0].lower()
        chat_id = msg.chat_id

        if cmd in ("/start", "/help"):
            await self._send(chat_id, HELP)
            return
        if cmd == "/id":
            await self._send(chat_id, f"chat_id={chat_id}\nuser_id={uid}")
            return
        if cmd == "/grab":
            if len(parts) < 2:
                await self._send(chat_id, "用法：/grab <链接>")
                return
            url = linkgrab.extract_url(parts[1]) or ""
            if not url:
                await self._send(chat_id, f"这不是一个 http(s) 链接：{parts[1][:80]}")
                return
            await self._accept_link(msg, url)
            return
        if not self._allowed(uid):
            await self._send(chat_id, f"未授权（你的 ID：{uid}），把该 ID 填进 TG_ALLOWED_USER_IDS")
            return

        if cmd == "/list":
            rows = self.db.list_tasks(10)
            if not rows:
                await self._send(chat_id, "暂无任务")
                return
            lines = [
                f"#{r['id']} [{r['status']}] {r['author'] or '-'} | {(r['file_name'] or '')[:40]}"
                for r in rows
            ]
            await self._send(chat_id, "\n".join(lines))
            return

        if cmd in ("/status", "/retry", "/author"):
            if len(parts) < 2 or not parts[1].lstrip("#").isdigit():
                await self._send(chat_id, f"用法：{cmd} <任务ID>")
                return
            tid = int(parts[1].lstrip("#"))
            task = self.db.get_task(tid)
            if not task:
                await self._send(chat_id, f"任务 #{tid} 不存在")
                return

            if cmd == "/status":
                await self._send(
                    chat_id,
                    f"#{tid} 状态：{task['status']} / {task.get('stage') or '-'}\n"
                    f"文件：{task['file_name']}\n作者：{task.get('author') or '-'}\n"
                    f"目标：{task.get('target_path') or '-'}\n"
                    f"备注：{task.get('author_note') or '-'}\n"
                    f"错误：{task.get('error') or '-'}",
                )
                return

            if cmd == "/retry":
                st = (task.get("status") or "").strip()
                if st in ("downloading", "extracting", "organizing"):
                    await self._send(chat_id, f"#{tid} 正在跑（{st}），等它结束再试")
                    return
                if st == "merged":
                    await self._send(chat_id, f"#{tid} 已并入别的任务，请到主任务上点重新处理")
                    return
                if not self.db.update_task_if(
                        tid, ("queued", "waiting", "waiting_volumes", "collecting",
                              "done", "failed", "skipped", "cancelled"),
                        status="queued", error=None, stage="重新排队", progress=0,
                        chat_id=chat_id):
                    await self._send(chat_id, f"#{tid} 状态刚被改了，刷新后重试")
                    return
                await self.queue.put(tid)
                await self._send(chat_id, f"#{tid} 已重新排队")
                return

            if cmd == "/author":
                if len(parts) < 3:
                    await self._send(chat_id, "用法：/author <任务ID> <作者名>\n"
                                              "任意状态都能用：已完成会改归档位置，在跑/排队会记下来")
                    return
                author = " ".join(parts[2:])
                res = await asyncio.to_thread(self.pipeline.apply_author, tid, author)
                if res.get("action") == "queued":
                    await self.queue.put(tid)
                await self._send(chat_id, ("✅ " if res.get("ok") else "❌ ")
                                 + str(res.get("info") or "")[:400])
                return

        await self._send(chat_id, "未知命令，/help 查看用法")

    # ---------- 接收文件 ----------
    async def _accept(self, msg) -> None:
        f = msg.file
        name = sanitize_file_name(f.name or f"file_{msg.id}.bin")
        size = int(f.size or 0)
        dedup_key = str(getattr(msg.document, "id", "") or "")
        if dedup_key and self.db.seen(dedup_key):
            await self._send(msg.chat_id, f"这个文件已经处理过，忽略：{name}")
            return

        tid = self.db.create_task(
            source="tg",
            chat_id=msg.chat_id,
            message_id=msg.id,
            file_name=name,
            file_size=size,
            status="queued",
            stage="排队中",
        )
        self._messages[tid] = msg
        if dedup_key:
            self.db.mark_seen(dedup_key)
        await self._send(
            msg.chat_id,
            f"已收到 #{tid}：{name}（{human_size(size)}），开始下载…",
        )
        await self.queue.put(tid)

    # ---------- 链接抓取 ----------
    async def _accept_link(self, msg, url: str) -> None:
        tid = self.db.create_task(
            source="link", chat_id=msg.chat_id, message_id=msg.id,
            file_name=url[:180], url=url, file_size=0,
            status="queued", stage="解析链接",
        )
        self.db.log(tid, f"收到链接：{url}")
        await self._send(msg.chat_id, f"已收到 #{tid}：{url[:120]}\n开始解析标题和图片…")
        await self.queue.put(tid)

    async def _process_link(self, tid: int) -> None:
        task = self.db.get_task(tid) or {}
        url = (task.get("url") or "").strip()
        if not url:
            self.db.update_task(tid, status="failed", stage="失败", error="任务里没有链接")
            return
        work = Path(self.cfg.work_dir) / f"task_{tid}"
        outdir = work / "extracted"
        self.db.update_task(tid, status="extracting", stage="抓取链接", progress=0)
        self.db.log(tid, f"开始抓取 {url}")
        res = await asyncio.to_thread(
            linkgrab.grab, url, outdir, self.cfg, lambda m: self.db.log(tid, m))
        if not res.ok:
            self.db.update_task(tid, status="failed", stage="抓取失败",
                                error=res.note[:800])
            self.db.log(tid, res.note)
            self.notify(tid, f"❌ 任务 #{tid} 抓取失败\n{res.note}")
            shutil.rmtree(work, ignore_errors=True)   # 没抓到就不留空目录
            return
        extra = []
        if res.failed:
            extra.append(f"{res.failed} 张下载失败")
        if res.skipped:
            extra.append(f"{res.skipped} 张跳过")
        stage = f"已抓 {len(res.saved)} 张图" + (f"（{'，'.join(extra)}）" if extra else "")
        self.db.update_task(tid, file_name=res.title[:180], stage=stage, progress=50)
        self.db.log(tid, f"标题：{res.title}；{stage}")
        # 传抓取出来的那个目录（里面就是图片），别传它的父目录：
        # 父目录下若还有别的遗留目录，place_pack 的 flatten 就不生效，会多套一层
        await asyncio.to_thread(self.pipeline.run_link, tid, res.dir or outdir, res.title)

    # ---------- 下载 + 流水线 ----------
    async def _worker(self) -> None:
        while True:
            tid = await self.queue.get()
            try:
                task = self.db.get_task(tid) or {}
                if (task.get("source") or "") == "link":
                    await self._process_link(tid)
                else:
                    await self._process(tid)
            except Exception as e:  # noqa: BLE001
                try:
                    self.db.update_task(tid, status="failed", stage="失败", error=str(e)[:800])
                    self.db.log(tid, f"处理失败：{e}")
                except Exception as de:  # noqa: BLE001
                    # 连任务库都写不进去：属主八成又被改了。以前这里会再抛一次，
                    # 把整个 worker 协程带死，之后所有任务都没人处理
                    print(f"[tg] 任务库写不进去（{de}），原异常：{e}", flush=True)
                    self.env_restart("任务库不可写")
                    continue
                try:
                    self.notify(tid, f"❌ 任务 #{tid} 失败：{e}")
                except Exception as ne:  # noqa: BLE001
                    print(f"[tg] 通知发不出：{ne}", flush=True)
                    self.env_restart("任务库不可写")
            finally:
                self.queue.task_done()

    # ---------- 下载 ----------
    async def _download_single(self, msg, dest: Path, tid: int) -> None:
        """单连接兜底（Telethon 原生 download_media）。"""
        state = {"t": 0.0, "p": -1}

        def cb(current: int, total: int) -> None:
            if not total:
                return
            pct = int(current * 100 / total)
            if pct != state["p"] and time.time() - state["t"] > 0.8:
                state["p"] = pct
                state["t"] = time.time()
                self.db.update_task(tid, progress=pct, stage="下载中（单连接）")

        await tgdl.download_single(self.client, msg, dest, on_progress=cb)

    async def _download(self, msg, dest: Path, tid: int) -> None:
        """多连接并行下载。失败会抛异常，由 _process 决定是否回退单连接。"""
        cfg = self.cfg
        total = int(getattr(getattr(msg, "file", None), "size", 0) or 0)
        workers = int(cfg.get("tg.download_workers", 4) or 4)
        chunk = max(32, int(cfg.get("tg.part_size_kb", 512) or 512)) * 1024

        if total <= 0 or workers <= 1:
            self.db.log(tid, "下载方式：单连接（文件大小未知或 workers=1）")
            await self._download_single(msg, dest, tid)
            return

        chunks, real_workers, stride = tgdl.plan(total, workers, chunk)
        chunk = stride // real_workers
        start = time.time()
        self.db.log(tid, f"下载方式：{real_workers} 连接并行 / 块 {chunk // 1024}KB / "
                         f"共 {chunks} 块 / 文件 {human_size(total)}")

        def on_progress(done: int, tot: int, n: int) -> None:
            pct = min(99, int(done * 100 / tot))
            speed = done / max(0.1, time.time() - start)
            self.db.update_task(tid, progress=pct,
                                stage=f"下载中 {human_size(speed)}/s ×{n}")

        await tgdl.download(self.client, msg, dest, total,
                            workers=real_workers, chunk=chunk, on_progress=on_progress)

    async def _process(self, tid: int) -> None:
        task = self.db.get_task(tid)
        if not task:
            return
        local_path = task.get("local_path")
        need_download = not (local_path and Path(local_path).exists())

        if need_download:
            msg = self._messages.get(tid)
            if msg is None and task.get("message_id"):
                try:
                    msg = await self.client.get_messages(task["chat_id"], ids=task["message_id"])
                except Exception:  # noqa: BLE001
                    msg = None
            if msg is None:
                self.db.update_task(tid, status="failed", error="原始消息已失效，请重新发送文件")
                self.notify(tid, f"❌ 任务 #{tid}：找不到原始消息，需要重新发一次")
                return

            dest = Path(self.cfg.incoming_dir) / f"tg{tid}_{task['file_name']}"
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                _probe_writable(dest.parent, tid)
            except OSError as e:
                uid, gid = os.getuid(), os.getgid()
                owner = _dir_owner(dest.parent)
                who = "" if owner == (None, None) else f"，目录属主是 uid={owner[0]} gid={owner[1]}"
                proj = str(self.cfg.get("paths.host_project_dir", "/volume1/docker/portrait-bot"))
                note = (f"下载目录不可写：{dest.parent}（{getattr(e, 'strerror', e)}）\n"
                        f"容器内进程 uid={uid} gid={gid}{who}。\n"
                        f"最省事的修法是重启容器 —— 启动时会自动把属主改回来：\n"
                        f"  docker restart portrait-bot\n"
                        f"或者在 NAS 的 root 终端执行：\n"
                        f"  chown -R {uid}:{gid} {proj}/data")
                # 走到这里时任务库多半也写不了了，每一步都得能单独失败
                for step in (
                    lambda: self.db.update_task(tid, status="failed", stage="下载目录不可写",
                                                error=note),
                    lambda: self.db.log(tid, note.replace("\n", " ")),
                    lambda: self.notify(tid, f"❌ 任务 #{tid} 下载目录不可写\n{note}"),
                ):
                    try:
                        step()
                    except Exception as pe:  # noqa: BLE001
                        print(f"[tg] 预检失败后连记录/通知都发不出：{pe}", flush=True)
                self.env_restart("下载目录不可写")
                return
            dest = _writable_dest(dest, log=lambda m: self.db.log(tid, m))
            self.db.update_task(tid, status="downloading", stage="下载中", progress=0)
            self.db.log(tid, "开始下载")
            t0 = time.time()
            try:
                await self._download(msg, dest, tid)
            except Exception as e:  # noqa: BLE001
                self.db.log(tid, f"并行下载出错，回退单连接：{e}")
                await self._download_single(msg, dest, tid)
            elapsed = max(0.1, time.time() - t0)
            if not dest.exists():
                self.db.update_task(tid, status="failed", stage="下载失败",
                                    error="下载失败：文件未落盘")
                self.notify(tid, f"❌ 任务 #{tid} 下载失败")
                return
            size_mb = dest.stat().st_size / 1024 / 1024
            self.db.log(tid, f"下载耗时 {elapsed:.1f}s，平均 {size_mb / elapsed:.2f} MB/s")
            actual = dest.stat().st_size
            self.db.update_task(tid, local_path=str(dest), file_size=actual, progress=100)
            self.db.log(tid, f"下载完成：{human_size(actual)}")

        # 分卷：非首卷，或已有同组分卷任务 -> 并入分卷组，不单独处理
        if await self._maybe_attach_volume(tid, task):
            return

        await asyncio.to_thread(self.pipeline.run, tid)

        if self.cfg.get("tg.clean_incoming", True):
            row = self.db.get_task(tid) or {}
            p = row.get("local_path")
            if p and Path(p).exists() and not self.cfg.get("extract.keep_archive", True):
                Path(p).unlink(missing_ok=True)

    # ---------- 分卷路由 ----------
    async def _maybe_attach_volume(self, tid: int, task: dict) -> bool:
        """是分卷就并进组，返回 True 表示本任务不再单独处理。"""
        if not (self.vm and self.vm.enabled):
            return False
        # 分卷组任务自己（group_key 有值）必须直接进流水线；
        # 否则「重新处理」时它会把自己当成新的一卷并进自己，永远不处理。
        if task.get("group_key") or task.get("group_dir"):
            return False
        if not extract.is_archive_name(task.get("file_name") or ""):
            return False
        info = volumes.parse(task["file_name"])
        if info["idx"] < 1 and not self.db.active_group_task(info["key"]):
            return False

        local = (self.db.get_task(tid) or {}).get("local_path")
        if not local or not Path(local).exists():
            self.db.update_task(tid, status="failed", error="分卷文件不在磁盘上")
            return True

        gtid, action = await asyncio.to_thread(
            self.vm.attach, Path(local), task["file_name"],
            task.get("chat_id"), task.get("message_id"),
        )

        if action == "standalone":
            # 同名但大小不同 = 另一个文件，并进组会让卷号重复、整组永远凑不齐
            self.db.log(tid, f"同名文件但与组里的另一个「{task['file_name']}」大小不同，"
                             f"不并入分卷组，按独立任务处理")
            return False
        if action == "duplicate":
            self.db.update_task(tid, status="merged",
                                stage=f"重复发送，已在分卷组 #{gtid}",
                                target_path=f"#{gtid}")
            self.db.log(tid, f"这个文件分卷组里已经有了（#{gtid}），忽略本次")
            return True

        gtask = self.db.get_task(gtid) or {}
        self.db.update_task(tid, status="merged", stage=f"已并入分卷组 #{gtid}",
                            target_path=f"#{gtid}")
        self.db.log(tid, f"并入分卷组任务 #{gtid}（当前 {gtask.get('vol_parts')} 卷）")
        await self._send(
            task.get("chat_id") or 0,
            f"已并入分卷组 #{gtid}，当前收到 {gtask.get('vol_parts') or 1} 卷。\n"
            f"全部发完后静置 {self.vm.settle} 秒会自动开始处理；"
            f"{self.vm.timeout // 60} 分钟内没凑齐会报错。",
        )
        return True

    # ---------- 文件夹监视（备用入口，SMB 丢文件也能处理）----------
    async def watch_incoming(self) -> None:
        seen: dict[str, float] = {}
        while True:
            await asyncio.sleep(5)
            d = Path(self.cfg.incoming_dir)
            if not d.exists():
                continue
            for p in sorted(d.iterdir()):
                if p.is_dir() or p.name.startswith(".") or re.match(r"^tg\d+_", p.name):
                    continue  # 隐藏文件 / 本程序下载的临时文件
                st = p.stat()
                if st.st_size == 0:
                    continue
                key = str(p)
                if key in seen and seen[key] >= st.st_mtime:
                    continue
                seen[key] = st.st_mtime
                tid = self.db.create_task(
                    source="watch", file_name=p.name, file_size=st.st_size,
                    local_path=str(p), status="queued", stage="外部文件", notify=0,
                )
                self.db.log(tid, "从监视目录接收")
                await self.queue.put(tid)
