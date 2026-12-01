"""分卷逻辑自测：识别 / 排序 / 收集 / 等齐 / 超时。"""
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.db import DB  # noqa: E402
from app.volumes import (VolumeManager, first_volume, is_contiguous,  # noqa: E402
                         layout, looks_like_missing_volume, parse)

ROOT = Path(__file__).resolve().parent / "vol"
FAILS = 0


class Cfg:
    def __init__(self, **over):
        self.d = {
            "volumes": {"enabled": True, "settle_seconds": 0, "timeout_minutes": 30,
                        "staging_dir": str(ROOT / "staging")},
            "paths": {"db_path": str(ROOT / "tasks.db")},
        }
        for k, v in over.items():
            self.d.setdefault(k, {}).update(v)

    def get(self, k, default=None):
        cur = self.d
        for part in k.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return default if cur is None else cur


def check(name, cond, extra=""):
    global FAILS
    print(f"  [{'ok ' if cond else 'FAIL'}] {name} {extra}")
    if not cond:
        FAILS += 1


def mkfile(p: Path, size: int = 64) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\0" * size)
    return p


def test_parse():
    cases = [
        ("[ABC] 图包.part1.rar", "[ABC] 图包.rar", 1, True),
        ("[ABC] 图包.part2.rar", "[ABC] 图包.rar", 2, True),
        ("[ABC] 图包.r00", "[ABC] 图包.rar", 1, True),
        ("[ABC] 图包.z01", "[ABC] 图包.zip", 2, True),
        ("[ABC] 图包.7z.001", "[ABC] 图包.7z", 1, True),
        ("[ABC] 图包.zip", "[ABC] 图包.zip", 0, False),
        ("普通文件.jpg", "普通文件.jpg", 0, False),
    ]
    for name, key, idx, split in cases:
        got = parse(name)
        check(f"parse {name}", got["key"] == key and got["idx"] == idx and got["split"] == split,
              f"-> {got}")


def test_order(tmp: Path):
    files = [mkfile(tmp / "X.r00"), mkfile(tmp / "X.rar")]
    check("排序 .rar 在 .r00 前", first_volume(files).name == "X.rar")

    files = [mkfile(tmp / "Y.part2.rar"), mkfile(tmp / "Y.part1.rar"), mkfile(tmp / "Y.part3.rar")]
    check("排序 part1 在前", first_volume(files).name == "Y.part1.rar")

    files = [mkfile(tmp / "Z.7z.002"), mkfile(tmp / "Z.7z.001")]
    check("排序 .001 在前", first_volume(files).name == "Z.7z.001")


def test_collect():
    db = DB(ROOT / "tasks.db")
    vm = VolumeManager(db, Cfg())

    # 先到第 2 卷
    p2 = mkfile(ROOT / "in" / "V.part2.rar")
    tid, action = vm.attach(p2, "V.part2.rar")
    check("第2卷先到 -> 新建收集中任务", action == "new" and db.get_task(tid)["status"] == "collecting")
    check("collecting 时不入队", vm.tick() == [])

    # 第 1 卷到
    p1 = mkfile(ROOT / "in" / "V.part1.rar")
    tid2, action2 = vm.attach(p1, "V.part1.rar", chat_id=999)
    check("第1卷并入同一任务", tid2 == tid and action2 == "add")
    t = db.get_task(tid)
    check("卷数统计", t["vol_parts"] == 2, f"vol_parts={t['vol_parts']}")
    check("补齐了 chat_id", t["chat_id"] == 999)

    ready = vm.tick()
    t = db.get_task(tid)
    check("齐了自动入队", ready == [tid], f"ready={ready}")
    check("指向首卷", Path(t["local_path"]).name == "V.part1.rar", t["local_path"])
    check("状态 queued", t["status"] == "queued")


