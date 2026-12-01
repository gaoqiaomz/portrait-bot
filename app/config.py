"""配置加载：YAML + 环境变量叠加。"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml


def _load_yaml(path: Path) -> dict:
    if not path.exists():
        raise SystemExit(f"配置文件不存在: {path}")
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


class Config:
    """点号取值 + 环境变量覆盖。"""

    def __init__(self, data: dict):
        self.data = data

    def get(self, dotted: str, default: Any = None) -> Any:
        cur: Any = self.data
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return default if cur is None else cur

    # ---- 常用快捷属性 ----
    @property
    def library_root(self) -> Path:
        return Path(self.get("paths.library_root", "/library"))

    @property
    def work_dir(self) -> Path:
        return Path(self.get("paths.work_dir", "/data/work"))

    @property
    def incoming_dir(self) -> Path:
        return Path(self.get("paths.incoming_dir", "/data/incoming"))

    @property
    def review_dir(self) -> Path:
        return Path(self.get("paths.review_dir", "/data/review"))

    def host_path(self, p) -> str:
        """容器内路径 -> NAS 上的真实路径。

        compose 里 /volume1/Portrait 映射成 /library，容器里报错时给出的路径
        用户在 NAS 上是找不到的；配置了 paths.host_library_root 就能翻译回去。
        没配置就原样返回，至少不是错的信息。
        """
        path = Path(p)
        host = str(self.get("paths.host_library_root", "") or "").strip()
        if not host:
            return str(path)
        try:
            rel = path.relative_to(self.library_root)
        except ValueError:
            return str(path)
        return host if str(rel) in ("", ".") else str(Path(host) / rel)

    @property
    def passwords_file(self) -> Path:
        return Path(self.get("paths.passwords_file", "/config/passwords.txt"))

    def ensure_dirs(self) -> None:
        targets = [
            self.work_dir, self.incoming_dir, self.review_dir,
            Path(self.get("paths.db_path", "/data/tasks.db")).parent,
            Path(self.get("tg.session_path", "/data/session/portrait-bot")).parent,
        ]
        arc = str(self.get("paths.archive_dir", "") or "")
        if arc:
            targets.append(Path(arc))
        for p in targets:
            p.mkdir(parents=True, exist_ok=True)

    def passwords(self) -> list[str]:
        f = self.passwords_file
        if not f.exists():
            return []
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            # 文件在、但属主不是自己（NAS 改过权限）时读不了：当作空密码本继续跑，
            # 否则每个加密包都会以「异常」失败，看不出是环境问题
            print(f"[config] 密码本读不了（{e}），本次按空密码本处理", flush=True)
            return []
        out: list[str] = []
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line not in out:
                out.append(line)
        limit = int(self.get("extract.max_password_tries", 500))
        return out[:limit]


def load_config() -> Config:
    path = Path(os.environ.get("CONFIG_PATH", "/config/config.yaml"))
    data = _load_yaml(path)

    # 环境变量优先（.env 只放敏感信息，结构化规则放 YAML）
    token = os.environ.get("TG_BOT_TOKEN", "").strip()
    if token:
        data.setdefault("tg", {})["bot_token"] = token
    api_id = os.environ.get("TG_API_ID", "").strip()
    if api_id:
        data["tg"]["api_id"] = int(api_id)
    api_hash = os.environ.get("TG_API_HASH", "").strip()
    if api_hash:
        data["tg"]["api_hash"] = api_hash
    proxy = os.environ.get("TG_PROXY", "").strip()
    if proxy:
        data["tg"]["proxy"] = proxy

    # 容器里的 /library 在 NAS 上对应哪个真实目录：只用于把报错提示翻译成可执行的命令
    host_lib = os.environ.get("HOST_LIBRARY_ROOT", "").strip()
    if host_lib:
        data.setdefault("paths", {})["host_library_root"] = host_lib

    allowed = os.environ.get("TG_ALLOWED_USER_IDS", "").strip()
    if allowed:
        data["tg"]["allowed_user_ids"] = [
            int(x) for x in allowed.replace(" ", "").split(",") if x.lstrip("-").isdigit()
        ]

    web_user = os.environ.get("WEB_USER", "").strip()
    if web_user:
        data.setdefault("web", {})["username"] = web_user
    web_pass = os.environ.get("WEB_PASSWORD", "")
    if web_pass:
        data["web"]["password"] = web_pass

    data.setdefault("web", {}).setdefault("username", "admin")
    data["web"].setdefault("password", "")
    data["web"].setdefault("host", "0.0.0.0")
    data["web"].setdefault("port", 8080)
    return Config(data)


def parse_proxy(url: str):
    """'http://192.168.1.10:7890' -> Telethon 代理元组；空串返回 None。"""
    if not url:
        return None
    from urllib.parse import urlparse

    if "://" not in url:
        url = "http://" + url
    p = urlparse(url)
    scheme = p.scheme.lower()
    if scheme not in ("http", "socks5", "socks4", "mtproxy"):
        scheme = "http"
    host = p.hostname or ""
    port = p.port or (1080 if scheme.startswith("socks") else 8080)
    return (scheme, host, port, True, p.username, p.password)
