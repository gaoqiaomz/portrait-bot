"""WebUI：任务看板 / 详情 / 规则试算 / 密码本。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import os
import traceback
import shutil
import time
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Form, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import (HTMLResponse, JSONResponse, PlainTextResponse,
                               RedirectResponse)
from fastapi.templating import Jinja2Templates
from jinja2 import TemplateNotFound

from . import llm, organize, settings
from .updater import Updater
from .config import Config
from .worker import human_size

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

STATUS_LABEL = {
    "queued": "排队",
    "collecting": "收集中",
    "downloading": "下载中",
    "extracting": "解压中",
    "organizing": "归档中",
    "waiting": "待确认",
    "waiting_volumes": "等待分卷",
    "merged": "已并入",
    "done": "完成",
    "failed": "失败",
    "skipped": "跳过",
    "cancelled": "已取消",
}


def fmt_ts(ts: float | None) -> str:
    if not ts:
        return "-"
    return time.strftime("%m-%d %H:%M:%S", time.localtime(ts))


def create_app(db, cfg, pipeline, tg=None) -> FastAPI:
    app = FastAPI(title="Portrait Bot", docs_url=None, redoc_url=None)
    _static = BASE_DIR / "static"
    if _static.is_dir():
        app.mount("/static", StaticFiles(directory=str(_static)), name="static")
    app.state.db = db
    app.state.cfg = cfg
    app.state.pipeline = pipeline

    templates.env.filters["hsize"] = human_size
    templates.env.filters["ts"] = fmt_ts
    templates.env.globals["status_label"] = STATUS_LABEL

    # 启动时检查模板是否齐全：缺了会立刻在 docker logs 里喊一声，
    # 而不是等用户点进某个页面才 500（真实踩过：web.py 更新了、templates 没跟上）
    _required = ("base.html", "index.html", "task.html", "rules.html",
                 "passwords.html", "llm.html", "update.html", "config.html")
    _missing = [t for t in _required if not (BASE_DIR / "templates" / t).exists()]
    if _missing:
        print(f"[web] ⚠️ 模板缺失 {_missing}（目录 {BASE_DIR / 'templates'}）"
              f"，对应页面会报错；请重新部署整个 app/ 目录", flush=True)

    user = cfg.get("web.username", "admin")
    password = cfg.get("web.password", "") or ""

    def _page(request: Request, name: str, ctx: dict):
        """渲染页面。模板缺失或上下文出错时给一句能看懂的话 + 下一步。"""
        try:
            return templates.TemplateResponse(request, name, ctx)
        except TemplateNotFound as e:
            print(f"[web] 模板缺失：{e}（{request.url.path}）", flush=True)
            return HTMLResponse(_err_page(
                request.url.path,
                f"模板文件缺失：{e}",
                "说明 app/templates 没同步完整（镜像里有、磁盘上缺）。"
                "重新部署 app/ 即可；/api/update/diag 能看到现有模板清单。"), status_code=500)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return HTMLResponse(_err_page(
                request.url.path, f"{type(e).__name__}: {e}",
                "这是页面渲染时的错误，完整堆栈已写进容器日志：docker logs portrait-bot --tail=60"),
                status_code=500)

    def _err_page(path: str, msg: str, hint: str) -> str:
        return (
            "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<title>出错了</title><style>body{background:#0e1116;color:#e6e9ef;"
            "font:14px/1.7 -apple-system,'PingFang SC',sans-serif;padding:40px;max-width:860px;"
            "margin:0 auto}pre{background:#0b0e13;border:1px solid #262c36;border-radius:8px;"
            "padding:12px;overflow:auto;font-size:12px;color:#f85149;white-space:pre-wrap}"
            "a{color:#4f9cf9}</style></head><body><h2>这一页出错了</h2>"
            f"<p><b>{path}</b></p><pre>{msg}</pre><p>{hint}</p>"
            "<p><a href='/'>返回看板</a> · <a href='/api/update/diag'>更新自检</a></p></body></html>")


    def _update_html(c: dict) -> str:
        st, pkgs, enabled = c["state"], c["packages"], c["enabled"]
        msg, err = c.get("msg") or "", c.get("err") or ""

        def esc(x) -> str:
            return (str(x if x is not None else "")
                    .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                    .replace('"', "&quot;"))

        def hsize(n) -> str:
            try:
                n = float(n or 0)
            except (TypeError, ValueError):
                n = 0
            for unit in ("B", "KB", "MB", "GB"):
                if n < 1024 or unit == "GB":
                    return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
                n /= 1024
            return f"{n:.1f}GB"

        rows = ""
        for p in pkgs:
            mark = ('<span class="badge s-waiting">是</span>'
                    if (p.get("has_dockerfile") or p.get("has_requirements")) else '<span class="dim">否</span>')
            action = (f'<form method="post" action="/update/apply" style="display:inline" '
                      f'onsubmit="return confirm(\'应用后容器会自动重启，确定？\')">'
                      f'<input type="hidden" name="name" value="{esc(p["name"])}">'
                      f'<button class="btn pri" type="submit">应用并重启</button></form>'
                      if p.get("ok") else '<span class="dim">结构不完整</span>')
            rows += (f'<tr><td class="mono">{esc(p["name"])}'
                     f'<div class="dim" style="font-size:11px">{esc(p.get("source"))}</div></td>'
                     f'<td class="dim">{esc(p.get("at"))}</td><td>{esc(p.get("files"))}</td>'
                     f'<td class="dim">{hsize(p.get("size"))}</td><td>{mark}</td>'
                     f'<td style="text-align:right">{action}</td></tr>')
        table = (f'<table><thead><tr><th>包</th><th>上传时间</th><th>文件</th><th>大小</th>'
                 f'<th>含构建文件</th><th></th></tr></thead><tbody>{rows}</tbody></table>'
                 ) if rows else '<div class="dim">还没有上传过更新包。</div>'

        if st["applied"]:
            head = (f'<span class="badge s-waiting">已应用热更新</span>'
                    f'<span class="chip">来源 <b>{esc(st["source"])}</b></span>'
                    f'<span class="chip">文件 <b>{esc(st["files"])}</b></span>'
                    f'<span class="chip">应用时间 <b>{esc(st["applied_at"])}</b></span>')
            rollback = ('<form method="post" action="/update/rollback" style="margin-top:10px" '
                        'onsubmit="return confirm(\'回滚会删除已应用的更新包并重启容器，确定？\')">'
                        '<button class="btn" type="submit">回滚到镜像版本</button>'
                        '<span class="dim" style="font-size:12px;margin-left:8px">'
                        '删掉更新包 → 重启 → 回到镜像里的代码</span></form>')
        else:
            head = '<span class="badge s-done">镜像自带版本</span>'
            rollback = ""

        banner = ""
        if msg:
            banner += f'<div class="card" style="border-color:#1d5a33;background:#12351f;color:#3fb950">{esc(msg)}</div>'
        if err:
            banner += f'<div class="card" style="border-color:#6e2427;background:#2a1416;color:#f85149">⚠️ {esc(err)}</div>'
        if not enabled:
            banner += ('<div class="card" style="border-color:#6e2427;background:#2a1416">'
                       '更新功能已关闭：config.yaml 里 update.enabled: false</div>')

        return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>更新 · Portrait Bot</title>
<style>
 body{{margin:0;background:#0e1116;color:#e6e9ef;font:14px/1.6 -apple-system,"PingFang SC",sans-serif}}
 .wrap{{max-width:1000px;margin:0 auto;padding:22px 18px 60px}}
 a{{color:#4f9cf9;text-decoration:none}} a:hover{{text-decoration:underline}}
 .nav{{display:flex;gap:14px;font-size:13px;margin-bottom:16px}} .nav a{{color:#8b95a5}} .nav a.on{{color:#e6e9ef}}
 .card{{background:#161a21;border:1px solid #262c36;border-radius:10px;padding:16px;margin-bottom:16px}}
 .chip{{background:#161a21;border:1px solid #262c36;border-radius:8px;padding:2px 9px;font-size:12px;color:#8b95a5;margin-left:6px}}
 .chip b{{color:#e6e9ef}}
 .badge{{display:inline-block;padding:1px 8px;border-radius:20px;font-size:12px;border:1px solid transparent}}
 .s-done{{color:#3fb950;background:#12351f;border-color:#1d5a33}}
 .s-waiting{{color:#d29922;background:#33270c;border-color:#5e4a15}}
 .mono{{font-family:ui-monospace,Menlo,monospace;font-size:12px}} .dim{{color:#8b95a5}}
 .btn{{background:#1c2129;border:1px solid #262c36;color:#e6e9ef;border-radius:7px;padding:5px 10px;font-size:12px;cursor:pointer}}
 .btn:hover{{background:#222833}} .btn.pri{{background:#1b4a86;border-color:#2a63a8}}
 table{{width:100%;border-collapse:collapse;font-size:13px}}
 th{{text-align:left;color:#8b95a5;font-weight:500;padding:8px;border-bottom:1px solid #262c36}}
 td{{padding:8px;border-bottom:1px solid #1e242c;vertical-align:top}}
 .kv div{{padding:4px 0;border-bottom:1px dashed #232932}}
 .kv span{{color:#8b95a5;display:inline-block;min-width:88px}}
</style></head><body><div class="wrap">
<div class="nav">
 <a href="/">任务看板</a><a href="/rules">规则试算</a><a href="/passwords">密码本</a>
 <a href="/llm">大模型</a><a href="/update" class="on">更新</a><a href="/api/config" target="_blank">配置</a>
</div>
{banner}
<div class="card"><div style="margin-bottom:10px"><b>当前代码版本</b> {head}</div>{rollback}</div>
<div class="card">
 <div style="margin-bottom:10px"><b>上传更新包</b>
  <span class="dim" style="font-size:12px;margin-left:8px">.tar.gz / .tgz / .tar，上限 {st["max_mb"]}MB</span></div>
 <form method="post" action="/update/upload" enctype="multipart/form-data">
  <input type="file" name="file" accept=".gz,.tgz,.tar"
    style="background:#0b0e13;border:1px solid #262c36;color:#e6e9ef;border-radius:7px;padding:8px 10px;font-size:13px;width:100%;max-width:460px">
  <div style="margin-top:12px"><button class="btn pri" type="submit">上传并检查</button>
   <span class="dim" style="font-size:12px;margin-left:8px">只校验结构，不改任何东西</span></div>
 </form>
</div>
<div class="card"><div style="margin-bottom:10px"><b>已上传的包</b></div>{table}</div>
<div class="card">
 <div class="dim" style="margin-bottom:10px">这是什么机制（重要）</div>
 <div class="kv">
  <div><span>做的事</span>把包里的 <span class="mono">app/</span> 解到数据盘，重启后叠加到 <span class="mono">/app/app</span></div>
  <div><span>不是</span>不执行 <span class="mono">docker build</span>——容器内没有 docker 权限，也不该有</div>
  <div><span>会不会丢</span>不会。镜像里留了原始代码，每次启动先还原再叠加，重建容器/NAS 重启都还在</div>
  <div><span>能改什么</span><span class="mono">app/</span> 下的 Python 和模板</div>
  <div><span>不能改</span><span class="mono">Dockerfile</span> / <span class="mono">requirements.txt</span> / 系统依赖</div>
  <div><span>存储位置</span><span class="mono">{esc(st["root"])}</span>（宿主机 <span class="mono">./data/updates</span>）</div>
 </div>
 <div class="dim" style="margin-top:10px;font-size:12px">
  包里含 Dockerfile 或 requirements.txt 时页面会标出来——那种情况依赖层不会变，
  正确做法是到宿主 <span class="mono">cd /volume1/docker/portrait-bot &amp;&amp; bash update.sh</span>。
 </div>
</div>
</div></body></html>"""

    @app.exception_handler(Exception)
    async def on_unhandled(request: Request, exc: Exception):
        tb = traceback.format_exc()
        print(f"[web] {request.method} {request.url.path} 未捕获异常\n{tb}", flush=True)
        msg = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, TemplateNotFound):
            msg = (f"模板文件缺失：{exc}\n"
                   f"说明 app/templates 没同步完整（镜像里有、磁盘上缺），"
                   f"重新部署 app/ 即可。到 /api/update/diag 可以看现有模板清单。")
        if request.url.path.startswith(("/api/", "/update/")):
            return JSONResponse({"ok": False, "info": msg}, status_code=500)
        body = (
            "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<title>出错了</title><style>body{background:#0e1116;color:#e6e9ef;"
            "font:14px/1.7 -apple-system,'PingFang SC',sans-serif;padding:40px;max-width:860px;"
            "margin:0 auto}pre{background:#0b0e13;border:1px solid #262c36;border-radius:8px;"
            "padding:12px;overflow:auto;font-size:12px;color:#f85149}a{color:#4f9cf9}</style></head>"
            "<body><h2>这一页出错了</h2>"
            f"<p><b>{request.url.path}</b></p>"
            f"<pre>{msg}</pre>"
            "<p>完整堆栈已写进容器日志：</p>"
            "<pre>docker logs portrait-bot --tail=60</pre>"
            "<p><a href='/'>返回看板</a> · <a href='/api/update/diag'>更新自检</a></p>"
            "</body></html>"
        )
        return HTMLResponse(body, status_code=500)

    def _token() -> str:
        """登录 Cookie 的签名。跟着密码走，改密码后旧 Cookie 自动失效。"""
        return hmac.new(password.encode("utf-8"), f"pb-auth|{user}".encode("utf-8"),
                        hashlib.sha256).hexdigest()

    def _is_api(path: str) -> bool:
        return path.startswith(("/api/", "/update/"))

    @app.middleware("http")
    async def basic_auth(request: Request, call_next):
        if (not password or request.url.path == "/healthz"
                or request.url.path.startswith("/static/")):
            return await call_next(request)

        # 1) Cookie（页面加载后由第一次 Basic 登录种下）
        #    为什么要有它：Basic 凭据由浏览器缓存，fetch/XHR 并不保证带上，
        #    表现为点按钮时突然弹"请输入账号密码"。Cookie 是 fetch 默认会带的。
        got = request.cookies.get("pb_auth", "")
        if got and hmac.compare_digest(got, _token()):
            return await call_next(request)

        # 2) HTTP Basic（curl / 脚本 / 第一次访问）
        header = request.headers.get("authorization", "")
        if header.startswith("Basic "):
            try:
                raw = base64.b64decode(header[6:]).decode("utf-8", "replace")
                u, _, p = raw.partition(":")
                if u == user and p == password:
                    resp = await call_next(request)
                    resp.set_cookie("pb_auth", _token(), max_age=30 * 86400,
                                    httponly=True, samesite="lax", path="/")
                    return resp
            except Exception:  # noqa: BLE001
                pass

        # API 请求不返回 WWW-Authenticate：否则浏览器会弹原生登录框，
        # 而这里是前端 JS 该处理的情况（提示刷新即可）。
        if _is_api(request.url.path):
            return JSONResponse({"ok": False, "info": "登录已过期，请刷新页面重新登录"},
                                status_code=401)
        return PlainTextResponse("需要登录", status_code=401,
                                 headers={"WWW-Authenticate": 'Basic realm="portrait-bot"'})

    # ---------- 页面 ----------
    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        tasks = db.list_tasks(80)
        env = await asyncio.to_thread(organize.library_report, cfg)
        return _page(request, "index.html", {
            "tasks": tasks,
            "stats": db.stats(),
            "cfg": cfg,
            "env": env,
            "lib_exists": env["exists"],
        })

    @app.get("/api/env")
    async def api_env():
        """图库体检：uid、属主、能不能新建目录。"""
        return JSONResponse(await asyncio.to_thread(organize.library_report, cfg))

    @app.get("/task/{tid}", response_class=HTMLResponse)
    async def task_page(request: Request, tid: int):
        task = db.get_task(tid)
        if not task:
            return PlainTextResponse("任务不存在", status_code=404)
        logs = db.logs(tid, 400)
        files: list[tuple[str, int]] = []
        # 注意：Path("") 是当前目录，会把 /app 当成"解压内容"列出来。
        # 必须先判空再用，否则失败任务会显示一堆 app/*.py。
        raw = (task.get("extract_dir") or "").strip()
        ex = Path(raw) if raw else None
        if ex and ex.is_dir():
            for p in sorted(ex.rglob("*"))[:400]:
                if p.is_file():
                    files.append((str(p.relative_to(ex)), p.stat().st_size))
        return _page(request, "task.html", {
            "task": task, "logs": logs, "files": files,
            "cfg": cfg, "status": task["status"],
        })

    @app.get("/rules", response_class=HTMLResponse)
    async def rules_page(request: Request):
        return _page(request, "rules.html", {
            "patterns": cfg.get("organize.author_patterns", []),
            "cfg": cfg,
        })

    # ---------- API ----------
    @app.get("/healthz", response_class=PlainTextResponse)
    async def healthz():
        return "ok"

    # ---------- 密码本 ----------
    def _pwd_file() -> Path:
        return Path(str(cfg.get("paths.passwords_file", "/config/passwords.txt")))

    @app.get("/passwords", response_class=HTMLResponse)
    async def passwords_page(request: Request, saved: int = 0):
        p = _pwd_file()
        raw = p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""
        # 用 cfg.passwords() 的口径统计，和实际会试的一致
        effective = cfg.passwords()
        return _page(request, "passwords.html", {
            "raw": raw,
            "path": str(p),
            "total": len(effective),
            "limit": int(cfg.get("extract.max_password_tries", 500)),
            "saved": bool(saved),
            "writable": os.access(p.parent, os.W_OK) if p.parent.exists() else False,
            "cfg": cfg,
        })

    @app.post("/passwords")
    async def passwords_save(content: str = Form("")):
        p = _pwd_file()
        p.parent.mkdir(parents=True, exist_ok=True)
        text = content.replace("\r\n", "\n").replace("\r", "\n")
        if p.exists():
            try:
                shutil.copy2(p, p.with_name(p.name + ".bak"))
            except OSError:
                pass
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, p)
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
        return RedirectResponse("/passwords?saved=1", status_code=303)

    # ---------- 更新信息（只读）----------
    # 2026-11 起关闭「热更新」：容器内没有 docker 权限，靠叠加文件更新一旦和镜像
    # 版本不同步，就会出现「有的文件新、有的旧」，整站 500 且极难排查。
    # 现在代码只来自镜像，更新一律在宿主执行 bash update.sh。
    updater = Updater(cfg)

    @app.get("/api/update/diag")
    async def api_update_diag():
        try:
            return JSONResponse(updater.diag())
        except Exception as e:  # noqa: BLE001
            return JSONResponse({"ok": False, "info": f"{type(e).__name__}: {e}"}, status_code=500)

    @app.get("/update", response_class=HTMLResponse)
    async def update_page(request: Request):
        return _page(request, "update.html", {"info": _update_info(cfg)})

    @app.get("/config", response_class=HTMLResponse)
    async def config_page(request: Request):
        return _page(request, "config.html", {
            "info": _config_summary(cfg),
            "raw": (Path(os.environ.get("CONFIG_PATH", "/config/config.yaml")).read_text(
                encoding="utf-8", errors="replace")
                if Path(os.environ.get("CONFIG_PATH", "/config/config.yaml")).exists() else ""),
            "passwords": len(cfg.passwords()),
        })

    # ---------- 大模型设置 ----------
    def _cfg_file() -> Path:
        return Path(os.environ.get("CONFIG_PATH", "/config/config.yaml"))

    def _llm_err(msg: str):
        return RedirectResponse("/llm?err=" + quote(msg), status_code=303)

    def _llm_ctx(saved: bool = False, err: str = "") -> dict:
        cf = _cfg_file()
        return {
            "saved": saved,
            "err": err,
            "enabled": bool(cfg.get("llm.enabled", False)),
            "base_url": cfg.get("llm.base_url", "https://api.deepseek.com/v1"),
            "model": cfg.get("llm.model", "deepseek-flash"),
            "max_candidates": cfg.get("llm.max_candidates", 30),
            "call_on_new": cfg.get("llm.call_on_new", True),
            "daily_limit": cfg.get("llm.daily_limit", 200),
            "timeout": cfg.get("llm.timeout", 20),
            "key_env": cfg.get("llm.api_key_env", "LLM_API_KEY") or "LLM_API_KEY",
            "key_source": llm.key_source(cfg),
            "key_masked": llm.mask_key(llm._api_key(cfg)),
            "key_file": str(llm.key_file(cfg)),
            "calls_today": llm.stats()["calls"],
            "config_path": str(cf),
            "writable": cf.parent.exists() and os.access(cf.parent, os.W_OK),
            "available": llm.available(cfg),
            "cfg": cfg,
        }

    @app.get("/llm", response_class=HTMLResponse)
    async def llm_page(request: Request, saved: int = 0, err: str = ""):
        return _page(request, "llm.html", _llm_ctx(bool(saved), err))

    @app.post("/llm")
    async def llm_save(
        enabled: str = Form(""), base_url: str = Form(""), model: str = Form(""),
        api_key: str = Form(""), clear_key: str = Form(""),
        max_candidates: str = Form("30"), call_on_new: str = Form(""),
        daily_limit: str = Form("200"), timeout: str = Form("20"),
    ):
        def to_int(v, lo, hi, default):
            try:
                n = int(str(v).strip())
            except (TypeError, ValueError):
                return default
            return max(lo, min(hi, n))

        base = (base_url or "").strip().rstrip("/")
        mdl = (model or "").strip()
        if base and not base.startswith(("http://", "https://")):
            return _llm_err("接口地址必须以 http:// 或 https:// 开头")
        if not mdl:
            return _llm_err("模型名不能为空")

        cur_key = llm._api_key(cfg)
        new_key = (api_key or "").strip() or ("" if clear_key else cur_key)
        if enabled and not new_key:
            return _llm_err("勾了「启用」，但没有可用的 API Key")

        values = {
            "enabled": bool(enabled),
            "base_url": base or "https://api.deepseek.com/v1",
            "model": mdl,
            "max_candidates": to_int(max_candidates, 1, 200, 30),
            "call_on_new": bool(call_on_new),
            "daily_limit": to_int(daily_limit, 0, 100000, 200),
            "timeout": to_int(timeout, 3, 120, 20),
            "key_file": str(llm.key_file(cfg)),
        }
        try:
            text = _cfg_file().read_text(encoding="utf-8")
            settings.write_text_atomic(_cfg_file(), settings.update_block(text, "llm", values))
        except OSError as e:
            return _llm_err(f"写配置文件失败：{e}")

        cfg.data.setdefault("llm", {}).update(values)

        env_name = cfg.get("llm.api_key_env", "LLM_API_KEY") or "LLM_API_KEY"
        try:
            if (api_key or "").strip():
                settings.write_key_file(llm.key_file(cfg), api_key.strip())
                os.environ[env_name] = api_key.strip()
            elif clear_key:
                settings.write_key_file(llm.key_file(cfg), "")
                os.environ.pop(env_name, None)
        except OSError as e:
            return _llm_err(f"写密钥文件失败：{e}")

        return RedirectResponse("/llm?saved=1", status_code=303)

    @app.post("/api/llm/test")
    async def api_llm_test(base_url: str = Form(""), model: str = Form(""),
                           api_key: str = Form("")):
        """测试连接：用**表单里当前填的**地址/模型/密钥，不需要先保存，也不要求已启用。"""
        import copy as _copy

        data = _copy.deepcopy(cfg.data)
        data.setdefault("llm", {})
        base = (base_url or "").strip().rstrip("/")
        mdl = (model or "").strip()
        if base:
            data["llm"]["base_url"] = base
        if mdl:
            data["llm"]["model"] = mdl
        tcfg = Config(data)

        key = (api_key or "").strip() or llm._api_key(cfg)
        if not key:
            return JSONResponse({
                "ok": False,
                "note": "没有可用密钥：在下面 API Key 框里填一个，测试会直接用，不用先保存",
            }, status_code=400)

        lib = Path(cfg.library_root)
        cands = [n for n, _ in organize.library_dirs(lib)][:10]
        t0 = time.time()
        ans = await asyncio.to_thread(
            llm.choose, "痴猫ss NO.236 明日方舟 陈 旗袍 [19P-115MB].rar",
            cands, tcfg, None, (api_key or "").strip() or None)
        ms = int((time.time() - t0) * 1000)
        enabled = bool(cfg.get("llm.enabled", False))
        if not ans:
            return JSONResponse({
                "ok": False, "ms": ms, "enabled": enabled,
                "model": tcfg.get("llm.model", ""), "base_url": tcfg.get("llm.base_url", ""),
                "note": "没拿到可用结果：看容器日志（大模型返回格式异常 / 请求失败 / 401 密钥错 / 400 模型名不存在）",
            })
        return JSONResponse({
            "ok": True, "ms": ms, "answer": ans, "enabled": enabled,
            "model": tcfg.get("llm.model", ""), "base_url": tcfg.get("llm.base_url", ""),
            "candidates": len(cands), "calls_today": llm.stats()["calls"],
        })

    @app.get("/api/tasks")
    async def api_tasks(limit: int = 80):
        rows = db.list_tasks(limit)
        for r in rows:
            r["status_label"] = STATUS_LABEL.get(r["status"], r["status"])
            r["size_h"] = human_size(r.get("file_size") or 0)
            r["created_h"] = fmt_ts(r.get("created_at"))
            r["updated_h"] = fmt_ts(r.get("updated_at"))
            r["errno_hint"] = _err_hint(r.get("error") or "")
        return JSONResponse({"tasks": rows, "stats": db.stats()})

    @app.get("/api/log/{tid}")
    async def api_log(tid: int):
        return JSONResponse({"logs": db.logs(tid, 400)})

    @app.post("/api/task/{tid}/author")
    async def api_set_author(tid: int, author: str = Form(...)):
        # 归档要搬文件，放线程里做，别卡住事件循环；
        # 任何异常都转成 JSON，否则前端只会看到 "返回内容无法解析"
        try:
            res = await asyncio.to_thread(pipeline.apply_author, tid, author)
        except Exception as e:  # noqa: BLE001
            print(f"[web] 指定作者 #{tid} 失败：{type(e).__name__}: {e}", flush=True)
            return JSONResponse({"ok": False, "action": "error", "status": "",
                                 "info": f"指定作者失败：{type(e).__name__}: {e}"},
                                status_code=500)

        # 已经重新排好队的，得塞进队列才会真的跑起来
        if res.get("action") == "queued":
            if tg is None:
                res["info"] = str(res.get("info") or "") + "（Telegram 未连接，重启容器后会自动继续）"
            else:
                try:
                    await tg.queue.put(tid)
                except Exception as e:  # noqa: BLE001
                    print(f"[web] 入队 #{tid} 失败：{e}", flush=True)
                    res["info"] = str(res.get("info") or "") + "（入队失败，重启容器后会自动继续）"

        code = 404 if res.get("action") == "not_found" else 200
        return JSONResponse(res, status_code=code)

    @app.post("/api/task/{tid}/retry")
    async def api_retry(tid: int):
        task = db.get_task(tid)
        if not task:
            return JSONResponse({"ok": False, "info": "任务不存在"}, status_code=404)
        st = (task.get("status") or "").strip()
        if st in ("downloading", "extracting", "organizing"):
            return JSONResponse({"ok": False, "action": "busy",
                                 "info": f"任务正在跑（{STATUS_LABEL.get(st, st)}），等它结束再重试"},
                                status_code=409)
        if st == "merged":
            return JSONResponse({"ok": False, "action": "blocked",
                                 "info": "这个任务已并入别的任务，请到主任务上点重新处理"},
                                status_code=409)
        # 条件更新：读完之后状态可能刚被别处改了（比如另一个请求也在重试）
        if not db.update_task_if(
                tid, ("queued", "waiting", "waiting_volumes", "collecting",
                      "done", "failed", "skipped", "cancelled"),
                status="queued", error=None, stage="重新排队", progress=0):
            return JSONResponse({"ok": False, "action": "busy",
                                 "info": "任务状态刚被改了，请刷新后重试"}, status_code=409)
        try:
            if tg is not None:
                await tg.queue.put(tid)
        except Exception as e:  # noqa: BLE001
            return JSONResponse({"ok": False, "info": f"重新排队失败：{type(e).__name__}: {e}"},
                                status_code=500)
        note = "已重新排队" if tg is not None else "已重新排队（但 Telegram 未连接，重启容器后会自动继续）"
        return JSONResponse({"ok": True, "action": "queued", "info": note})

    @app.post("/api/task/{tid}/delete")
    async def api_delete(tid: int):
        task = db.get_task(tid)
        if not task:
            return JSONResponse({"ok": False, "info": "任务不存在"}, status_code=404)
        try:
            await asyncio.to_thread(shutil.rmtree,
                                    Path(cfg.work_dir) / f"task_{tid}", True)
            db.execute_and_commit(f"DELETE FROM tasks WHERE id={int(tid)}")
        except Exception as e:  # noqa: BLE001
            return JSONResponse({"ok": False, "info": f"删除失败：{type(e).__name__}: {e}"},
                                status_code=500)
        return JSONResponse({"ok": True, "info": "已删除任务记录（图库文件不受影响）"})

    @app.post("/api/preview")
    async def api_preview(name: str = Form(...)):
        patterns = cfg.get("organize.author_patterns", []) or []
        strip = cfg.get("organize.author_strip_suffix", []) or []
        aliases = cfg.get("organize.author_aliases", {}) or {}
        root = Path(cfg.library_root)
        author, rule = organize.detect_author(name, patterns, strip, aliases)

        # 以库为准的匹配结果（和 worker 里同一套打分）
        lib = organize.match_library(name, root, strip, regex_author=author) \
            if cfg.get("organize.library_match", True) else []
        min_score = int(cfg.get("organize.library_min_score", 80) or 80)
        best = lib[0] if lib else None
        if best and best["score"] >= min_score:
            if not author:
                author = best["name"]
                rule = f"{best['how']}（{best['score']}分）"
            elif organize.norm_key(author, strip) == organize.norm_key(best["name"], strip):
                rule = f"{rule} + {best['how']}"

        result = {"file": name, "author": author, "rule": rule, "exists_in_library": None,
                  "how": None, "note": "", "candidates": [], "target": None,
                  "library_candidates": lib[:6], "library_min_score": min_score}
        if author:
            target = organize.resolve_target(root, author, cfg)
            result.update({
                "how": target.how,
                "note": target.note,
                "candidates": [{"name": n, "score": round(s, 3)} for n, s in target.candidates],
                "target": str(target.path) if target.path else str(
                    Path(cfg.library_root) / organize.safe_name(author)),
                "display_author": organize.safe_name(author),
            })
        return JSONResponse(result)

    @app.get("/api/config")
    async def api_config():
        return JSONResponse(_config_summary(cfg))

    return app


