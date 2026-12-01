"""任意阶段指定作者：状态流转、重复归档、并发、回滚、历史数据。"""
import shutil
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import load_config  # noqa: E402
from app.db import DB  # noqa: E402
from app.worker import Pipeline  # noqa: E402

ROOT = Path(__file__).resolve().parent / "author"
LIB = ROOT / "library"

_ok = 0
_bad = 0


def check(name: str, cond, extra: str = "") -> None:
    global _ok, _bad
    if cond:
        _ok += 1
        print(f"  ok   {name}")
    else:
        _bad += 1
        print(f"  FAIL {name}   {extra}")


def main() -> int:
    shutil.rmtree(ROOT, ignore_errors=True)
    for d in (ROOT / "work", ROOT / "incoming", ROOT / "review",
              ROOT / "sess", ROOT / "archives", LIB):
        d.mkdir(parents=True, exist_ok=True)

    (LIB / "甲").mkdir()
    (LIB / "乙").mkdir()
    (LIB / "abc").mkdir()
    (LIB / "柒柒不可爱").mkdir()
    (LIB / "甲" / "包A").mkdir()
    (LIB / "甲" / "包A" / "001.jpg").write_text("x", encoding="utf-8")

    cfg_file = ROOT / "config.yaml"
    cfg_file.write_text(
        f"""
paths:
  library_root: {LIB}
  host_library_root: /volume1/Portrait
  work_dir: {ROOT / 'work'}
  incoming_dir: {ROOT / 'incoming'}
  review_dir: {ROOT / 'review'}
  archive_dir: {ROOT / 'archives'}
  passwords_file: {ROOT / 'passwords.txt'}
  db_path: {ROOT / 'tasks.db'}
tg:
  session_path: {ROOT / 'sess' / 's'}
  allowed_user_ids: []
extract:
  keep_archive: false
  recursive: false
organize:
  author_patterns:
    - name: "作者 - 标题"
      regex: '^(?P<author>[^\\[\\]【】（）()\\-–—_]{{2,40}}?)\\s*[-–—]\\s+\\S'
  author_strip_suffix: ["pixiv"]
  author_aliases: {{}}
  fuzzy_threshold: 0.90
  auto_use_fuzzy: false
  unknown_author: "未识别作者"
  flatten_single_root: true
  on_conflict: "merge"
llm:
  enabled: false
web:
  host: 127.0.0.1
  port: 18081
  username: admin
  password: ""
""",
        encoding="utf-8",
    )

    import os
    os.environ["CONFIG_PATH"] = str(cfg_file)
    cfg = load_config()
    cfg.ensure_dirs()
    db = DB(Path(cfg.get("paths.db_path")))
    p = Pipeline(db, cfg)

    print("== 1. 任务不存在 / 作者名非法 ==")
    r = p.apply_author(9999, "甲")
    check("任务不存在返回 not_found", r["action"] == "not_found" and not r["ok"], r)

    tid = db.create_task(status="done", file_name="包A.zip", author="甲",
                         target_path=str(LIB / "甲" / "包A"))
    for bad in ("", "   ", "a/b", "../etc", ".", ".."):
        r = p.apply_author(tid, bad)
        check(f"拒绝非法作者名 {bad!r}", not r["ok"] and r["action"] == "error", r)

    print("== 2. 已完成任务改作者 ==")
    r = p.apply_author(tid, "乙")
    check("done -> reorganized", r["action"] == "reorganized" and r["ok"], r)
    check("文件真的搬过去了",
          (LIB / "乙" / "包A" / "001.jpg").exists() and not (LIB / "甲" / "包A").exists())
    t = db.get_task(tid)
    check("target_path 已更新", str(t["target_path"]).startswith(str(LIB / "乙")), t["target_path"])
    check("author_locked 已置 1", int(t["author_locked"] or 0) == 1)
    check("状态仍是 done", t["status"] == "done")
    check("reorg_from 留了原路径", str(t["reorg_from"] or "").endswith("包A"), t["reorg_from"])

    r = p.apply_author(tid, "乙")
    check("重复指定同一作者 -> unchanged", r["action"] == "unchanged" and r["ok"], r)

    print("== 3. 目标作者下已有同名包 -> 合并，不覆盖 ==")
    (LIB / "甲" / "包A").mkdir(parents=True)
    (LIB / "甲" / "包A" / "002.jpg").write_text("y", encoding="utf-8")
    r = p.apply_author(tid, "甲")
    check("合并成功", r["action"] == "reorganized", r)
    check("两边的文件都在（没被覆盖）",
          (LIB / "甲" / "包A" / "001.jpg").exists() and (LIB / "甲" / "包A" / "002.jpg").exists())

    print("== 4. 待确认 + 有解压内容 -> 当场归档 ==")
    ex = ROOT / "ex1"
    (ex / "新包").mkdir(parents=True)
    (ex / "新包" / "a.jpg").write_text("a", encoding="utf-8")
    tid2 = db.create_task(status="waiting", file_name="新包.zip", author="",
                          extract_dir=str(ex), stage="等待确认作者")
    r = p.apply_author(tid2, "乙")
    check("waiting -> archived", r["action"] == "archived" and r["ok"], r)
    check("落到新作者目录", (LIB / "乙" / "新包" / "a.jpg").exists())

    print("== 5. 失败但无解压内容 -> 重新排队 ==")
    tid3 = db.create_task(status="failed", file_name="b.zip", error="旧错误", extract_dir="")
    r = p.apply_author(tid3, "丙")
    check("failed 无素材 -> queued", r["action"] == "queued" and r["status"] == "queued", r)
    t3 = db.get_task(tid3)
    check("清掉旧错误、锁定作者",
          t3["error"] is None and int(t3["author_locked"] or 0) == 1 and t3["author"] == "丙")

    print("== 6. 排队中 / 正在跑 -> 先记下来 ==")
    tid4 = db.create_task(status="queued", file_name="c.zip")
    r = p.apply_author(tid4, "丁")
    check("queued -> deferred", r["action"] == "deferred" and r["ok"], r)
    check("作者已写入", db.get_task(tid4)["author"] == "丁")

    tid5 = db.create_task(status="downloading", file_name="柒柒要乖哦 - NO.062 幽灵娘.zip")
    r = p.apply_author(tid5, "戊")
    check("downloading -> deferred", r["action"] == "deferred", r)

    # 关键：解压完进归档时，必须直接用人工指定的作者，不再跑识别/大模型
    ex2 = ROOT / "ex2"
    (ex2 / "content").mkdir(parents=True)
    (ex2 / "content" / "1.jpg").write_text("1", encoding="utf-8")
    dest = p._organize(tid5, db.get_task(tid5), ex2,
                       "柒柒要乖哦 - NO.062 幽灵娘.zip")
    check("_organize 用了人工指定作者",
          dest is not None and "戊" in str(dest), dest)
    check("没走自动识别（认不出 柒柒要乖哦）",
          (LIB / "戊").is_dir())

    print("== 7. 已并入的任务不能单独操作 ==")
    tid6 = db.create_task(status="merged", file_name="d.zip", target_path="#12")
    r = p.apply_author(tid6, "甲")
    check("merged -> blocked", r["action"] == "blocked" and not r["ok"], r)

    print("== 8. 并发：同一任务两个请求只放一个进去 ==")
    (LIB / "并发源").mkdir()
    (LIB / "并发源" / "包N").mkdir()
    (LIB / "并发源" / "包N" / "z.jpg").write_text("z", encoding="utf-8")
    tid7 = db.create_task(status="done", file_name="包N.zip", author="并发源",
                          target_path=str(LIB / "并发源" / "包N"))
    import app.worker as W
    real_move = W.shutil.move

    def slow_move(a, b):
        time.sleep(0.35)
        return real_move(a, b)

    W.shutil.move = slow_move
    results = []

    def go(name):
        results.append(p.apply_author(tid7, name))

    th = [threading.Thread(target=go, args=(n,)) for n in ("甲", "乙")]
    for t in th:
        t.start()
    for t in th:
        t.join()
    W.shutil.move = real_move
    busy = [x for x in results if x["action"] == "busy"]
    check("并发时后到的被挡住", len(busy) == 1 and len(results) == 2, results)
    final = db.get_task(tid7)
    check("最终只有一个最终位置",
          Path(final["target_path"]).exists() and final["status"] == "done", final)

    print("== 9. 移动失败 -> 回滚，状态回 done，文件不动 ==")
    tid9 = db.create_task(status="done", file_name="包A.zip", author="甲",
                          target_path=str(LIB / "甲" / "包A"))
    W.shutil.move = lambda a, b: (_ for _ in ()).throw(PermissionError(13, "denied"))
    r = p.apply_author(tid9, "己")
    W.shutil.move = real_move
    check("失败如实返回", not r["ok"] and r["action"] == "error", r)
    check("状态回到 done", db.get_task(tid9)["status"] == "done")
    check("原文件还在原处", (LIB / "甲" / "包A" / "001.jpg").exists())

    print("== 10. 历史数据：宿主路径能翻译 ==")
    got = p._container_path("/volume1/Portrait/甲/包A")
    check("宿主路径 -> 容器路径", got == LIB / "甲" / "包A", got)
    got2 = p._container_path("/library/甲/包A")
    check("容器路径原样返回", got2 == Path("/library/甲/包A"), got2)

    print("== 11. 作者名匹配策略 ==")
    d, how, _n = p._author_dir("ABC")
    check("大小写不同复用库内目录", d.name == "abc" and how == "normalized", (d.name, how))
    d2, how2, note2 = p._author_dir("柒柒不可爱呀")
    check("相近但不相同 -> 新建（不擅自合并）",
          how2 == "new" and d2.name == "柒柒不可爱呀", (d2.name, how2))
    check("相近目录只作提示、不自动采用", "相近目录" in (note2 or ""), note2)
    d3, how3, note3 = p._author_dir("柒柒要乖哦")
    check("差得远的名字不提示", how3 == "new" and "相近" not in (note3 or ""), note3)
    d4, how4, _ = p._author_dir("全新作者")
    check("库里没有 -> 新建", how4 == "new" and d4.name == "全新作者", (d4.name, how4))

    print(f"\n通过 {_ok} 项，失败 {_bad} 项")
    return 0 if _bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
