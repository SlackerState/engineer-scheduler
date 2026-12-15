"""WorkPal（三一英国的外勤工单系统 sanygroup.workpal.cloud）：读工单和工程师的节点记录，建客户 / 现场 / 工单并指派工程师。

接口照 WorkPal 网页自己的脚本（ajax/http-client.js、pages/job-edit/edit-job.js 等）：
  登录：网页 localStorage 里的 token（Bearer，约 1 小时）、refresh_token、token_expires_at（毫秒）
        续期 POST {网页}/proxy/api_proxy.php?r=refresh-token  refresh_token=… → {token, refresh_token, token_expiry（秒）}
  请求头 Authorization: Bearer <token>，地址后面同时带 token=<token>（网页还在用的旧方式）
  旧接口 {网页}/ajax/serve.php?r=…
    filter-jobs        工单列表（disposition=open / closed，按 required_completion_date 筛日期）
    action-log         一单的操作记录：action_id 23 指派、69 接收、74 开始出发、76 停止出发（到达）、72 开始作业、
                       255 暂停、27 加备注、3 填表单；timestamp 是 UTC 秒
    users_for_filter   人员（mobile = 外勤工程师）
    overview           某客户下的现场（client_sites）
    post               写入：params=[{"url": "/jobs", "params": "k=v///k=v"}]（值先 encodeURIComponent，整串再 encodeURI）
                       /jobs 建单 · /jobs/{id}/assign 指派（ou=USR-…）· /jobs/{id}/unassign 取消指派
                       /contract-groups/{组}/clients/{客户}/sites 建现场
    batch_delete       删工单（POST，同 pages/jobs/job-batch-delete：job_id、timestamp、stop_recurrence、deletePo），网页上没有恢复
  {app-网页}/jobs/{id}              工单详情（job.completion_timestamp 不是 0 = 已完成）
  {app-网页}/notes/{id}             一条备注（note 是内容）
  post /notes                      加备注（note、type、note_timestamp、note_type_id、parent_id = JOB-…，同 pages/note-edit）
  {app-网页}/jobs/{id} 的 parts     工单上的配件（part_code、part_description、part_quantity 用了 / part_quantity_required 需要）
  post /parts                      加配件行（同 pages/part-edit：part_code、part_quantity_required、part_quantity、parent_id = JOB-…）
  {api-网页}/v2/contract-groups、/v2/clients（POST 建客户，表单格式）
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

from .i18n import tr
from . import net
from .browser import NeedLogin

WEB_URL = "https://sanygroup.workpal.cloud"
REFRESH_PATH = "/proxy/api_proxy.php?r=refresh-token"
REFRESH_LEEWAY = 5 * 60  # 秒：离过期不到 5 分钟就先续期（同网页）

# 操作记录的 action_id
A_ASSIGNED, A_RECEIVED, A_TRAVEL_START, A_TRAVEL_STOP, A_STARTED, A_PAUSED, A_NOTE, A_FORM = 23, 69, 74, 76, 72, 255, 27, 3
A_FILE = 8              # 上传照片 / 文件（related_id 是 DOC-…，说明在 title）
A_TRAVEL_RESUME = 75    # 继续出发（暂停出发后）
A_NOTE_EDIT = 28        # 改了一条备注（related_id 同一个 NOT-…）
A_COMPLETED = 4         # 完成工单（App 点完成时会先记一条 A_PAUSED 停计时，几秒后才是这条）
# A_FORM = 3 填了表单：action 是「Lee Ryan added a completed Dynamic Risk Assessment. on J-02799」

POSTCODE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?)\s*(\d[A-Z]{2})\b", re.I)
_NAME_NOISE = re.compile(r"\b(ltd|limited|plc|llp|uk|the|co|company|group)\b|\(.*?\)|[^a-z0-9 ]")


def norm_name(s: str) -> str:
    """比对客户名：小写，去掉括号里的内容、Ltd / Limited 等和标点。"""
    return " ".join(_NAME_NOISE.sub(" ", (s or "").lower()).split())


def postcode(s: str) -> str:
    m = POSTCODE.search(s or "")
    return f"{m.group(1)} {m.group(2)}".upper() if m else ""


# ---------- 英国当地时间（不依赖电脑时区：服务器可能设在别的时区，Windows 上也没有时区数据库） ----------
def _last_sunday(year: int, month: int) -> datetime:
    d = datetime(year, month + 1, 1, tzinfo=timezone.utc) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() + 1) % 7)


def uk_local(dt: datetime) -> datetime:
    """UTC → 英国当地时间（夏令时：3 月最后一个周日 01:00 UTC 到 10 月最后一个周日 01:00 UTC，+1 小时）。返回不带时区的时间。"""
    dt = dt.astimezone(timezone.utc)
    start = _last_sunday(dt.year, 3).replace(hour=1)
    end = _last_sunday(dt.year, 10).replace(hour=1)
    return (dt + timedelta(hours=1 if start <= dt < end else 0)).replace(tzinfo=None)


def wp_time(dt: datetime) -> str:
    """WorkPal 表单的时间格式 dd-mm-yyyy hh:mm（英国当地时间）。"""
    return dt.strftime("%d-%m-%Y %H:%M")


def _enc_params(fields: dict) -> str:
    """serve.php?r=post 的 params：k=encodeURIComponent(v)///…，整串再 encodeURI（同网页）。"""
    raw = "///".join(f"{k}={urllib.parse.quote(str(v if v is not None else ''), safe='')}" for k, v in fields.items())
    return urllib.parse.quote(raw, safe="~@#$&()*!+=:;,.?/'-_")