def _config_summary(cfg) -> dict:
    """配置摘要：/api/config 与 /config 页共用，不暴露密钥。"""
    return {
        "library_root": str(cfg.library_root),
        "proxy": cfg.get("tg.proxy", ""),
        "passwords_count": len(cfg.passwords()),
        "patterns": [p.get("name") for p in cfg.get("organize.author_patterns", [])],
        "fuzzy_threshold": cfg.get("organize.fuzzy_threshold"),
        "auto_use_fuzzy": cfg.get("organize.auto_use_fuzzy"),
        "library_match": cfg.get("organize.library_match", True),
        "library_min_score": cfg.get("organize.library_min_score", 80),
        "llm_enabled": bool(cfg.get("llm.enabled", False)),
        "llm_model": cfg.get("llm.model", "") if cfg.get("llm.enabled", False) else "",
        "llm_calls_today": llm.stats()["calls"],
        "llm_daily_limit": cfg.get("llm.daily_limit", 200),
        "llm_call_on_new": cfg.get("llm.call_on_new", True),
        "llm_key_source": llm.key_source(cfg),
        "llm_key_file": str(llm.key_file(cfg)),
        "linkgrab_enabled": bool(cfg.get("linkgrab.enabled", True)),
        "linkgrab_max_images": cfg.get("linkgrab.max_images", 80),
    }


