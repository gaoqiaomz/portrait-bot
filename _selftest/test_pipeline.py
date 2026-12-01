"""端到端流水线自测：加密包 -> 解密 -> 识别作者 -> 落到作者目录 -> 原包留档。"""
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import load_config  # noqa: E402
from app.db import DB  # noqa: E402
from app.worker import Pipeline  # noqa: E402

ROOT = Path(__file__).resolve().parent / "e2e"
LIB = ROOT / "library"


def main() -> int:
    shutil.rmtree(ROOT, ignore_errors=True)
    for d in (ROOT / "work", ROOT / "incoming", ROOT / "review", ROOT / "sess", LIB):
        d.mkdir(parents=True, exist_ok=True)
    # 已有两个作者目录，验证“能找到同名文件夹就放进去”
    (LIB / "ABC").mkdir()
    (LIB / "Existing Artist").mkdir()

    (ROOT / "passwords.txt").write_text("nope\nSecondPwd\n", encoding="utf-8")
    cfg_file = ROOT / "config.yaml"
    cfg_file.write_text(
        f"""
paths:
  library_root: {LIB}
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
  recursive: true
  max_depth: 2
  delete_nested: true
  zip_codepage: 936
  max_password_tries: 50
  keep_archive: true
organize:
  author_patterns:
    - name: "社团(作者)"
      regex: '^\\s*[\\[【（(][^\\[\\]【】]{{0,40}}[\\[【（(](?P<author>[^\\[\\]【】（）()]{{1,64}})[\\]】）)]'
    - name: "开头方括号"
      regex: '^\\s*[\\[【（(]\\s*(?P<author>[^\\[\\]【】（）()]{{1,64}}?)\\s*[\\]】）)]'
    - name: "作者 - 标题"
      regex: '^(?P<author>[^\\[\\]【】（）()\\-–—_]{{2,40}}?)\\s*[-–—]\\s+\\S'
  author_strip_suffix: ["pixiv", "合集"]
  author_aliases: {{}}
  fuzzy_threshold: 0.90
  auto_use_fuzzy: false
  unknown_author: "未识别作者"
  flatten_single_root: true
  on_conflict: "merge"
llm:
  enabled: false
  base_url: https://api.deepseek.com/v1
  model: deepseek-flash
  key_file: {ROOT / 'llm.key'}
update:
  enabled: true
  allow_restart: false
web:
  host: 127.0.0.1
  port: 18080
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

    # 造一个加密 zip：[ABC] 测试图包.zip
    src = ROOT / "src"
    (src / "测试图包").mkdir(parents=True)
    for i in range(3):
        (src / "测试图包" / f"{i:03d}.jpg").write_bytes(b"\xff\xd8" + bytes([i]) * 200)
    arc = ROOT / "incoming" / "[ABC] 测试图包.zip"
    r = subprocess.run(["/usr/bin/zip", "-r", "-P", "SecondPwd", str(arc), "测试图包"],
                       cwd=src, capture_output=True, text=True)
    print(f"造包 rc={r.returncode} size={arc.stat().st_size}")

    sent = []
    pipeline = Pipeline(db, cfg, notifier=lambda tid, text: sent.append(text))
    tid = db.create_task(source="test", file_name=arc.name, file_size=arc.stat().st_size,
                         local_path=str(arc), status="queued")
    pipeline.run(tid)

    task = db.get_task(tid)
    print(f"\n状态: {task['status']} / 作者: {task['author']} / 密码: {task['password']!r}")
    print(f"目标: {task['target_path']}")
    print("日志:")
    for line in db.logs(tid):
        print("   ", line["line"])
    print("通知:", sent)
    print("\n图库树:")
    for p in sorted(LIB.rglob("*")):
        print("   ", p.relative_to(LIB), "DIR" if p.is_dir() else f"{p.stat().st_size}B")

    ok = task["status"] == "done" and task["author"] == "ABC" and "ABC" in (task["target_path"] or "")
    # 重复发同一个包（新下载会落到新路径）-> merge 不覆盖
    arc_dup = ROOT / "incoming" / "[ABC] 测试图包 (1).zip"
    shutil.copy2(ROOT / "archives" / "ABC" / arc.name, arc_dup)
    tid2 = db.create_task(source="test", file_name=arc.name, file_size=arc_dup.stat().st_size,
                          local_path=str(arc_dup), status="queued")
    pipeline.run(tid2)
    t2 = db.get_task(tid2)
    print(f"\n重复包状态: {t2['status']} 目标: {t2['target_path']}")
    dup_ok = t2["status"] == "done"
    merged = list((LIB / "ABC").rglob("*.jpg"))
    print(f"重复包后 jpg 数量（应为 6，重名自动加后缀）: {len(merged)}")

    # 未知作者 -> 占位目录
    arc2 = ROOT / "incoming" / "无作者信息.zip"
    subprocess.run(["/usr/bin/zip", "-r", "-j", str(arc2), "测试图包/000.jpg"],
                   cwd=src, capture_output=True, text=True)
    tid3 = db.create_task(source="test", file_name=arc2.name, file_size=arc2.stat().st_size,
                          local_path=str(arc2), status="queued")
    pipeline.run(tid3)
    t3 = db.get_task(tid3)
    print(f"未知作者状态: {t3['status']} 作者: {t3['author']} 目标: {t3['target_path']}")

    # ---- 手工归档的保护：未解压 / 没有解压目录，都必须明确拒绝而不是崩 ----
    print("\n== 人工归档的边界 ==")
    tid4 = db.create_task(source="test", file_name="还在排队的包.zip", status="queued")
    rok, rinfo = pipeline.reassign(tid4, "某作者")
    print(f"  排队中指定作者 -> ok={rok} {rinfo}")
    # 2026-12-01 起：任意阶段都能指定作者；排队中只记录，不立刻落盘
    guard1 = rok is True and (db.get_task(tid4) or {}).get("author") == "某作者"

    tid5 = db.create_task(source="test", file_name="没有解压目录.zip", status="waiting")
    rok2, rinfo2 = pipeline.reassign(tid5, "某作者")
    print(f"  无解压目录 -> ok={rok2} {rinfo2}")
    # 没有素材时转回排队，作者保留，且不会凭空建目录
    guard2 = rok2 is True and (db.get_task(tid5) or {}).get("status") == "queued"
    guard3 = not (LIB / "某作者").exists()

    # ---- 重启恢复：中断的任务要被重新排队 ----
    print("\n== 重启后的任务恢复 ==")
    import asyncio
    from app.main import recover_pending

    db.update_task(tid4, status="downloading")
    tid6 = db.create_task(source="test", file_name="解压中断.zip", status="extracting")
    db.update_task(tid6, status="extracting")

    pushed: list[int] = []

    async def fake_put(x):
        pushed.append(x)

    ids = asyncio.run(recover_pending(db, fake_put))
    print(f"  恢复: {ids} / 入队: {pushed}")
    rec1 = set(ids) >= {tid4, tid6}
    rec2 = db.get_task(tid4)["status"] == "queued" and db.get_task(tid6)["status"] == "queued"
    rec3 = any("重启恢复" in (l["line"] or "") for l in db.logs(tid4))
    rec4 = sorted(pushed) == sorted(ids)

    print(f"\n结论: 主流程 {'PASS' if ok else 'FAIL'} / 重复包 {'PASS' if dup_ok else 'FAIL'}"
          f" / 归档边界 {'PASS' if (guard1 and guard2 and guard3) else 'FAIL'}"
          f" / 重启恢复 {'PASS' if (rec1 and rec2 and rec3 and rec4) else 'FAIL'}")
    return 0 if (ok and dup_ok and guard1 and guard2 and guard3 and rec1 and rec2 and rec3 and rec4) else 1


if __name__ == "__main__":
    sys.exit(main())