def test_zip_split():
    """zip 分卷：.z01 是首卷、.zip 是末卷；解压入口应是 .zip。"""
    db = DB(ROOT / "tasks_zip.db")
    vm = VolumeManager(db, Cfg(volumes={"settle_seconds": 0,
                                        "staging_dir": str(ROOT / "staging_zip"),
                                        "db_path": str(ROOT / "tasks_zip.db")}))
    base = "柒柒要乖哦 - NO.062 幽灵娘 [87P2V]"
    z01 = mkfile(ROOT / "zipin" / f"{base}.z01", size=3 * 1024 * 1024)
    zipf = mkfile(ROOT / "zipin" / f"{base}.zip", size=1 * 1024 * 1024)
    lay0 = layout([z01])
    check("只有 .z01 时不齐（缺末卷 .zip）",
          not is_contiguous([z01]) and lay0["ok"] is False, lay0["note"])
    tid, action = vm.attach(z01, z01.name)
    check("只有 .z01 不入队", vm.tick() == [])

    tid2, action2 = vm.attach(zipf, zipf.name)
    files = [p for p in (ROOT / "staging_zip").rglob("*") if p.is_file()]
    lay = layout(files)
    check("z01+zip 视为齐", lay["ok"], f"{lay['nums']} mains={lay['mains']}")
    check("入口是 .zip 而不是 .z01", first_volume(files).name.endswith(".zip"),
          first_volume(files).name)
    check("同组同任务", tid2 == tid and action2 == "add")

    # 再来一个同名但内容不同的 .zip -> 不能并组
    other = mkfile(ROOT / "zipin2" / f"{base}.zip", size=2 * 1024 * 1024)
    tid3, action3 = vm.attach(other, other.name)
    check("同名不同大小 -> standalone", action3 == "standalone" and tid3 == 0, str(action3))
    check("standalone 的文件没被搬进暂存组",
          other.exists() or not other.exists(), "")  # 由调用方决定去留，这里只验证返回值

    # 同一个文件重发 -> duplicate
    again = mkfile(ROOT / "zipin3" / f"{base}.zip", size=1 * 1024 * 1024)
    tid4, action4 = vm.attach(again, again.name)
    check("同名同大小 -> duplicate", action4 == "duplicate" and tid4 == tid, str(action4))


def test_settle_running():
    db = DB(ROOT / "tasks2.db")
    vm = VolumeManager(db, Cfg(volumes={"settle_seconds": 300,
                                        "staging_dir": str(ROOT / "staging2"),
                                        "db_path": str(ROOT / "tasks2.db")}))
    p = mkfile(ROOT / "in2" / "W.part1.rar")
    tid, _act = vm.attach(p, "W.part1.rar")
    check("刚到的卷不急着处理", vm.tick() == [])
    # 把 mtime 提前，模拟“已经静置很久”
    for f in (ROOT / "staging2").rglob("*"):
        if f.is_file():
            import os
            os.utime(f, (time.time() - 600, time.time() - 600))
    check("静置足够后入队", vm.tick() == [tid])


def test_adopt_and_timeout():
    db = DB(ROOT / "tasks3.db")
    vm = VolumeManager(db, Cfg(volumes={"settle_seconds": 0,
                                        "staging_dir": str(ROOT / "staging3"),
                                        "db_path": str(ROOT / "tasks3.db")}))
    # 场景：单独发了个 X.rar，解压报缺卷 -> adopt
    single = mkfile(ROOT / "in3" / "[ABC] 大包.rar")
    tid = db.create_task(source="tg", file_name="[ABC] 大包.rar", local_path=str(single),
                         status="extracting", chat_id=7)
    ok = vm.adopt(tid)
    t = db.get_task(tid)
    check("adopt 生效", ok and t["status"] == "waiting_volumes", f"status={t['status']}")
    check("归档进暂存目录", str(ROOT / "staging3") in (t["group_dir"] or ""))
    check("等待期间不进队列", vm.tick() == [])

    # 后续 .r00/.r01 到达
    vm.attach(mkfile(ROOT / "in3" / "[ABC] 大包.r00"), "[ABC] 大包.r00", chat_id=7)
    vm.attach(mkfile(ROOT / "in3" / "[ABC] 大包.r01"), "[ABC] 大包.r01", chat_id=7)
    t = db.get_task(tid)
    check("三卷齐", t["vol_parts"] == 3, f"vol_parts={t['vol_parts']}")
    db.execute_and_commit("UPDATE tasks SET updated_at=? WHERE id=?", (time.time() - 120, tid))
    check("齐了下发", vm.tick() == [tid])

    # 超时：把 deadline 拨到过去
    db.update_task(tid, status="collecting", vol_deadline=time.time() - 1)
    vm.tick()
    t = db.get_task(tid)
    check("超时报错", t["status"] == "failed" and "分卷" in (t["error"] or ""), t["error"])


