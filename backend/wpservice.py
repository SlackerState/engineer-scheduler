"""WorkPal 同步服务端：放在服务器上常驻，只做 WorkPal ↔ D365 同步，不用浏览器、没有界面。

  python wpservice.py run              常驻运行（systemd 用）
  python wpservice.py login            D365 设备代码登录（也可以在工作台里点）
  python wpservice.py status           同步状态、同步中的单、最近日志
  python wpservice.py set k=v ...      改设置，如 wp_enabled=true wp_engineers="Lee Ryan"

D365 用 MSAL 令牌（d365token.py），WorkPal 用工作台登录后传过来的 token（自动续期）。
工作台通过 SSH 隧道调这里的接口（只监听服务器本机 127.0.0.1:8766，不对外开端口）：
  POST /api/<方法名>，body 是参数数组，返回 {"ok": true, "result": …} 或 {"ok": false, "error": "…"}，同 server.py。
"""
from __future__ import annotations

import json
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .i18n import tr
from .browser import NeedLogin
from .d365 import D365
from .d365token import TokenClient
from .db import DB, app_dir
from .version import __version__
from .workpal import WorkPal
from .wpsync import WpSync

PORT = 8766
# 工作台能改的设置
SETTING_KEYS = ("wp_enabled", "wp_engineers", "wp_interval_sec", "wp_auto_accept", "wp_vehicle", "wp_pause_reason", "wp_new_client_group", "d365_url")
WP_TOKEN_KEYS = ("wp_token", "wp_refresh_token", "wp_token_expires")


def echo(msg: str):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


