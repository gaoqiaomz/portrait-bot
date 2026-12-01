"""验证 worker 里的策略：本地匹配上 -> 一次都不调模型；需要新建 -> 调一次。

不联网：把 llm._post 换成假实现，统计调用次数。
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parent / "llmflow"
LIB = ROOT / "library"
FAILS = 0


def check(name, cond, extra=""):
    global FAILS
    print(f"  [{'ok ' if cond else 'FAIL'}] {name} {extra}")
    if not cond:
        FAILS += 1


def build_cfg(call_on_new=True):
    (ROOT / "passwords.txt").write_text("nope\n", encoding="utf-8")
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
  zip_codepage: 936
  max_password_tries: 10
  keep_archive: false
organize:
  author_patterns:
    - name: "社团(作者)"
      regex: '^\\s*[\\[【（(][^\\[\\]【】]{{0,40}}[\\[【（(](?P<author>[^\\[\\]【】（）()]{{1,64}})[\\]】）)]'
    - name: "开头方括号"
      regex: '^\\s*[\\[【（(]\\s*(?P<author>[^\\[\\]【】（）()]{{1,64}}?)\\s*[\\]】）)]'
    - name: "作者 - 标题"
      regex: '^(?P<author>[^\\[\\]【】（）()\\-–—_]{{2,40}}?)\\s*[-–—]\\s+\\S'
  author_strip_suffix: ["pixiv"]
  author_aliases: {{}}
  fuzzy_threshold: 0.90
  auto_use_fuzzy: false
  unknown_author: "未识别作者"
  flatten_single_root: true
  on_conflict: "merge"
  library_match: true
  library_min_score: 80
llm:
  enabled: true
  base_url: https://fake.local/v1
  model: fake
  api_key_env: LLM_KEY_TEST
  max_candidates: 30
  timeout: 3
  call_on_new: {str(call_on_new).lower()}
  daily_limit: 50
web:
  host: 127.0.0.1
  port: 18089
  username: admin
  password: ""
""",
        encoding="utf-8",
    )
    os.environ["CONFIG_PATH"] = str(cfg_file)
    os.environ["LLM_KEY_TEST"] = "sk-test"
    from app.config import load_config
    return load_config()


def make_zip(name: str) -> Path:
    src = ROOT / "src"
    src.mkdir(parents=True, exist_ok=True)
    (src / "001.jpg").write_bytes(b"\xff\xd8" + b"x" * 200)
    arc = ROOT / "incoming" / name
    arc.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["/usr/bin/zip", "-q", "-j", str(arc), "001.jpg"],
                   cwd=src, capture_output=True)
    return arc


def main() -> int:
    shutil.rmtree(ROOT, ignore_errors=True)
    for d in (ROOT / "work", ROOT / "incoming", ROOT / "review", ROOT / "sess", LIB):
        d.mkdir(parents=True, exist_ok=True)
    for d in ("ABC", "痴猫ss", "Son Ye Eun"):
        (LIB / d).mkdir()

    cfg = build_cfg()
    cfg.ensure_dirs()
    from app import llm
    from app.db import DB
    from app.worker import Pipeline

    calls = []

    # 注意：模型是假的，固定回「Son Ye Eun」。这里只验证「有没有调、答案有没有被采纳」，
    # 不代表真实模型会这么判断（真实判断力要靠你自己的 key 跑一次才知道）。
    def fake_post(url, payload, key, timeout):
        user = payload["messages"][1]["content"]
        calls.append(user)
        # 文件名是韩文「손예은」，库里存的是英文写法「Son Ye Eun」，
        # 本地规则认不出，正是需要模型的一类情况
        return {"choices": [{"message": {"content":
                '{"folder": "Son Ye Eun", "new_author": "", "confidence": 91}'}}],
                "usage": {"prompt_tokens": 400, "completion_tokens": 20}}

    llm._post = fake_post
    llm._usage.update({"day": "", "count": 0, "tokens": 0})
    db = DB(Path(cfg.get("paths.db_path")))
    pipeline = Pipeline(db, cfg)

    def run(name):
        arc = make_zip(name)
        tid = db.create_task(source="test", file_name=arc.name,
                             file_size=arc.stat().st_size,
                             local_path=str(arc), status="queued")
        pipeline.run(tid)
        return tid, db.get_task(tid)

    print("== 1. 方括号命中且库里有同名目录 ==")
    before = len(calls)
    tid, t = run("[ABC] 夏天.zip")
    check("状态 done", t["status"] == "done", f"{t['status']} {t.get('error') or ''}")
    check("作者 ABC", t["author"] == "ABC", str(t["author"]))
    check("没有调用模型", len(calls) == before, f"调了 {len(calls) - before} 次")
    check("日志写明不调用", any("不调用大模型" in (l["line"] or "") for l in db.logs(tid)))

    print("== 2. 无方括号，但库里有同名前缀目录 ==")
    before = len(calls)
    tid, t = run("痴猫ss NO.004 信浓 相融一梦 [127P].zip")
    check("状态 done", t["status"] == "done", f"{t['status']} {t.get('error') or ''}")
    check("作者 痴猫ss", t["author"] == "痴猫ss", str(t["author"]))
    check("仍然没有调用模型", len(calls) == before, f"调了 {len(calls) - before} 次")

    print("== 3. 库里没有半点线索，需要新建 ==")
    before = len(calls)
    tid, t = run("손예은 Hacker B [94P-1.78GB].zip")
    check("调用了模型", len(calls) == before + 1, f"调了 {len(calls) - before} 次")
    check("采纳模型答案", t["author"] == "Son Ye Eun", str(t["author"]))
    check("落到已有目录", "Son Ye Eun" in (t["target_path"] or ""), str(t["target_path"]))
    check("日志标注来源", any("大模型选择" in (l["line"] or "") for l in db.logs(tid)))

    print("== 4. 模型给新名字，但库里已有近似目录 -> 复用，不新建 ==")
    def fake_new(url, payload, key, timeout):
        calls.append(payload["messages"][1]["content"])
        return {"choices": [{"message": {"content":
                '{"folder": "", "new_author": "痴猫SS", "confidence": 77}'}}],
                "usage": {"prompt_tokens": 400, "completion_tokens": 20}}
    llm._post = fake_new
    before = len(calls)
    tid, t = run("完全陌生的包名 ABCDE.zip")
    check("调用了模型", len(calls) == before + 1, f"调了 {len(calls) - before} 次")
    check("复用已有目录而非新建", t["author"] == "痴猫ss", str(t["author"]))
    names = [d.name for d in LIB.iterdir() if d.is_dir()]
    check("目录里没有多出 痴猫SS", "痴猫SS" not in names, str(sorted(names)))

    print("== 5. 关掉 call_on_new 后，新建也不问模型 ==")
    cfg2 = build_cfg(call_on_new=False)
    cfg2.ensure_dirs()
    calls.clear()
    db2 = DB(Path(cfg2.get("paths.db_path")))
    pipeline2 = Pipeline(db2, cfg2)
    arc = make_zip("又一个陌生包.zip")
    tid = db2.create_task(source="test", file_name=arc.name,
                          file_size=arc.stat().st_size,
                          local_path=str(arc), status="queued")
    pipeline2.run(tid)
    t = db2.get_task(tid)
    check("没有调用模型", len(calls) == 0, f"调了 {len(calls)} 次")
    check("仍然完成（用了规则/兜底作者）", t["status"] in ("done", "waiting"),
          f"{t['status']} author={t['author']}")

    print(f"\n结论：{'全部通过' if FAILS == 0 else f'{FAILS} 项失败'}")
    return 0 if FAILS == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