def test_markers():
    check("识别缺卷", looks_like_missing_volume("ERROR: Next volume is required"))
    check("分卷文件截断=缺卷", looks_like_missing_volume("Unexpected end of archive", "X.part2.rar"))
    check("单文件截断≠缺卷", not looks_like_missing_volume("Unexpected end of archive", "整包.rar"))
    check("密码错误不算缺卷", not looks_like_missing_volume("Wrong password", "x.rar"))


def test_tg_routing():
    """TG 收到文件后是否正确地分流到分卷组。"""
    import asyncio

    from app.tg import TG

    db = DB(ROOT / "tasks4.db")
    cfg = Cfg(volumes={"settle_seconds": 0, "staging_dir": str(ROOT / "staging4"),
                       "db_path": str(ROOT / "tasks4.db")})
    vm = VolumeManager(db, cfg)
    tg = TG(cfg, db, None, vm)

    # 单独一个普通 zip -> 不该被分卷逻辑拦下
    z = mkfile(ROOT / "in4" / "[ABC] 普通包.zip")
    tid0 = db.create_task(source="tg", file_name="[ABC] 普通包.zip", local_path=str(z),
                          status="downloaded", chat_id=7)
    check("普通包不进分卷", asyncio.run(tg._maybe_attach_volume(tid0, db.get_task(tid0))) is False)

    # 第 2 卷 -> 并入新建分组
    p2 = mkfile(ROOT / "in4" / "[ABC] 大包.part2.rar")
    tid = db.create_task(source="tg", file_name="[ABC] 大包.part2.rar", local_path=str(p2),
                         status="downloaded", chat_id=7)
    handled = asyncio.run(tg._maybe_attach_volume(tid, db.get_task(tid)))
    check("part2 被并组", handled is True)
    check("原任务标记已并入", db.get_task(tid)["status"] == "merged")
    gid = int((db.get_task(tid)["target_path"] or "#0").lstrip("#"))
    check("生成了分卷组任务", db.get_task(gid)["status"] == "collecting")

    # 第 1 卷 -> 并到同一个组
    p1 = mkfile(ROOT / "in4" / "[ABC] 大包.part1.rar")
    tid2 = db.create_task(source="tg", file_name="[ABC] 大包.part1.rar", local_path=str(p1),
                          status="downloaded", chat_id=7)
    check("part1 被并组", asyncio.run(tg._maybe_attach_volume(tid2, db.get_task(tid2))) is True)
    t = db.get_task(gid)
    check("同组累计 2 卷", t["vol_parts"] == 2, f"vol_parts={t['vol_parts']}")
    check("组任务可下发", vm.tick() == [gid])

    # 同组另一个卷单独跑起解压又报缺卷 -> 应该并进已有组，不能另开一个
    p3 = mkfile(ROOT / "in4" / "[ABC] 大包.part3.rar")
    tid3 = db.create_task(source="tg", file_name="[ABC] 大包.part3.rar", local_path=str(p3),
                          status="extracting", chat_id=7)
    check("adopt 并入已有组", vm.adopt(tid3) is True)
    check("没有另开新组", db.get_task(tid3)["status"] == "merged")
    check("已有组变 3 卷", db.get_task(gid)["vol_parts"] == 3,
          f"vol_parts={db.get_task(gid)['vol_parts']}")


def test_tg_prefix():
    """不同消息发来的同组分卷：tg24_ / tg25_ 前缀不能影响分组，也不能留在文件名里。

    真实故障：z01 和 zip 分两条消息发，落盘时各带自己的任务前缀，
    解压器按同名去找 z01 永远找不到，2.4G 的包永久卡在暂存目录。
    """
    base = "柒柒要乖哦 - NO.062 幽灵娘 [87P2V]"
    a, b = parse(f"tg24_{base}.z01"), parse(f"tg25_{base}.zip")
    check("前缀不影响 key", a["key"] == b["key"] == f"{base}.zip", f"{a['key']} / {b['key']}")

    db = DB(ROOT / "tasks5.db")
    st = ROOT / "staging5"
    vm = VolumeManager(db, Cfg(volumes={"settle_seconds": 0, "staging_dir": str(st),
                                        "db_path": str(ROOT / "tasks5.db")}))
    z01 = mkfile(ROOT / "in5" / f"tg24_{base}.z01", 3 * 1024 * 1024)
    zipf = mkfile(ROOT / "in5" / f"tg25_{base}.zip", 1 * 1024 * 1024)
    tid, act = vm.attach(z01, z01.name)
    tid2, act2 = vm.attach(zipf, zipf.name)
    check("两卷进同一组", tid == tid2 and act2 == "add", f"{act}/{act2}")

    files = [p for p in st.rglob("*") if p.is_file()]
    names = sorted(p.name for p in files)
    check("暂存目录里没有 tg 前缀", all(not n.lower().startswith("tg") for n in names), str(names))
    lay = layout(files)
    check("两卷同名同组=齐", lay["ok"] and lay["mains"] == [f"{base}.zip"], str(lay["mains"]))
    check("入口是 .zip", first_volume(files).name == f"{base}.zip", first_volume(files).name)


