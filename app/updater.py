"""更新相关的只读信息：路径、状态、自检。

2026-11 起**关闭了「叠加热更新」**：容器内没有 docker 权限，靠把 app/ 覆盖到
/app/app 上更新，一旦和镜像版本不同步就会出现「有的文件新、有的旧」，
表现为整站 500，排查成本很高。现在代码只来自镜像，更新一律：

    cd /volume1/docker/portrait-bot && bash update.sh

这个模块只剩下「看清楚现在是什么状态」的功能，不再写任何文件。
"""
from __future__ import annotations

import json
import os
from pathlib import Path


def _listdir(p: Path) -> list[str]:
    try:
        return sorted(x.name for x in p.iterdir())
    except OSError:
        return []


class Updater:
    """只读：查路径、权限、历史遗留的热更新目录。"""

    def __init__(self, cfg, root: Path | None = None):
        self.cfg = cfg
        self.root = Path(root or cfg.get("update.dir", "")
                         or (Path(cfg.get("paths.db_path", "/data/tasks.db")).parent / "updates"))
        self.code_dir = Path(cfg.get("update.code_dir", "/app"))

    # ---------- 路径 ----------
    @property
    def incoming(self) -> Path:
        return self.root / "incoming"

    @property
    def applied(self) -> Path:
        return self.root / "applied"

    # ---------- 状态 ----------
    @property
    def legacy_applied(self) -> bool:
        """旧版热更新留下的目录（现在不会被读取，可以删）。"""
        return (self.applied / "app").is_dir()

    def state(self) -> dict:
        meta: dict = {}
        mf = self.applied / "meta.json"
        if mf.exists():
            try:
                meta = json.loads(mf.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                meta = {}
        return {
            "code_dir": str(self.code_dir),
            "root": str(self.root),
            "legacy_applied": self.legacy_applied,
            "legacy_source": meta.get("source", ""),
            "legacy_at": meta.get("applied_at", ""),
        }

    def diag(self) -> dict:
        """自检：路径、权限、代码目录里到底有什么。"""

        def probe(p: Path) -> dict:
            info = {"path": str(p), "exists": p.exists(), "is_dir": p.is_dir(),
                    "readable": os.access(p, os.R_OK), "writable": os.access(p, os.W_OK)}
            try:
                info["entries"] = len(list(p.iterdir())) if p.is_dir() else 0
            except OSError as e:
                info["error"] = f"{type(e).__name__}: {e}"
            return info

        return {
            "ok": True,
            "mode": "镜像构建（热更新已关闭）",
            "code_dir": probe(self.code_dir),
            "app_files": _listdir(self.code_dir / "app"),
            "templates": _listdir(self.code_dir / "app" / "templates"),
            "legacy_root": probe(self.root),
            "legacy_applied": self.legacy_applied,
            "state": self.state(),
            "hint": ("更新方式：宿主执行 cd /volume1/docker/portrait-bot && bash update.sh。"
                     "如果 legacy_applied 是 true，说明有旧的热更新残留，删掉 data/updates 即可。"),
        }