class Service:
    def __init__(self, db: DB | None = None):
        self.db = db or DB()
        self.d365_auth = TokenClient(app_dir(), self.db.settings, self.db.set_raw_setting)
        self.d365 = D365(self.d365_auth, self.db.settings)
        self.wp = WorkPal(None, self.db.settings, self.db.set_raw_setting)
        self.sync = WpSync(self.db, self.d365, self.wp)
        self.sync.echo = echo
        self.login_flow: dict = {}  # 工作台发起的 D365 设备代码登录：{code, url, state, message}
        self.started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # ---------- 工作台调用的接口 ----------
    def state(self) -> dict:
        st = {k: v for k, v in self.sync.state.items() if not k.startswith("_")}
        s = self.db.settings()
        st.update(links=self.sync.links(), log=self.sync.logs(), version=__version__, started=self.started,
                  settings={k: s.get(k) for k in SETTING_KEYS}, d365_login=dict(self.login_flow),
                  wp_logged_in=bool(s.get("wp_refresh_token")))
        return st

    def run_now(self) -> dict:
        if not self.db.settings().get("wp_enabled"):
            raise RuntimeError(tr('先在下面打开「启用 WorkPal 同步」'))
        return {"started": self.sync.start()}

    def retry(self, d365_id: str) -> dict:
        self.sync.retry(d365_id)
        return self.state()

    def stop_link(self, d365_id: str) -> dict:
        self.sync.stop_link(d365_id)
        return self.state()

    def link_manual(self, order_no: str, job_ref: str = "", engineer: str = "") -> dict:
        self.sync.link_manual(order_no, job_ref, engineer)
        return self.state()

    def d365_detail(self, d365_id: str) -> dict:
        return self.sync.d365_detail(d365_id)

    def wp_detail(self, d365_id: str) -> dict:
        return self.sync.wp_detail(d365_id)

    def save_settings(self, data: dict) -> dict:
        data = {k: v for k, v in (data or {}).items() if k in SETTING_KEYS}
        if data.get("wp_enabled") and not self.db.settings().get("wp_since"):
            data["wp_since"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.db.save_settings(data)
        return self.state()

    def check(self) -> dict:
        """D365、WorkPal 现在能不能用。"""
        out = {}
        try:
            out["d365"] = {"ok": True, "user_id": self.d365.whoami().get("UserId", "")}
        except NeedLogin as e:
            out["d365"] = {"ok": False, "message": str(e)}
        except Exception as e:  # noqa: BLE001
            out["d365"] = {"ok": None, "message": str(e)[:200]}
        out["wp"] = {"ok": self.wp.status()["logged_in"]}
        return out

    def set_wp_tokens(self, tokens: dict) -> dict:
        """工作台在本机登录 WorkPal 后把 token 传过来（之后由这里续期）。"""
        for k in WP_TOKEN_KEYS:
            if k not in tokens:
                raise ValueError(k)
            self.db.set_raw_setting(k, tokens[k])
        self.sync.state["need_login"] = ""
        self.sync.log("ok", "", tr('WorkPal 登录已更新'), kind="system")
        return {"logged_in": self.wp.status()["logged_in"]}

    def d365_login(self) -> dict:
        """发起 D365 设备代码登录，马上返回代码；用户在浏览器里登录完，后台线程收尾。"""
        if self.login_flow.get("state") == "waiting":
            return dict(self.login_flow)
        got = threading.Event()

        def show(msg):
            got.set()

        def run():
            try:
                self.d365_auth.login(echo=lambda m: (echo(m), self.login_flow.update(message=m), show(m)))
                self.login_flow.update(state="done", message=tr('D365 已登录'))
                self.sync.state["need_login"] = ""
                self.sync.log("ok", "", tr('D365 已登录'), kind="system")
            except Exception as e:  # noqa: BLE001
                self.login_flow.update(state="failed", message=str(e)[:300])
                got.set()

        self.login_flow = {"state": "waiting", "message": ""}
        threading.Thread(target=run, daemon=True).start()
        got.wait(30)
        return dict(self.login_flow)

    # ---------- 本机接口 ----------
    def serve(self, port: int = PORT):
        svc = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                method = self.path[5:] if self.path.startswith("/api/") else ""
                try:
                    if method.startswith("_") or method not in API:
                        raise AttributeError(tr('没有这个接口：{{method}}', method=method))
                    n = int(self.headers.get("Content-Length") or 0)
                    args = json.loads(self.rfile.read(n) or b"[]")
                    body = {"ok": True, "result": getattr(svc, method)(*args)}
                except Exception as e:  # noqa: BLE001 - 交给工作台显示
                    body = {"ok": False, "error": str(e)}
                data = json.dumps(body, ensure_ascii=False, default=str).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        threading.Thread(target=httpd.serve_forever, name="http", daemon=True).start()
        return httpd


API = {"state", "run_now", "retry", "stop_link", "link_manual", "d365_detail", "wp_detail", "save_settings", "check", "set_wp_tokens", "d365_login"}


def _parse_value(v: str):
    low = v.lower()
    if low in ("true", "false"):
        return low == "true"
    try:
        return int(v)
    except ValueError:
        return v


def main(argv: list[str] | None = None):
    argv = sys.argv[1:] if argv is None else argv
    cmd = argv[0] if argv else ""
    if cmd == "run":
        svc = Service()
        svc.serve()
        echo(tr('WorkPal 同步服务 v{{v}} 已启动，接口 127.0.0.1:{{port}}', v=__version__, port=PORT))
        while True:
            time.sleep(3600)
    elif cmd == "login":
        db = DB()
        print(TokenClient(app_dir(), db.settings, db.set_raw_setting).login())
    elif cmd == "status":
        svc = Service()
        st = svc.state()
        print(json.dumps({k: st[k] for k in ("settings", "message", "last_run", "need_login", "wp_logged_in")},
                         ensure_ascii=False, indent=1))
        print(json.dumps(svc.check(), ensure_ascii=False))
        for x in st["links"][:20]:
            print(x["order_no"], x["wp_job_ref"], x["engineer"], x["state"], x["d365_status_name"], x["error"][:80])
        for x in st["log"][:20]:
            print(x["at"], x["level"], x["order_no"], x["msg"])
    elif cmd == "set":
        db = DB()
        data = dict(a.split("=", 1) for a in argv[1:])
        svc_keys = {k: _parse_value(v) for k, v in data.items()}
        print(json.dumps({k: v for k, v in Service(db).save_settings(svc_keys)["settings"].items()}, ensure_ascii=False))
    else:
        print(__doc__)
        sys.exit(1)
