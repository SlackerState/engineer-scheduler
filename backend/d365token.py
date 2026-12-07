"""D365 不用浏览器：用微软官方登录库 MSAL 拿令牌，直接调 Web API。给服务器上的 WorkPal 同步服务（wpservice.py）用。

登录用「设备代码」：在服务器上运行 `python wpservice.py login`，它给一个代码，在手机或电脑浏览器打开
https://login.microsoft.com/device 输入代码、用公司账号登录（含 MFA）。之后 MSAL 用续期令牌自己换新令牌，
一般几十天不用管；续期令牌失效（改密码、长期不用、公司策略）时同步会提示重新登录。
应用 ID 用微软给 Dataverse 示例和开发工具的公共应用，公司里不用另外注册应用。
接口照 Browser.fetch_json（同样的请求头、同样的报错），D365 / FieldOps 不用改。
"""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path

from .i18n import tr
from . import net
from .browser import ACCEPT_HEADERS, NeedLogin

CLIENT_ID = "51f81489-12ee-4a9e-aaae-a2591f45987d"
CACHE_NAME = "d365-msal.json"


class TokenClient:
    def __init__(self, data_dir: Path, get_settings, set_setting):
        self.cache_file = data_dir / CACHE_NAME
        self.get_settings = get_settings
        self.set_setting = set_setting
        self._lock = threading.Lock()
        self._app = None
        self._cache = None

    # ---------- 登录 ----------
    @property
    def base(self) -> str:
        return (self.get_settings().get("d365_url") or "").rstrip("/")

    def _scopes(self) -> list[str]:
        return [f"{self.base}/user_impersonation"]

    def _tenant(self) -> str:
        """D365 所在的租户：未登录访问 Web API 时，返回头 WWW-Authenticate 里的 authorization_uri 带着。"""
        t = self.get_settings().get("d365_tenant") or ""
        if not t:
            r = net.request("D365", "GET", f"{self.base}/api/data/v9.2/")
            m = re.search(r"login\.microsoftonline\.com/([0-9a-f-]{36})", r.headers.get("www-authenticate", ""))
            if not m:
                raise RuntimeError(tr('没能从 D365 查到租户'))
            t = m.group(1)
            self.set_setting("d365_tenant", t)
        return t

    def _get_app(self):
        if self._app is None:
            import msal
            self._cache = msal.SerializableTokenCache()
            if self.cache_file.exists():
                self._cache.deserialize(self.cache_file.read_text(encoding="utf-8"))
            self._app = msal.PublicClientApplication(
                CLIENT_ID, authority=f"https://login.microsoftonline.com/{self._tenant()}", token_cache=self._cache)
        return self._app

    def _save(self):
        if self._cache is not None and self._cache.has_state_changed:
            self.cache_file.write_text(self._cache.serialize(), encoding="utf-8")
            try:
                self.cache_file.chmod(0o600)
            except OSError:
                pass

    def login(self, echo=print) -> dict:
        """设备代码登录：显示代码，等用户在浏览器里登录完。"""
        with self._lock:
            app = self._get_app()
            flow = app.initiate_device_flow(scopes=self._scopes())
            if "user_code" not in flow:
                raise RuntimeError(flow.get("error_description") or flow.get("error") or "device flow")
            echo(tr('请在浏览器打开 {{url}} ，输入代码 {{code}}，用公司账号登录 D365（约 15 分钟内有效）',
                    url=flow["verification_uri"], code=flow["user_code"]))
            r = app.acquire_token_by_device_flow(flow)
            if "access_token" not in r:
                raise RuntimeError(r.get("error_description") or r.get("error") or "login failed")
            self._save()
            return {"logged_in": True, "user": (r.get("id_token_claims") or {}).get("preferred_username", "")}

    def token(self) -> str:
        with self._lock:
            app = self._get_app()
            accounts = app.get_accounts()
            r = app.acquire_token_silent(self._scopes(), account=accounts[0]) if accounts else None
            self._save()
            if not r or "access_token" not in r:
                raise NeedLogin(tr('D365 登录已过期，请在工作台「WorkPal 同步」页点「登录 D365」重新登录'))
            return r["access_token"]

    # ---------- 同 Browser 的接口 ----------
    def fetch_json(self, base: str, url: str, method: str = "GET", body: dict | None = None,
                   headers: dict | None = None) -> dict:
        hdr = dict(ACCEPT_HEADERS, **(headers or {}))
        hdr["Authorization"] = "Bearer " + self.token()
        content = None
        if body is not None:
            hdr["Content-Type"] = "application/json; charset=utf-8"
            content = json.dumps(body, ensure_ascii=False).encode("utf-8")
        r = net.request("D365", method, url, headers=hdr, content=content, timeout=120)
        if r.status_code == 204:
            return {}
        if r.status_code == 401:
            raise NeedLogin(tr('D365 拒绝访问（HTTP {{r}}），请重新登录', r=r.status_code))
        ct = r.headers.get("content-type", "")
        data = r.json() if "json" in ct and r.content else {"error": {"message": r.text[:300]}}
        if r.status_code >= 400:
            msg = (data.get("error") or {}).get("message") or r.text[:300]
            raise RuntimeError(tr('D365 返回错误 {{r}}：{{msg}}', r=r.status_code, msg=msg))
        return data

    def shutdown(self):
        pass
