"""解压模块：多格式 + 密码本 + GBK 文件名 + 嵌套包 + 进度。"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import volumes

SEVENZIP = shutil.which("7z") or shutil.which("7zz") or shutil.which("7za")
UNAR = shutil.which("unar")
UNRAR = shutil.which("unrar")
UNZIP = shutil.which("unzip")

PRIMARY_EXTS = {".zip", ".rar", ".7z", ".tar", ".tgz", ".gz", ".bz2", ".xz", ".iso"}
PART_EXTS = {".r00", ".r01", ".z01", ".z02", ".001"}
WRONG_PWD_MARKERS = (
    "wrong password",
    "incorrect password",
    "password is incorrect",
    "错误的口令",
    "data error",
    "crc failed",
    "cannot open encrypted",
    "can not open encrypted",
    "encrypted archive",
    "密码错误",
    "密码不正确",
)
# 这些不是密码问题，继续换密码也没用
FATAL_MARKERS = (
    "is not archive",
    "can not open the file as archive",
    "cannot open the file as archive",
    "unexpected end of data",
    "headers error",
    "end-of-central-directory",
    "not a zipfile",
    "bad archive",
)


@dataclass
class ExtractResult:
    ok: bool
    password: str | None
    note: str
    files: int = 0
    # 失败分类：wrong_password / no_passwords / corrupt / missing_volume / tool_error / not_found / unknown
    reason: str = ""
    tried: int = 0


def is_archive_name(name: str) -> bool:
    lower = name.lower()
    return any(lower.endswith(e) for e in PRIMARY_EXTS | PART_EXTS)


def main_volume(path: Path) -> Path:
    """多卷压缩包传入 .r00/.part2 时，换成第一个卷。"""
    name = path.name.lower()
    if name.endswith((".r00", ".z01", ".001")):
        base = path.with_suffix(".rar" if name.endswith(".r00") else (".zip" if name.endswith(".z01") else ""))
        if base.exists():
            return base
    m = re.search(r"\.part(\d+)\.rar$", name)
    if m and m.group(1) != "1":
        cand = path.with_name(name.replace(f".part{m.group(1)}.rar", ".part1.rar"))
        if cand.exists():
            return cand
    m = re.search(r"\.part(\d+)\.rar$", name)
    if m:
        return path
    if name.endswith(".r01"):
        cand = path.with_suffix(".rar")
        if cand.exists():
            return cand
    return path


def fingerprint(path: Path, chunk: int = 1024 * 1024) -> str:
    h = hashlib.sha1()
    h.update(str(path.stat().st_size).encode())
    with path.open("rb") as f:
        h.update(f.read(chunk))
    return h.hexdigest()


def _count_files(root: Path) -> int:
    n = 0
    for p in root.rglob("*"):
        if p.is_file():
            n += 1
    return n


def _reset_dir(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True, exist_ok=True)


def _run(cmd: list[str], on_progress: Callable[[int], None] | None = None,
         idle_timeout: float = 180.0) -> tuple[int, str]:
    """运行外部解压命令；超过 idle_timeout 秒没有任何输出就杀掉，防止卡在密码交互上。"""
    import threading
    import time

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            errors="replace",
        )
    except FileNotFoundError as e:
        return 127, str(e)

    lines: list[str] = []
    last = [time.time()]
    finished = threading.Event()

    def watchdog() -> None:
        while not finished.wait(1.0):
            if time.time() - last[0] > idle_timeout:
                try:
                    proc.kill()
                except OSError:
                    pass
                return

    threading.Thread(target=watchdog, daemon=True).start()
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.rstrip("\n")
            last[0] = time.time()
            if line:
                lines.append(line)
                if on_progress:
                    m = re.search(r"(\d{1,3})%", line)
                    if m:
                        try:
                            on_progress(min(100, int(m.group(1))))
                        except ValueError:
                            pass
        rc = proc.wait()
    finally:
        finished.set()
    return rc, "\n".join(lines[-300:])


def _is_wrong_password(output: str) -> bool:
    low = output.lower()
    return any(m in low for m in WRONG_PWD_MARKERS)


def _attempt_7z(archive: Path, outdir: Path, password: str | None,
                codepage: int, on_progress=None) -> tuple[bool, str]:
    if not SEVENZIP:
        return False, "7z 未安装"
    _reset_dir(outdir)
    args = [SEVENZIP, "x", "-y", "-bd", "-bsp1", "-bso1", "-bse1", f"-o{outdir}"]
    if password:
        args.append(f"-p{password}")
    use_cp = codepage and archive.suffix.lower() == ".zip"
    if use_cp:
        args.append(f"-mcp={codepage}")
    args.append(str(archive))
    rc, out = _run(args, on_progress)
    if rc != 0 and use_cp and ("unsupported" in out.lower() or "e_invalidarg" in out.lower()):
        # 老版本 7z 不支持 -mcp，去掉重试
        args = [a for a in args if not a.startswith("-mcp=")]
        rc, out = _run(args, on_progress)
    ok = rc == 0 and _count_files(outdir) > 0
    return ok, out


def _attempt_unar(archive: Path, outdir: Path, password: str | None) -> tuple[bool, str]:
    if not UNAR:
        return False, "unar 未安装"
    _reset_dir(outdir)
    args = [UNAR, "-q", "-f", "-D", "-o", str(outdir)]
    if password:
        args += ["-p", password]
    args.append(str(archive))
    rc, out = _run(args)
    ok = rc == 0 and _count_files(outdir) > 0
    return ok, out


def _attempt_unzip(archive: Path, outdir: Path, password: str | None, codepage: int) -> tuple[bool, str]:
    if not UNZIP or archive.suffix.lower() != ".zip":
        return False, "unzip 不可用"
    base = [UNZIP, "-qq", "-o", "-P", password or ""]
    variants: list[list[str]] = []
    if codepage:
        cp = "UTF-8" if codepage == 65001 else f"CP{codepage}"
        # -O 是 Debian/Ubuntu 的补丁选项，macOS 自带 unzip 不支持，失败再退回
        variants.append(base + ["-O", cp, str(archive), "-d", str(outdir)])
    variants.append(base + [str(archive), "-d", str(outdir)])

    last = ""
    for args in variants:
        _reset_dir(outdir)
        rc, out = _run(args)
        last = out
        if rc == 10:  # usage error -> 不支持该选项，换下一组
            continue
        return (rc == 0 and _count_files(outdir) > 0), out
    return False, last


def _bin(tool: str) -> str | None:
    return {"7z": SEVENZIP, "unar": UNAR, "unrar": UNRAR, "unzip": UNZIP}.get(tool)


def tool_chain(archive: Path) -> list[str]:
    """按可靠性排序。RAR 先上官方 unrar —— 新版 WinRAR 生成的 RAR5，
    p7zip 16.02 常解不动并误报「Wrong password」。"""
    if archive.suffix.lower() == ".rar":
        return ["unrar", "7z", "unar"]
    return ["7z", "unar", "unzip"]


def _attempt_unrar(archive: Path, outdir: Path, password: str | None) -> tuple[bool, str]:
    if not UNRAR or archive.suffix.lower() != ".rar":
        return False, "unrar 不可用"
    _reset_dir(outdir)
    args = [UNRAR, "x", "-y", "-idq"]
    if password:
        args.append(f"-p{password}")
    args += [str(archive), str(outdir) + os.sep]
    rc, out = _run(args)
    # unrar 退出码 0=成功 1=有警告但解出来了 3=CRC 错误 5=写错误 6=打不开
    ok = rc in (0, 1) and _count_files(outdir) > 0
    return ok, out


def run_tool(tool: str, archive: Path, outdir: Path, password: str | None,
             codepage: int, on_progress=None) -> tuple[bool, str]:
    if tool == "7z":
        return _attempt_7z(archive, outdir, password, codepage, on_progress)
    if tool == "unar":
        return _attempt_unar(archive, outdir, password)
    if tool == "unrar":
        return _attempt_unrar(archive, outdir, password)
    if tool == "unzip":
        return _attempt_unzip(archive, outdir, password, codepage)
    return False, f"未知工具 {tool}"


def join_zip_volumes(archive: Path, dest: Path, log: Callable[[str], None] | None = None
                     ) -> Path | None:
    """把 X.z01..X.zN + X.zip 按顺序拼成一个完整 zip。

    zip 分卷本质是「把同一个 zip 的字节切片存成多个文件」，按序 cat 就是标准 zip。
    合并后 7z / unar / unzip 都能解，不用赌解压器支不支持分卷、也不用管
    分卷文件名前缀是否一致。总大小等于原包，空间不够就不做。
    """
    say = log or (lambda _m: None)
    if archive.suffix.lower() != ".zip" or not archive.is_file():
        return None
    stem = archive.name[:-4]
    parts: list[Path] = []
    nums: list[int] = []
    for p in archive.parent.iterdir():
        m = re.match(rf"^{re.escape(stem)}\.z(\d{{1,3}})$", p.name, re.I)
        if m and p.is_file():
            parts.append(p)
            nums.append(int(m.group(1)))
    if not parts:
        return None
    nums.sort()
    if nums != list(range(1, len(nums) + 1)):
        say(f"分卷编号不连续（{nums[:8]}），不合并")
        return None

    order = [archive.parent / f"{stem}.z{i:02d}" for i in nums] + [archive]
    total = sum(p.stat().st_size for p in order)
    try:
        free = shutil.disk_usage(dest.parent).free
    except OSError:
        free = total
    if free < total * 1.05:
        say(f"剩余空间不足（需要 {total / 2**30:.1f}G，可用 {free / 2**30:.1f}G），不合并分卷")
        return None

    dest.parent.mkdir(parents=True, exist_ok=True)
    say(f"把 {len(nums)} 个 zip 分卷合并成单文件（{total / 2**30:.2f}G），合并后更稳妥")
    with dest.open("wb") as w:
        for p in order:
            with p.open("rb") as r:
                shutil.copyfileobj(r, w, 4 * 1024 * 1024)
    return dest


def _sweep(archive: Path, outdir: Path, candidates: list[str | None], usable: list[str],
           codepage: int, on_progress, say: Callable[[str], None],
           outs: list[str]) -> tuple[bool, str | None, int]:
    """跑一遍「工具 × 密码」，成功立刻返回。

    返回 (是否成功, 命中的密码, 认定包坏了的工具数)。
    """
    fatal_tools = 0
    for tool in usable:
        tool_fatal = False
        for idx, pwd in enumerate(candidates):
            label = "无密码" if pwd is None else f"密码[{idx}/{len(candidates) - 1}] {pwd[:2]}***"
            say(f"尝试解压（{tool} / {label}）")
            ok, out = run_tool(tool, archive, outdir, pwd, codepage,
                               on_progress if tool == usable[0] else None)
            if out:
                outs.append(f"[{tool}] {out}")
            if ok:
                return True, pwd, fatal_tools
            low = (out or "").lower()
            if _is_wrong_password(out) or ("had fatal errors" in low and "central directory" not in low):
                continue
            if any(m in low for m in FATAL_MARKERS):
                # 这个工具认为包坏了 -> 不必再试别的密码，换下一个工具
                tool_fatal = True
                break
        if tool_fatal:
            fatal_tools += 1
            say(f"{tool} 认为包损坏，换下一个工具")
    return False, None, fatal_tools


def extract_archive(
    archive: Path,
    outdir: Path,
    passwords: list[str],
    codepage: int = 936,
    cached: str | None = None,
    on_progress: Callable[[int], None] | None = None,
    log: Callable[[str], None] | None = None,
) -> ExtractResult:
    """按 无密码 -> 缓存/密码本 的顺序尝试，成功即返回。"""
    say = log or (lambda _m: None)
    archive = main_volume(archive)
    if not archive.exists():
        return ExtractResult(False, None, f"文件不存在: {archive}")

    seen: set[str] = set()
    candidates: list[str | None] = [None]
    for p in ([cached] if cached else []) + passwords:
        if p and p not in seen:
            seen.add(p)
            candidates.append(p)

    outs: list[str] = []
    usable = [t for t in tool_chain(archive) if _bin(t)]
    if not usable:
        return ExtractResult(False, None, "容器里没有可用的解压工具（7z/unrar/unar/unzip 全缺失）",
                             0, "tool_error", 0)

    total_pwd = len(candidates) - 1
    ok, pwd, fatal_tools = _sweep(archive, outdir, candidates, usable,
                                  codepage, on_progress, say, outs)
    if ok:
        return ExtractResult(True, pwd, f"解压成功，密码 {'无' if pwd is None else '命中'}",
                             _count_files(outdir))

    # ---- zip 分卷兜底：拼成单个 zip 再试一次 ----
    # 有些 7z / unar 版本不认 .z01 分卷，还有分卷前缀不一致的老包；
    # 拼成一个完整 zip 后任何工具都能解。
    joined = None
    if archive.suffix.lower() == ".zip":
        try:
            joined = join_zip_volumes(archive, outdir.parent / f"{archive.stem}.joined.zip", say)
        except OSError as e:
            say(f"合并分卷失败（不影响其它尝试）：{e}")
        if joined:
            ok2, pwd2, fatal2 = _sweep(joined, outdir, candidates, usable,
                                       codepage, on_progress, say, outs)
            fatal_tools = max(fatal_tools, fatal2)
            if not ok2:
                outs.append("[join] 合并分卷后仍然失败")
            try:
                joined.unlink(missing_ok=True)   # 合并件占了整整一份包的空间，用完立刻删
            except OSError:
                pass
            if ok2:
                return ExtractResult(True, pwd2, "zip 分卷合并后解压成功",
                                     _count_files(outdir))

    # ---- 分类失败原因，给用户一句能看懂的话 ----
    combined = "\n".join(x for x in outs if x)
    raw = combined.strip()[-400:]
    low = combined.lower()

    is_split = volumes.parse(archive.name)["split"]
    saw_pwd_error = (_is_wrong_password(combined)
                     or ("fatal errors" in low and "central directory" not in low))
    if volumes.looks_like_missing_volume(combined, archive.name):
        return ExtractResult(False, None, f"缺少分卷，无法解压。末尾报错：{raw}",
                             0, "missing_volume", total_pwd)
    if not is_split and any(m in low for m in ("unexpected end of", "truncated", "headers error")):
        return ExtractResult(False, None,
                             f"文件不完整（像是没下完或传输中断）：{raw}",
                             0, "truncated", total_pwd)
    if saw_pwd_error:
        if total_pwd == 0:
            return ExtractResult(False, None,
                                 "这个包有密码，但密码本是空的。到 WebUI → 密码本 添加密码后点『重新处理』即可，不用重发文件。",
                                 0, "no_passwords", 0)
        return ExtractResult(False, None,
                             f"密码不正确：已试 {total_pwd} 个密码（外加无密码）全都没解开。末尾报错：{raw}",
                             0, "wrong_password", total_pwd)
    tools_desc = ", ".join(usable)
    if fatal_tools >= len(usable) or any(m in low for m in FATAL_MARKERS):
        return ExtractResult(False, None,
                             f"所有解压工具都失败（{tools_desc}）：{raw}",
                             0, "corrupt" if fatal_tools >= len(usable) else "unknown", total_pwd)
    return ExtractResult(False, None, f"解压失败：{raw}", 0, "unknown", total_pwd)


def extract_nested(root: Path, password: str | None, max_depth: int,
                   delete_nested: bool, codepage: int,
                   log: Callable[[str], None] | None = None) -> int:
    """递归解压包内的压缩包，返回处理个数。"""
    say = log or (lambda _m: None)
    done = 0
    for depth in range(max_depth):
        nested = [
            p for p in root.rglob("*")
            if p.is_file() and p.suffix.lower() in PRIMARY_EXTS and p.suffix.lower() != ".iso"
        ]
        if not nested:
            break
        for arc in nested:
            target = arc.parent / (arc.stem + "__x")
            res = extract_archive(arc, target, [password] if password else [], codepage, log=say)
            if not res.ok:
                say(f"嵌套包跳过：{arc.name}")
                shutil.rmtree(target, ignore_errors=True)
                continue
            # 把解出的内容铺到当前目录，再删掉临时目录
            for child in list(target.iterdir()):
                dest = arc.parent / child.name
                if dest.exists():
                    dest = arc.parent / f"{child.stem}__{depth + 1}{child.suffix}"
                shutil.move(str(child), str(dest))
            shutil.rmtree(target, ignore_errors=True)
            if delete_nested:
                arc.unlink(missing_ok=True)
            done += 1
            say(f"嵌套包已展开：{arc.name}")
    return done
