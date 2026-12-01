"""WebUI 冒烟测试：启动服务并访问各页面/接口。"""
import io
import json
import re
import tarfile
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import os

ROOT = Path(__file__).resolve().parent / "e2e"
os.environ["CONFIG_PATH"] = str(ROOT / "config.yaml")

import uvicorn  # noqa: E402
from app.config import load_config  # noqa: E402
from app.db import DB  # noqa: E402
from app.web import create_app  # noqa: E402
from app.worker import Pipeline  # noqa: E402

BASE = "http://127.0.0.1:18081"


def start() -> uvicorn.Server:
    cfg = load_config()
    db = DB(Path(cfg.get("paths.db_path")))
    pipeline = Pipeline(db, cfg)
    app = create_app(db, cfg, pipeline, None)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=18081, log_level="warning"))
    threading.Thread(target=srv.run, daemon=True).start()
    for _ in range(50):
        time.sleep(0.1)
        try:
            urllib.request.urlopen(BASE + "/healthz", timeout=1)
            return srv
        except Exception:  # noqa: BLE001
            continue
    raise SystemExit("web 起不来")


def get(path: str) -> tuple[int, str]:
    with urllib.request.urlopen(BASE + path, timeout=5) as r:
        return r.status, r.read().decode("utf-8", "replace")