class WorkPal:
    def __init__(self, browser, get_settings, set_setting):
        self.browser = browser
        self.get_settings = get_settings
        self.set_setting = set_setting

    # ---------- 地址 ----------
    @property
    def web(self) -> str:
        return (self.get_settings().get("wp_url") or WEB_URL).rstrip("/")

    def _host(self) -> str:
        return urllib.parse.urlparse(self.web).hostname or ""

    @property
    def app(self) -> str:
        return f"https://app-{self._host()}"

    @property
    def v2(self) -> str:
        return f"https://api-{self._host()}/v2"

    # ---------- 登录 ----------
    def _tokens(self) -> tuple[str, str, float]:
        s = self.get_settings()
        return s.get("wp_token") or "", s.get("wp_refresh_token") or "", float(s.get("wp_token_expires") or 0)

    def _save_tokens(self, token: str, refresh: str, expires: float):
        self.set_setting("wp_token", token)
        self.set_setting("wp_refresh_token", refresh)
        self.set_setting("wp_token_expires", expires)

    def _refresh(self):
        _, refresh, _ = self._tokens()
        if not refresh:
            raise NeedLogin(tr('WorkPal 未登录'))
        r = net.request("WorkPal", "POST", self.web + REFRESH_PATH, data={"refresh_token": refresh},
                        headers={"Accept": "application/json"})
        try:
            data = r.json() if r.is_success else {}
        except ValueError:
            data = {}
        if not data.get("token"):
            raise NeedLogin(tr('WorkPal 登录已过期'))
        self._save_tokens(data["token"], data.get("refresh_token") or refresh,
                          float(data.get("token_expiry") or time.time() + 3600))

    def _token(self) -> str:
        token, refresh, expires = self._tokens()
        if not token and not refresh:
            raise NeedLogin(tr('WorkPal 未登录'))
        if refresh and (not token or (expires and time.time() + REFRESH_LEEWAY >= expires)):
            self._refresh()
            token = self._tokens()[0]
        return token

    def _call(self, method: str, url: str, *, data: dict | str | None = None, retried: bool = False):
        token = self._token()
        sep = "&" if "?" in url else "?"
        full = f"{url}{sep}token={urllib.parse.quote(token)}"
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json",
                   "Cookie": f"token={token}", "X-Requested-With": "XMLHttpRequest"}
        kw: dict = {"headers": headers}
        if isinstance(data, str):
            headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
            kw["content"] = data.encode()
        elif data is not None:
            kw["data"] = data
        r = net.request("WorkPal", method, full, **kw)
        if r.status_code == 401 and not retried:
            self._refresh()
            return self._call(method, url, data=data, retried=True)
        if r.status_code == 401:
            raise NeedLogin(tr('WorkPal 登录已过期'))
        return net.json_of(net.check("WorkPal", r))

    def status(self) -> dict:
        try:
            self.users()
            return {"logged_in": True}
        except NeedLogin:
            return {"logged_in": False}

    def login(self) -> dict:
        """弹出浏览器窗口打开 WorkPal，用户登录后从网页 localStorage 取 token，校验有效后保存。"""
        host = self._host()
        found: dict = {}

        def done(ctx):
            for page in ctx.pages:
                if urllib.parse.urlparse(page.url).hostname != host:
                    continue
                try:
                    st = page.evaluate("() => ({t: localStorage.getItem('token'), r: localStorage.getItem('refresh_token'),"
                                       " e: localStorage.getItem('token_expires_at')})")
                except Exception:
                    continue  # 页面还在跳转
                if st.get("t") and st.get("r") and st.get("t") != found.get("bad"):
                    self._save_tokens(st["t"], st["r"], float(st.get("e") or 0) / 1000)
                    try:
                        self.users()
                        return True
                    except NeedLogin:
                        found["bad"] = st["t"]
            return False

        self.browser.login_window(self.web + "/", done)
        return {"logged_in": True}

    # ---------- 读 ----------
    def serve(self, r: str, **q) -> dict | list:
        qs = urllib.parse.urlencode({"r": r, **q})
        return self._call("GET", f"{self.web}/ajax/serve.php?{qs}")

    def users(self) -> list[dict]:
        """WorkPal 人员：[{id, name, type}]，type = mobile 是外勤工程师。"""
        data = self.serve("users_for_filter")
        rows = data.get("users", []) if isinstance(data, dict) else data
        return [{"id": u.get("object_id"), "name": " ".join((u.get("display_name") or "").split()),
                 "type": u.get("user_type") or ""} for u in rows]

    def jobs(self, disposition: str = "open", date_from: str = "", date_to: str = "") -> list[dict]:
        data = self.serve("filter-jobs", parent="", disposition=disposition, date_type="required_completion_date",
                          date_from=date_from, date_to=date_to, invoiced="undefined", rangeStart=0, rangeEnd="all", export=0)
        return data.get("jobs", []) if isinstance(data, dict) else []

    def job(self, job_id: str) -> dict:
        return self._call("GET", f"{self.app}/jobs/{job_id}")

    def action_log(self, job_id: str) -> list[dict]:
        """这单的操作记录，按发生先后排（id 递增）。"""
        rows = self.serve("action-log", job_id=job_id)
        rows = rows if isinstance(rows, list) else []
        return sorted(rows, key=lambda r: int(r.get("id") or 0))

    def form(self, checksheet_id: str) -> dict:
        """工单上填好的一张表单（CHK-…）：form_id 和 data（{字段名: 填的值}）。"""
        d = self.serve("get-form-data", checksheet_id=checksheet_id) or {}
        data = d.get("data")
        if isinstance(data, str):
            data = json.loads(data) if data.strip() else {}
        return {"form_id": d.get("form_id") or "", "title": d.get("title") or "", "data": data or {}}

    def form_fields(self, form_id: str) -> dict:
        """表单模板最新版的字段：{字段名: {label_text, type, …}}。"""
        d = self.serve("get-form-structure", form_id=form_id, revision_id="") or {}
        fields = d.get("form_data")
        if isinstance(fields, str):
            fields = json.loads(fields) if fields.strip() else {}
        return {k: v for k, v in (fields or {}).items() if isinstance(v, dict) and k != "meta"}

    def document(self, doc_id: str) -> dict:
        """一张照片 / 一个文件：title（工程师写的说明）、file_name、classification（Photo / Document）、content_type、经纬度。"""
        return (self._call("GET", f"{self.v2}/documents/{doc_id}") or {}).get("data") or {}

    def download(self, doc_id: str) -> bytes:
        """文件内容：v2/documents/{id}/file 跳转到云存储的临时地址（不带登录信息去下）。"""
        url = f"{self.v2}/documents/{doc_id}/file?token={self._token()}"
        r = net.request("WorkPal", "GET", url, headers={"Authorization": "Bearer " + self._token()}, follow_redirects=False)
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
            r = net.request("WorkPal", "GET", r.headers["location"], timeout=120)
        net.check("WorkPal", r)
        return r.content

    def parts(self, job_id: str, job: dict | None = None) -> list[dict]:
        """这单的配件（WorkPal 工单 Parts）：part_code、part_description、part_quantity（用了）、
        part_quantity_required（需要）、meta_user（谁加的）。删掉的不算。"""
        rows = (job if job is not None else self.job(job_id) or {}).get("parts") or []
        return [p for p in rows if not p.get("delete_id")]

    def add_part(self, job_id: str, code: str, description: str, required: float, used: float = 0) -> str:
        """给工单加一行配件（同网页「Add Part」：POST /parts）。返回 PRT-…（返回里没有时为空）。"""
        now = wp_time(uk_local(datetime.now(timezone.utc)))
        r = self.post("/parts", {
            "part_code": code, "part_description": description, "part_price": "", "part_quantity_required": format(required, "g"),
            "part_quantity": format(used, "g"), "date_used": now, "entry_date": now, "part_unit": "EA", "part_category_id": "",
            "part_code_id": "", "part_code_category_name": "", "job_id": job_id, "part_cost": "", "parent_id": job_id,
            "related_id": "", "vat_rate_id": "", "nomin_code_id": ""})
        return (r.get("object_id") or "") if isinstance(r, dict) else ""

    def update_part(self, job_id: str, row: dict, **changes) -> None:
        """改一行配件（同网页编辑配件保存：POST /parts/PRT-…，整行字段都要带上）。row 是 parts() 读到的那一行。"""
        def form_time(v: str, fmt: str) -> str:
            try:
                return wp_time(datetime.strptime(v or "", fmt))
            except ValueError:
                return wp_time(uk_local(datetime.now(timezone.utc)))
        fields = {k: row.get(k) or "" for k in ("part_code", "part_description", "part_price", "part_quantity_required", "part_quantity",
                                                 "part_unit", "part_category_id", "part_code_id", "part_code_category_name", "part_cost",
                                                 "related_id", "vat_rate_id", "nomin_code_id")}
        fields.update(date_used=form_time(row.get("date_used"), "%Y-%m-%d %H:%M:%S"),
                      entry_date=form_time(row.get("entry_date"), "%d-%b-%y %H:%M"),
                      job_id=job_id, parent_id=row.get("parent_id") or job_id)
        fields.update({k: format(v, "g") if isinstance(v, float) else v for k, v in changes.items()})
        self.post(f"/parts/{row['object_id']}", fields)

    def note_type_id(self, job_id: str, title: str = "General") -> str:
        """备注类型的 id（同网页新建备注时的下拉框）；没有这个名字就用第一个。"""
        key = "_note_types"
        if not getattr(self, key, None):
            rows = self.serve("get-url", url=f"/note_types?data={job_id}")
            setattr(self, key, rows if isinstance(rows, list) else [])
        rows = getattr(self, key)
        hit = next((t for t in rows if (t.get("title") or "").strip().lower() == title.lower()), None) or (rows[0] if rows else {})
        return hit.get("object_id") or ""

    def add_note(self, job_id: str, text: str, title: str = "General"):
        """给工单加一条备注（同网页「New Note」：POST /notes）。以登录的账号（办公室）名义写入。"""
        return self.post("/notes", {"note": text, "type": title, "note_timestamp": int(time.time()),
                                    "note_type_id": self.note_type_id(job_id, title), "parent_id": job_id, "related_id": ""})

    def note(self, note_id: str) -> dict:
        return (self._call("GET", f"{self.app}/notes/{note_id}") or {}).get("note") or {}

    def contract_groups(self) -> list[dict]:
        data = self._call("GET", f"{self.v2}/contract-groups?filter[inactive][eq]=0&sort=contract_group_name:asc")
        return data.get("data", [])

    def clients(self, group_id: str) -> list[dict]:
        q = f"filter[contract_group_id][eq]={group_id}&filter[inactive][eq]=0&sort=inactive:0,client_name:asc"
        return self._call("GET", f"{self.v2}/clients?{q}").get("data", [])

    def all_clients(self) -> list[dict]:
        out = []
        for g in self.contract_groups():
            for c in self.clients(g["object_id"]):
                out.append({**c, "group_id": g["object_id"], "group_name": g.get("contract_group_name") or ""})
        return out

    def sites(self, group_id: str, client_id: str) -> list[dict]:
        data = self.serve("overview", contract_group=group_id, client=client_id, inactive=0)
        return data.get("client_sites", []) if isinstance(data, dict) else []

    # ---------- 写 ----------
    def post(self, url: str, fields: dict):
        body = "params=" + json.dumps([{"url": url, "params": _enc_params(fields)}], separators=(",", ":"))
        return self._call("POST", f"{self.web}/ajax/serve.php?r=post", data=body)

    def create_client(self, group_id: str, name: str, address: str, sap_no: str = "") -> str:
        data = {"contract_group_id": group_id, "client_name": name[:100], "client_address": address or name,
                "inactive": 0, "default_site": 0, "created_timestamp": int(time.time()), "client_id": sap_no,
                "client_postcode": postcode(address)}
        r = self._call("POST", f"{self.v2}/clients", data=data)
        return (r.get("data") or {}).get("object_id") or ""

    def create_site(self, group_id: str, client_id: str, address: str, contact: str = "", phone: str = "",
                    lat=None, lng=None) -> str:
        pc = postcode(address)
        fields = {"site_id": "", "site_name": (address.split(",")[0] or address)[:60], "site_address": address,
                  "site_postcode": pc, "site_city": "", "site_country": "United Kingdom", "site_county": "",
                  "site_contact": contact, "site_telephone": phone, "site_email": "",
                  "site_latitude": lat if lat is not None else "", "site_longitude": lng if lng is not None else "",
                  "site_x": "", "site_y": "", "inactive": 0, "site_what_3_words": "", "site_geofence": ""}
        r = self.post(f"/contract-groups/{group_id}/clients/{client_id}/sites", fields)
        sid = r.get("object_id") if isinstance(r, dict) else ""
        if not sid:  # 返回格式不确定时，重新列一遍按地址找（WorkPal 会在地址后面接「, 邮编」，按去标点后的比）
            want = norm_name(address)
            sites = self.sites(group_id, client_id)
            same = [s for s in sites if norm_name(s.get("site_address")) == want] or \
                   [s for s in sites if norm_name(s.get("site_address")).startswith(want + " ")]
            if same:
                sid = same[-1].get("object_id")
        return sid or ""

    def create_job(self, *, group_id: str, client_id: str, site_id: str, title: str, description: str,
                   reference: str, rcd: datetime, start: datetime, end: datetime, job_type_id: str, priority_id: str) -> dict:
        now = uk_local(datetime.now(timezone.utc))
        fields = {
            "client_reference": reference, "contract_group": group_id, "client": client_id, "site": site_id,
            "job_title": title[:150], "job_description": description, "required_completion_date": wp_time(rcd),
            "duration": "0.00", "entry_date": wp_time(now), "recurring_job": 0, "recurring_interval": 1,
            "recurrence_pattern": "", "on_the_nth_day": "", "recurrence_day": "", "recurring_end_date": "",
            "recur_assignee": 0, "selected_recurrence_days": "", "job_type": job_type_id,
            "schedule_end_date": wp_time(end), "start_by": wp_time(start), "priority": priority_id,
            "reset_schedule_end_by_temp": "'0'", "reset_start_by_temp": "'0'", "scheduling_temp": 0,
        }
        r = self.post("/jobs", fields)
        if not isinstance(r, dict) or not r.get("object_id"):
            raise RuntimeError(tr('WorkPal 建单没有返回工单号：{{r}}', r=str(r)[:200]))
        return r

    def assign(self, job_id: str, user_id: str):
        return self.post(f"/jobs/{job_id}/assign", {"ou": user_id, "change_single_occurrence": 0})

    def unassign(self, job_id: str, user_id: str):
        return self.post(f"/jobs/{job_id}/unassign", {"ou": user_id, "change_single_occurrence": 0})

    def delete_job(self, job_id: str):
        """删掉一张工单（同网页工单列表的 Batch Delete，不能恢复），再查一次确认真的没了；没删掉报错。"""
        qs = urllib.parse.urlencode({"r": "batch_delete", "job_id": job_id, "timestamp": int(time.time() * 1000),
                                     "stop_recurrence": 0, "deletePo": 0})
        self._call("POST", f"{self.web}/ajax/serve.php?{qs}", data="")
        try:
            job = (self.job(job_id) or {}).get("job") or {}
        except RuntimeError as e:
            if "404" in str(e):  # 删掉的工单查不到（网页也是按 404 提示「Job has since been deleted」）
                return
            raise
        if job and not job.get("delete_id"):
            raise RuntimeError(tr('WorkPal 没有删掉这张工单'))


def utc(ts) -> datetime | None:
    try:
        v = int(ts or 0)
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(v, timezone.utc) if v > 0 else None
