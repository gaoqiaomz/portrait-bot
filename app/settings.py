"""在 WebUI 里改配置的工具：只改指定的一段 YAML，不动其他内容和注释。

为什么不直接 yaml.safe_load + dump：那样会把 config.yaml 里所有中文注释和顺序
全部冲掉，用户下次打不开看不懂。这里按行改，保住原文件结构。
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

KEY_PLACEHOLDER = ""


def yaml_scalar(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v)
    if not s:
        return '""'
    # URL 里的冒号、说明里的 # 都要加引号，否则 YAML 解析会偏
    if any(c in s for c in ':#"\n') or s.strip() != s:
        return json.dumps(s, ensure_ascii=False)
    return s


def _block_bounds(lines: list[str], block: str) -> tuple[int, int] | None:
    """返回 block 在文件里的 [start, end) 行号（含 top-level 的 `block:` 行）。"""
    start = None
    for i, line in enumerate(lines):
        if line.rstrip("\n") == f"{block}:" or line.startswith(f"{block}:"):
            # 只认顶格（不能是缩进的子键）
            if not line[:1].isspace():
                start = i
                break
    if start is None:
        return None
    end = len(lines)
    for j in range(start + 1, len(lines)):
        line = lines[j]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[:1].isspace():
            end = j
            break
    return start, end


def _split_comment(rest: str) -> tuple[str, str]:
    """把 `  value   # 注释` 拆成 (值, 注释)，注释原样保留。"""
    idx = None
    for i, ch in enumerate(rest):
        if ch == "#" and (i == 0 or rest[i - 1] in " \t"):
            idx = i
            break
    if idx is None:
        return rest, ""
    # 值和注释之间的空白一起保留
    val = rest[:idx].rstrip()
    tail = rest[idx:]
    pad = rest[len(val):len(rest) - len(tail)]
    return val, pad + tail


def update_block(text: str, block: str, values: dict) -> str:
    """把 values 合并进 YAML 的 block 段，其他行原样保留。"""
    lines = text.splitlines(keepends=True)
    bounds = _block_bounds(lines, block)
    if bounds is None:
        if text and not text.endswith("\n"):
            text += "\n"
        body = "".join(f"  {k}: {yaml_scalar(v)}\n" for k, v in values.items())
        return text + f"\n{block}:\n{body}"

    start, end = bounds
    seen: set[str] = set()
    out = lines[:]
    for i in range(start + 1, end):
        raw = out[i]
        stripped = raw.lstrip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        indent = raw[:len(raw) - len(stripped)]
        key, _, rest = stripped.partition(":")
        key = key.strip()
        if key not in values:
            continue
        seen.add(key)
        _val, tail = _split_comment(rest)
        if not tail.endswith("\n"):
            tail += "\n"
        out[i] = f"{indent}{key}: {yaml_scalar(values[key])}{tail}"

    missing = [k for k in values if k not in seen]
    if missing:
        extra = "".join(f"  {k}: {yaml_scalar(values[k])}\n" for k in missing)
        # 插到 block 末尾（end 行之前）
        out.insert(end, extra)

    return "".join(out)


def write_text_atomic(path: Path, text: str, backup: bool = True) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if backup and path.exists():
        try:
            shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
        except OSError:
            pass
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_", text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_key_file(path: Path) -> str:
    p = Path(path)
    if not p.exists():
        return ""
    try:
        return p.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def write_key_file(path: Path, key: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if not key:
        p.unlink(missing_ok=True)
        return
    write_text_atomic(p, key.strip() + "\n", backup=False)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
