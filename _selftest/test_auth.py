"""鉴权测试：Cookie 登录、API 401 不弹原生框、伪造 Cookie。

这个文件是「点『按此作者归档』弹出登录框」那个 bug 的回归测试：
浏览器不会把 Basic 凭据带到 fetch 请求上，所以 API 必须靠 Cookie。
"""
import base64
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parent / "e2e"
os.environ["CONFIG_PATH"] = str(ROOT / "config.yaml")
BASE = "http://127.0.0.1:18091"
PWD = "pw-for-test"

FAILS = 0


def check(name, cond, extra=""):
    global FAILS
    print(f"  [{'ok ' if cond else 'FAIL'}] {name} {extra}")
    if not cond:
        FAILS += 1


def start():
    import uvicorn
    from app.config import load_config
    from app.db import DB
    from app.worker import Pipeline
    from app.web import create_app

    cfg = load_config()
    cfg.data.setdefault("web", {})["password"] = PWD
    cfg.data["web"]["username"] = "admin"
    db = DB(Path(cfg.get("paths.db_path")))
    app = create_app(db, cfg, Pipeline(db, cfg), None)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=18091, log_level="error"))
    threading.Thread(target=srv.run, daemon=True).start()
    for _ in range(60):
        time.sleep(0.1)
        try:
            urllib.request.urlopen(BASE + "/healthz", timeout=1)
            return srv, cfg, db
        except Exception:  # noqa: BLE001
            continue
    raise SystemExit("web 起不来")


def req(path, method="GET", headers=None, data=None):
    r = urllib.request.Request(BASE + path, method=method, headers=headers or {}, data=data)
    try:
        with urllib.request.urlopen(r, timeout=8) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode("utf-8", "replace")


def main() -> int:
    srv, cfg, db = start()
    auth = "Basic " + base64.b64encode(f"admin:{PWD}".encode()).decode()

    print("== 1. 没登录 ==")
    code, h, body = req("/")
    check("页面 401", code == 401)
    check("页面带 WWW-Authenticate（浏览器会弹框）",
          "www-authenticate" in {k.lower() for k in h}, str(list(h)[:4]))

    code, h, body = req("/api/tasks")
    check("API 401", code == 401)
    check("API 不带 WWW-Authenticate（不弹框）",
          "www-authenticate" not in {k.lower() for k in h}, str(list(h)[:4]))
    check("API 返回 JSON 而不是纯文本", body.strip().startswith("{"), body[:60])
    check("JSON 里有可读提示", "登录已过期" in body, body[:80])

    print("== 2. HTTP Basic 登录后种 Cookie ==")
    code, h, body = req("/", headers={"Authorization": auth})
    check("Basic 登录 200", code == 200)
    set_cookie = ""
    for k, v in h.items():
        if k.lower() == "set-cookie" and v.startswith("pb_auth="):
            set_cookie = v
            break
    check("下发了 pb_auth Cookie", bool(set_cookie), set_cookie[:40])
    check("Cookie 标了 HttpOnly", "httponly" in set_cookie.lower(), set_cookie.lower()[-60:])
    token = set_cookie.split(";")[0].split("=", 1)[1] if set_cookie else ""

    print("== 3. 只有 Cookie（模拟浏览器 fetch）==")
    ck = {"Cookie": f"pb_auth={token}"}
    code, _, body = req("/api/tasks", headers=ck)
    check("GET API 通过", code == 200 and body.startswith("{"), str(code))

    tid = db.create_task(source="test", file_name="[T] 鉴权测试.zip", status="waiting")
    ex = Path(cfg.get("paths.work_dir")) / f"task_{tid}" / "extracted"
    ex.mkdir(parents=True, exist_ok=True)
    (ex / "a.jpg").write_bytes(b"x" * 10)
    db.update_task(tid, extract_dir=str(ex))

    code, _, body = req(f"/api/task/{tid}/author", "POST",
                        {**ck, "Content-Type": "application/x-www-form-urlencoded"},
                        b"author=AuthTest")
    d = json.loads(body) if body.strip().startswith("{") else {}
    check("POST 归档只用 Cookie 就能通过（本次 bug 的回归点）",
          code == 200 and d.get("ok") is True, f"{code} {body[:100]}")

    code, _, body = req(f"/api/task/{tid}/retry", "POST", ck)
    check("POST 重试也通过", code == 200, str(code))

    print("== 4. 伪造 / 错误凭据 ==")
    code, _, _ = req("/api/tasks", headers={"Cookie": "pb_auth=deadbeef"})
    check("伪造 Cookie 401", code == 401)

    bad = "Basic " + base64.b64encode(b"admin:wrong").decode()
    code, _, _ = req("/", headers={"Authorization": bad})
    check("错误密码 401", code == 401)

    code, _, _ = req("/api/tasks", headers={"Authorization": "Bearer xxx"})
    check("乱写 Authorization 401", code == 401)

    print("== 5. 健康检查与无密码模式 ==")
    code, _, body = req("/healthz")
    check("healthz 免鉴权", code == 200 and body.strip() == "ok", body[:20])

    print("== 6. Cookie 与账号绑定 ==")
    import hashlib
    import hmac

    other_user = hmac.new(PWD.encode(), b"pb-auth|root", hashlib.sha256).hexdigest()
    code, _, _ = req("/api/tasks", headers={"Cookie": f"pb_auth={other_user}"})
    check("换个用户名算出来的 Cookie 无效", code == 401)

    code, _, _ = req("/api/tasks", headers={"Cookie": f"pb_auth={token}"})
    check("原本的 Cookie 仍然有效", code == 200)

    srv.should_exit = True
    print(f"\n结论：{'全部通过' if FAILS == 0 else f'{FAILS} 项失败'}")
    return 0 if FAILS == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
