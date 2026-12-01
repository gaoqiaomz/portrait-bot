"""环境自愈自测：目录/任务库对容器进程不可写时，要不要自己退出让 docker 重启。

运行：python3 _selftest/test_selfheal.py
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import tg  # noqa: E402
from app.config import Config  # noqa: E402
from app.db import DB  # noqa: E402

FAILS = 0


def check(name, cond, extra=""):
    global FAILS
    print(f"  [{'ok ' if cond else 'FAIL'}] {name} {extra}")
    if not cond:
        FAILS += 1


class Cfg:
    def __init__(self, **paths):
        self.paths = paths

    def get(self, dotted, default=None):
        cur = self.paths
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return default if cur is None else cur


def test_decision():
    print("== 1. 要不要自愈重启 ==")
    now = 1_000_000.0
    ok, _ = tg._should_self_restart(Cfg(paths={"self_fix_restart": True}), 0, 0, now)
    check("空闲且没重启过 -> 重启", ok is True)
    ok, why = tg._should_self_restart(Cfg(paths={"self_fix_restart": True}), 2, 0, now)
    check("有任务在跑 -> 不重启", ok is False and "在跑" in why, why)
    ok, why = tg._should_self_restart(Cfg(paths={"self_fix_restart": True}), 0, now - 600, now)
    check("半小时内重启过 -> 不再重启", ok is False and "半小时" in why, why)
    ok, why = tg._should_self_restart(Cfg(paths={"self_fix_restart": True}), 0, now - 3600, now)
    check("过了半小时 -> 允许再试", ok is True, why)
    ok, why = tg._should_self_restart(Cfg(paths={"self_fix_restart": False}), 0, 0, now)
    check("配置里关掉 -> 不重启", ok is False and "已关闭" in why, why)


class _Timer:
    def __init__(self, _delay, fn):
        self._fn = fn

    def start(self):  # 不等 3 秒，立刻触发
        self._fn()


def _run_env_restart(tgobj, mark: Path):
    """跑一次 env_restart，返回 os._exit 是否被调用。"""
    calls = []
    old_mark, old_exit, old_timer = tg.SELF_RESTART_MARK, tg.os._exit, tg.threading.Timer
    tg.SELF_RESTART_MARK = mark
    tg.os._exit = lambda code: calls.append(code)
    tg.threading.Timer = _Timer
    try:
        tgobj.env_restart("测试")
    finally:
        tg.SELF_RESTART_MARK, tg.os._exit, tg.threading.Timer = old_mark, old_exit, old_timer
    return calls


def test_env_restart(tmp: Path):
    print("== 2. 空闲时真的退出 ==")
    root = tmp / "a"
    root.mkdir()
    db = DB(root / "t.db")
    cfg = Cfg(paths={"self_fix_restart": True})
    t = tg.TG(cfg, db, None)
    calls = _run_env_restart(t, root / "mark")
    check("os._exit(1) 被调用", calls == [1], str(calls))
    check("标记文件已落盘", (root / "mark").exists())
    calls = _run_env_restart(t, root / "mark")
    check("刚重启过 -> 不再退出", calls == [], str(calls))

    print("== 3. 任务库只读（查不了也写不了）时照样能自愈 ==")

    class DeadDB:
        def one(self, *_a, **_k):
            raise RuntimeError("attempt to write a readonly database")

    t2 = tg.TG(cfg, DeadDB(), None)
    calls = _run_env_restart(t2, tmp / "mark2")
    check("查询失败当作空闲 -> 退出", calls == [1], str(calls))

    print("== 4. 有任务在跑时不打断 ==")
    db.execute_and_commit(
        "INSERT INTO tasks(created_at, updated_at, status, file_name) VALUES(1, 1, 'downloading', 'x.zip')")
    calls = _run_env_restart(t, tmp / "mark3")
    check("不退出", calls == [], str(calls))


def test_passwords_unreadable(tmp: Path):
    print("== 5. 密码本读不了 ==")
    f = tmp / "pw.txt"
    f.write_text("secret1\nsecret2\n", encoding="utf-8")
    cfg = Config({"paths": {"passwords_file": str(f), "db_path": str(tmp / "x.db")}})
    check("正常读到 2 条", cfg.passwords() == ["secret1", "secret2"])
    if os.geteuid() == 0:
        check("root 下无法模拟权限拒绝，跳过", True)
        return
    f.chmod(0)
    try:
        check("属主不对时按空密码本处理，不抛异常", cfg.passwords() == [])
    finally:
        f.chmod(0o644)


def main() -> int:
    tmp = Path(tempfile.mkdtemp())
    try:
        test_decision()
        test_env_restart(tmp)
        test_passwords_unreadable(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n结论：{'全部通过' if FAILS == 0 else f'{FAILS} 项失败'}")
    return 0 if FAILS == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