def post(path: str, data: dict) -> tuple[int, dict]:
    body = "&".join(f"{k}={urllib.parse.quote(str(v))}" for k, v in data.items()).encode()
    req = urllib.request.Request(BASE + path, data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, json.loads(r.read().decode())


def post_form(path: str, data: dict) -> tuple[int, str]:
    """表单提交，跟随 303 跳转，返回落地页 HTML。"""
    body = "&".join(f"{k}={urllib.parse.quote(str(v))}" for k, v in data.items()).encode()
    req = urllib.request.Request(BASE + path, data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, r.read().decode("utf-8", "replace")


def post_file(path: str, field: str, filename: str, content: bytes,
              ctype: str = "application/gzip") -> tuple[int, str]:
    """multipart/form-data 上传，跟随 303。"""
    boundary = "----wbtestboundary"
    head = (f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; '
            f'filename="{filename}"\r\nContent-Type: {ctype}\r\n\r\n').encode()
    body = head + content + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(BASE + path, data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.status, r.read().decode("utf-8", "replace")


def make_pkg(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mtime = int(time.time())
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def main() -> int:
    srv = start()
    fails = 0

    def check(name, cond, extra=""):
        nonlocal fails
        print(f"  [{'ok ' if cond else 'FAIL'}] {name} {extra}")
        if not cond:
            fails += 1

    code, html = get("/")
    check("/ 首页", code == 200 and "任务看板" in html and "测试图包" in html, f"len={len(html)}")
    # 回归（2026-11-27）：待办卡片的「重新处理」在 #rows 之外，事件必须委托到 document，
    # 之前只绑在列表上，移动端点那个按钮没有任何反应
    check("待办按钮的事件委托没退回列表内",
          "document.addEventListener('click'" in html and "list.addEventListener('click'" not in html)
    check("轮询不再无脑重写行内文本",
          "meta.dataset.sig !== sig" in html)
    # 回归（2026-11-27）：待办卡片的「重新处理」在 #rows 之外，事件必须委托到 document，
    # 之前只绑在列表上，移动端点那个按钮没有任何反应
    check("待办按钮的事件委托没退回列表内",
          "document.addEventListener('click'" in html and "list.addEventListener('click'" not in html)
    check("轮询不再无脑重写行内文本",
          "meta.dataset.sig !== sig" in html)

    code, html = get("/rules")
    check("/rules", code == 200 and "规则试算" in html and "开头方括号" in html)

    code, html = get("/task/1")
    check("/task/1", code == 200 and "日志" in html and "归档位置" in html)

    code, raw = get("/api/tasks")
    d = json.loads(raw)
    check("/api/tasks", code == 200 and len(d["tasks"]) >= 3, f"tasks={len(d['tasks'])} stats={d['stats']}")

    code, d = post("/api/preview", {"name": "[社团 (ABC)] 夏の思い出.zip"})
    check("/api/preview 社团", d["author"] == "ABC" and d["how"] == "exact", f"{d}")

    code, d = post("/api/preview", {"name": "[新作者XYZ] 图包.zip"})
    check("/api/preview 新作者", d["author"] == "新作者XYZ" and d["how"] == "new",
          f"target={d['target']}")

    code, d = post("/api/preview", {"name": "没有任何线索.zip"})
    check("/api/preview 无作者", d["author"] is None)

    code, raw = get("/api/config")
    c = json.loads(raw)
    check("/api/config", c["library_root"].endswith("library") and c["passwords_count"] == 2, c)

    code, html = get("/passwords")
    check("/passwords 页面", code == 200 and "密码本" in html and "<textarea" in html,
          f"len={len(html)}")

    code, html = post_form("/passwords", {"content": "# 注释行\nnewpass1\n\nnewpass2\nnewpass2\n"})
    check("保存后回到页面并提示", code == 200 and "已保存" in html)
    pwd_file = ROOT / "passwords.txt"
    text = pwd_file.read_text(encoding="utf-8")
    check("文件内容已写入", "newpass1" in text and "注释行" in text)
    check("生成了 .bak 备份", (ROOT / "passwords.txt.bak").exists())

    code, raw = get("/api/config")
    eff = json.loads(raw)["passwords_count"]
    check("生效条数去注释/去空行/去重", eff == 2, f"生效 {eff} 条（newpass1、newpass2）")

    # ---------- 大模型设置页 ----------
    code, html = get("/llm")
    check("/llm 页面", code == 200 and "大模型仲裁" in html and 'name="api_key"' in html,
          f"len={len(html)}")
    check("导航里有大模型入口", 'href="/llm"' in html)

    cfg_file = ROOT / "config.yaml"
    before_txt = cfg_file.read_text(encoding="utf-8")

    code, html = post_form("/llm", {
        "enabled": "1", "base_url": "https://api.example.com/v1", "model": "gpt-4o-mini",
        "api_key": "sk-test-abcdef123456", "max_candidates": "25", "call_on_new": "1",
        "daily_limit": "50", "timeout": "15",
    })
    check("保存后回到页面并提示", code == 200 and "已保存" in html)

    after_txt = cfg_file.read_text(encoding="utf-8")
    check("接口地址写入", "https://api.example.com/v1" in after_txt)
    check("模型名写入", "gpt-4o-mini" in after_txt)
    check("其他段没被冲掉", "author_patterns" in after_txt and "unknown_author" in after_txt)
    check("llm 段只有一个", after_txt.count("\nllm:") == 1, f"出现 {after_txt.count(chr(10) + 'llm:')} 次")

    keyf = Path(json.loads(get("/api/config")[1]).get("llm_key_file") or "/nonexistent")
    code, raw = get("/llm")
    check("页面显示密钥已配置（打码）", "sk-tes" in raw and "sk-test-abcdef123456" not in raw)

    # 再存一次：应该原地改，不重复加段
    code, html = post_form("/llm", {
        "enabled": "1", "base_url": "https://api.example.com/v1", "model": "deepseek-flash",
        "max_candidates": "30", "call_on_new": "1", "daily_limit": "200", "timeout": "20",
    })
    again = cfg_file.read_text(encoding="utf-8")
    check("二次保存不重复加段", again.count("\nllm:") == 1)
    check("二次保存改了模型名", "deepseek-flash" in again)
    check("留空不会清掉密钥", "sk-tes" in get("/llm")[1])

    # 非法地址要拦住
    code, html = post_form("/llm", {"enabled": "1", "base_url": "api.example.com",
                                    "model": "x", "api_key": "k1234567890"})
    check("非法地址被拒绝", "必须以 http" in html, html[html.find("⚠️"):][:60] if "⚠️" in html else "")

    # 启用但没密钥也要拦住
    post_form("/llm", {"model": "m1", "clear_key": "1", "base_url": "https://a.com/v1"})
    code, html = post_form("/llm", {"enabled": "1", "base_url": "https://a.com/v1", "model": "m1"})
    check("启用但无密钥被拒绝", "没有可用的 API Key" in html)

    # 测试按钮的接口（模型调用换成假的，不联网）
    from app import llm as llm_mod
    orig_choose = llm_mod.choose
    llm_mod.choose = lambda f, c, cfg, log=None, api_key=None: {
        "folder": (c[0] if c else ""), "new_author": "", "confidence": 88,
        "usage": {"prompt": 400, "completion": 20}}
    try:
        post_form("/llm", {"enabled": "1", "base_url": "https://a.com/v1", "model": "m1",
                           "api_key": "sk-test-abcdef123456"})
        code, d = post("/api/llm/test", {})
        check("/api/llm/test 返回结果",
              code == 200 and d.get("ok") and d["answer"]["confidence"] == 88, str(d)[:90])
        check("回显测的模型", d.get("model") == "m1", str(d.get("model")))

        # 表单里填的值优先，不用先保存
        code, d2 = post("/api/llm/test", {"model": "临时模型", "base_url": "https://b.com/v1"})
        check("测试用表单当前值", d2.get("ok") and d2["model"] == "临时模型"
              and d2["base_url"] == "https://b.com/v1", f"{d2.get('model')} {d2.get('base_url')}")
        check("测试不改已保存的配置", "临时模型" not in cfg_file.read_text(encoding="utf-8"))

        # 未启用也能测（先测通再启用才合理）
        post_form("/llm", {"base_url": "https://a.com/v1", "model": "m1"})  # 不带 enabled
        code, d3 = post("/api/llm/test", {})
        check("未启用也能测试", d3.get("ok") and d3.get("enabled") is False, str(d3)[:80])

        # 没密钥要给出可操作的提示
        post_form("/llm", {"base_url": "https://a.com/v1", "model": "m1", "clear_key": "1"})
        import os as _os
        _os.environ.pop("LLM_API_KEY", None)
        try:
            code, d4 = post("/api/llm/test", {})
        except urllib.error.HTTPError as e:
            d4 = json.loads(e.read().decode())
            code = e.code
        check("没密钥时提示去填", code == 400 and "填一个" in d4.get("note", ""), str(d4)[:90])
    finally:
        llm_mod.choose = orig_choose

    # 恢复成启用 + 有密钥的状态，供后面检查 /api/config
    post_form("/llm", {"enabled": "1", "base_url": "https://a.com/v1", "model": "m1",
                       "api_key": "sk-test-abcdef123456"})

    code, raw = get("/api/config")
    c2 = json.loads(raw)
    check("/api/config 带大模型信息",
          c2["llm_enabled"] is True and c2["llm_key_source"] == "file"
          and c2["llm_key_file"].endswith("llm.key"),
          f"enabled={c2['llm_enabled']} src={c2['llm_key_source']} file={c2['llm_key_file']}")

    code, html = get("/rules")
    check("其他页面仍正常", code == 200 and "规则试算" in html)

    # ---------- 归档接口：不该 500，也不该返回 HTML ----------
    from app.db import DB as _DB
    _db = _DB(ROOT / "tasks.db")
    tq = _db.create_task(source="test", file_name="排队中的包.zip", status="queued")
    code, d = post(f"/api/task/{tq}/author", {"author": "某人"})
    check("排队中归档：HTTP 正常且是 JSON", code == 200 and isinstance(d, dict), str(code))
    # 2026-12-01 起：任意阶段都能指定作者。排队中只是记下来（deferred），不立刻落盘
    check("排队中归档：记录作者并返回 deferred",
          d.get("ok") is True and d.get("action") == "deferred"
          and (_db.get_task(tq) or {}).get("author") == "某人", str(d)[:100])

    tr = _db.create_task(source="test", file_name="没有解压目录.zip", status="waiting")
    code, d = post(f"/api/task/{tr}/author", {"author": "某人"})
    check("没有解压内容：转回排队而不是报错",
          d.get("ok") is True and d.get("action") == "queued"
          and (_db.get_task(tr) or {}).get("status") == "queued", str(d)[:100])

    tb = _db.create_task(source="test", file_name="非法名.zip", status="queued")
    code, d = post(f"/api/task/{tb}/author", {"author": "a/b"})
    check("非法作者名被拒（带 200 与可读原因）",
          d.get("ok") is False and "目录名" in d.get("info", ""), str(d)[:100])

    try:
        code, d = post("/api/task/999999/author", {"author": "某人"})
    except urllib.error.HTTPError as e:
        code, d = e.code, json.loads(e.read().decode("utf-8", "replace") or "{}")
    check("任务不存在返回 404", code == 404 and d.get("action") == "not_found", str(code))

    try:
        code, d = post("/api/task/999999/retry", {})
    except urllib.error.HTTPError as e:
        code, d = e.code, json.loads(e.read().decode())
    check("任务不存在：404 + JSON", code == 404 and d.get("ok") is False, str(d)[:60])

    # ---------- 更新页（已改为只读说明，不再有上传/应用） ----------
    code, html = get("/update")
    check("/update 页面可进", code == 200, f"len={len(html)}")
    check("说明是「宿主重建镜像」", "在宿主重建镜像" in html and "update.sh" in html)
    check("给出了完整命令", "tar xzf" in html and "cp -rf" in html)
    check("不再有上传表单", 'enctype="multipart/form-data"' not in html)
    check("列出了容器里的模板", "base.html" in html, html[html.find("模板"):][:80])

    try:
        code, _ = post_file("/update/upload", "file", "x.tar.gz", b"xx")
    except urllib.error.HTTPError as e:
        code = e.code
    check("上传接口已移除", code in (404, 405), str(code))

    code, raw = get("/api/update/diag")
    diag = json.loads(raw)
    check("/api/update/diag 可用", code == 200 and diag.get("ok") is True, str(diag)[:70])
    check("自检标明模式", "镜像构建" in diag.get("mode", ""), diag.get("mode", ""))
    check("自检有代码目录与模板", "code_dir" in diag and isinstance(diag.get("templates"), list))

    # ---------- 出错时要有可读原因，而不是一句 Internal Server Error ----------
    import jinja2
    from app import web as web_mod
    orig_tpl = web_mod.templates.get_template
    web_mod.templates.get_template = lambda name, *a, **k: (_ for _ in ()).throw(
        jinja2.TemplateNotFound(name))
    try:
        try:
            code, page = get("/rules")
        except urllib.error.HTTPError as e:
            code, page = e.code, e.read().decode("utf-8", "replace")
    finally:
        web_mod.templates.get_template = orig_tpl
    check("模板缺失返回 500 但可读", code == 500 and "模板文件缺失" in page, str(code))
    code2, up = get("/update")
    check("/update 不依赖模板（模板全废也能进）",
          code2 == 200 and "重建镜像" in up, str(code2))
    check("错误页给出下一步", "重新部署 app/" in page, page[page.find("模板文件缺失"):][:60])

    # ---------- YAML 段编辑（保注释、不越界） ----------
    from app import settings as st
    t = "a: 1\nb:\n  c: 2\n"
    r = st.update_block(t, "llm", {"enabled": True, "base_url": "https://x/v1"})
    check("没有 llm 段时追加", "llm:" in r and "a: 1" in r and "enabled: true" in r, r.replace("\n", " | "))

    t2 = "llm:\n  enabled: false   # 开关\n  model: old  # 注释\nz: 9\n"
    r2 = st.update_block(t2, "llm", {"enabled": True, "model": "new"})
    check("保留行内注释", "# 开关" in r2 and "# 注释" in r2, r2.replace("\n", " | "))
    check("值被替换", "enabled: true" in r2 and "model: new" in r2)
    check("不越界改后面段", r2.strip().endswith("z: 9"))
    check("不产生多余空行", "\n\n" not in r2, r2.replace("\n", " | "))

    srv.should_exit = True
    print(f"\n结论：{'全部通过' if fails == 0 else f'{fails} 项失败'}")
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