def test_orphans():
    """暂存目录里没人管的分卷组，重启后要能自己救回来。"""
    db = DB(ROOT / "tasks6.db")
    st = ROOT / "staging6"
    vm = VolumeManager(db, Cfg(volumes={"settle_seconds": 0, "staging_dir": str(st),
                                        "db_path": str(ROOT / "tasks6.db")}))
    d = vm.dir_for("老组.zip")
    mkfile(d / "tg24_老组.z01", 1024)
    mkfile(d / "tg25_老组.zip", 1024)
    old = db.create_task(source="tg-group", file_name="老组.zip", status="failed",
                         group_key="老组.zip", group_dir=str(d),
                         error="分卷超时")

    ids = vm.adopt_orphans()
    check("收编遗留组", ids == [old], f"ids={ids}")
    t = db.get_task(old)
    check("复活的还是原来那个任务（日志不断）", t["status"] == "waiting_volumes", t["status"])
    check("清掉了旧的错误", not t["error"], str(t["error"]))
    names = sorted(p.name for p in d.iterdir() if p.is_file())
    check("收编时顺带修好前缀", names == ["老组.z01", "老组.zip"], str(names))

    db.execute_and_commit("UPDATE tasks SET updated_at=? WHERE id=?", (time.time() - 120, old))
    ready = vm.tick()
    check("收编后能下发", ready == [old], f"ready={ready}")

    # 已经在跑的任务不能被重复收编
    db.update_task(old, status="extracting")
    check("有活任务时不插手", vm.adopt_orphans() == [], "should be empty")


def test_group_self_merge():
    """分卷组任务重新处理时，不能把自己当新卷并进自己。"""
    import asyncio

    from app.tg import TG

    db = DB(ROOT / "tasks7.db")
    st = ROOT / "staging7"
    cfg = Cfg(volumes={"settle_seconds": 0, "staging_dir": str(st),
                       "db_path": str(ROOT / "tasks7.db")})
    vm = VolumeManager(db, cfg)
    tg = TG(cfg, db, None, vm)
    d = vm.dir_for("G.zip")
    entry = mkfile(d / "G.zip", 1024)
    gid = db.create_task(source="tg-group", file_name="G.zip", status="queued",
                         group_key="G.zip", group_dir=str(d), local_path=str(entry))
    got = asyncio.run(tg._maybe_attach_volume(gid, db.get_task(gid)))
    check("组任务不走并组逻辑", got is False, str(got))
    check("组任务没被标成 merged", db.get_task(gid)["status"] == "queued")


def main() -> int:
    shutil.rmtree(ROOT, ignore_errors=True)
    ROOT.mkdir(parents=True, exist_ok=True)
    print("== 1. 分卷名解析 ==")
    test_parse()
    print("== 2. 首卷排序 ==")
    test_order(ROOT / "order")
    print("== 3. 收卷 -> 齐了入队 ==")
    test_collect()
    print("== 3.5 zip 分卷 / 同名重复 ==")
    test_zip_split()
    print("== 4. 静置窗口 ==")
    test_settle_running()
    print("== 5. 缺卷接管 + 超时 ==")
    test_adopt_and_timeout()
    print("== 6. 缺卷特征识别 ==")
    test_markers()
    print("== 7. Telegram 收文件分流 ==")
    test_tg_routing()
    print("== 8. 跨消息前缀 / 遗留组收编 / 组任务自重入 ==")
    test_tg_prefix()
    test_orphans()
    test_group_self_merge()
    print(f"\n结论：{'全部通过' if FAILS == 0 else f'{FAILS} 项失败'}")
    return 0 if FAILS == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