def _update_info(cfg) -> dict:
    """更新页数据：镜像里的代码状态 + 旧热更新目录残留。"""
    app_dir = BASE_DIR
    tpl = app_dir / "templates"
    tpls = sorted(x.name for x in tpl.iterdir()) if tpl.is_dir() else []
    files = sum(1 for x in app_dir.rglob("*.py")) if app_dir.is_dir() else 0
    try:
        mt = time.strftime("%Y-%m-%d %H:%M:%S",
                           time.localtime((app_dir / "web.py").stat().st_mtime))
    except OSError:
        mt = "-"
    root = cfg.get("update.dir", "") or str(
        Path(cfg.get("paths.db_path", "/data/tasks.db")).parent / "updates")
    return {"app_dir": str(app_dir), "tpls": tpls, "files": files, "mt": mt,
            "legacy": Path(root).exists(), "root": root}


def _err_hint(err: str) -> str:
    """把一堆英文报错压成一句话，给看板上的行内提示用。"""
    e = (err or "").lower()
    if not e:
        return ""
    if "permission denied" in e or "errno 13" in e:
        return "目录不可写"
    if "no such file" in e or "not found" in e:
        return "文件或目录不见了"
    if "no space left" in e:
        return "磁盘满了"
    if "password" in e or "密码" in e:
        return "密码不对"
    if "缺少分卷" in e or "missing volume" in e or "next volume" in e:
        return "缺分卷"
    if "unexpected end" in e or "truncated" in e:
        return "文件没下完"
    if "is not archive" in e or "not a zipfile" in e or "损坏" in e:
        return "包损坏"
    return e.splitlines()[0][:40]
