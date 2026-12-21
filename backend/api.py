"""界面调用的接口。桌面窗口里经 pywebview 的 js_api 调用，网页模式下经 server.py 的 /api/<方法名> 调用。"""
from __future__ import annotations

import functools
import base64
import json
import os
import threading
import time
import webbrowser
from datetime import date, datetime, timedelta, timezone

from .i18n import join, tr
import patchload

from . import excel_io, i18n, logic, parts, workload
from .browser import Browser, NeedLogin
from .d365 import D365, normalize
from .db import DB, ORDER_EDITABLE, ORDER_STATUSES, SLOTS, STATUSES, app_dir
from .sync import D365_COLUMNS, Syncer
from .gsc import Gsc
from .iwms import Iwms
from .sis import Sis
from .udesk import SOURCE_CHANNELS, Udesk
from .updater import Updater
from .workpal import WorkPal
from .wpsync import WpSync
from .remote import Remote
from . import autostart
from .version import __version__

RISK_OPEN = ("overdue", "soon", "plan_late")
AUTO_REFRESH_GAP = 60  # 秒
# 打开详情时从 D365 刷新，这些字段变了就重新显示详情
ORDER_LIVE_KEYS = ("engineer", "status", *D365_COLUMNS)


def _keeps_order(fn):
    """写 D365 的接口：成功后这单算正式工单。在「查工单」打开的单上做了操作就是在处理它，要能在清单里跟踪（比如借料归还）。"""
    @functools.wraps(fn)
    def wrap(self, oid, *a, **k):
        result = fn(self, oid, *a, **k)
        self._promote(int(oid))
        return result
    return wrap


class Api:
    def __init__(self, db: DB | None = None):
        self._db = db or DB()
        self._browser = Browser(app_dir(), self._db.settings)
        self._d365 = D365(self._browser, self._db.settings)
        self._udesk = Udesk(self._db.settings)
        self._sis = Sis(self._browser, self._db.settings)
        self._refreshed: dict[int, float] = {}  # 工单 id → 上次打开详情时从 D365 刷新的时间
        self._iwms = Iwms(self._browser, self._db.settings, self._db.set_raw_setting)
        self._gsc = Gsc(self._browser, self._db.settings, self._db.set_raw_setting)
        self._sync = Syncer(self._db, self._d365)
        self._wp = WorkPal(self._browser, self._db.settings, self._db.set_raw_setting)
        self._wpsync = WpSync(self._db, self._d365, self._wp)
        self._remote = Remote(self._db.settings)
        self._updater = Updater(self._db.settings)
        self._updater.cleanup_old()
        self._update_result = self._updater.pop_result()  # 上次在线更新的结果，界面提示一次
        self._patch_checked = False
        self._sync.rebuild_dispatches()  # 排班规则可能随版本变化，启动时按当前规则重排一次
        self._window = None  # 桌面模式下由 main.py 注入，用于文件对话框
        self._ui_proc = None  # Windows 的 Edge 应用窗口进程，由 main.py 注入
        self._quitting = False  # 在线更新时置为 True，main.py 不再等页面心跳

    # ---------- 基础 ----------
    def _patch_ok(self):
        """界面打开了：正在用的小更新包算正常（见 patchload.py）；上次小更新启动出错、已经退回的，提示一次。"""
        if self._patch_checked:
            return
        self._patch_checked = True
        try:
            if os.environ.get("ES_PATCH_VERSION"):
                patchload.confirm(os.environ["ES_PATCH_VERSION"])
            st = patchload.read_state()
            if st.get("fell_back"):
                self._update_result = {"ok": False, "message": tr('新版本 {{bad}} 启动出错，已退回 {{v}}，请稍后再检查更新', bad=st["fell_back"], v=__version__)}
                st.pop("fell_back")
                patchload.write_state(st)
        except OSError:
            pass

    def bootstrap(self):
        self._patch_ok()
        noon = int(self._db.settings().get("noon_hour") or 12)
        return {
            "settings": self._public_settings(), "engineers": self._db.engineers(),
            "statuses": STATUSES, "order_statuses": ORDER_STATUSES, "slots": SLOTS,
            "today": date.today().isoformat(),
            "slot_now": "上午" if datetime.now().hour < noon else "下午",
            "desktop": self._window is not None, "data_dir": str(app_dir()), "version": __version__,
            "update_result": self._update_result,
            "i18n_en": i18n.en_dict(),
        }

    def set_lang(self, lang):
        """界面定下来用哪种语言（设置里选的，或跟电脑系统），后台的提示、错误信息跟着用这种语言。"""
        return i18n.set_lang(lang)

    # ---------- 在线更新 ----------
    def update_check(self):
        try:
            return self._updater.check()
        except Exception as e:  # noqa: BLE001 - 网络问题不影响使用
            return {**self._updater.state, "available": False, "message": tr('检查更新失败：{{e}}', e=e)}

    def update_download(self):
        return self._updater.start_download()

    def update_state(self):
        return self._updater.state

    def update_apply(self):
        """启动替换脚本后退出本程序，脚本会替换文件并重新打开新版本。"""
        self._updater.apply()

        def quit_soon():
            import os
            import time
            time.sleep(0.8)
            if self._window is not None:
                self._window.destroy()  # main.py 随后关闭浏览器并退出
            elif self._ui_proc is not None:
                self._quitting = True  # main.py 不再等页面心跳
                self._ui_proc.terminate()  # 关掉 Edge 应用窗口（页面自己也会关窗），main.py 随后退出
            else:
                self.shutdown()
                os._exit(0)
            # 兜底：正常退出流程卡住时也要让出程序文件，否则更新没法替换
            time.sleep(8)
            os._exit(0)
        threading.Thread(target=quit_soon, daemon=True).start()
        return {"ok": True}

    def save_settings(self, data):
        if data.get("wp_enabled") and not self._db.settings().get("wp_since"):
            # 第一次启用 WorkPal 同步：只管从现在起派工的新单
            data["wp_since"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if "autostart" in data:
            autostart.set_enabled(bool(data["autostart"]))
        self._db.save_settings(data)
        return self._public_settings()

    def _public_settings(self) -> dict:
        """给界面的设置：去掉登录 token。"""
        s = self._db.settings()
        s.pop("iwms_token", None)
        s.pop("gsc_token", None)
        s.pop("wp_token", None)
        s.pop("wp_refresh_token", None)
        s["autostart_supported"] = autostart.supported()
        return s

    # ---------- 人员 ----------
    def list_engineers(self, include_inactive=False):
        return self._db.engineers(bool(include_inactive))

    def save_engineer(self, data):
        eid = self._db.save_engineer(data)
        self._sync.rebuild_dispatches()  # 姓名/别名变了，工单对应的工程师可能变
        return eid

    def delete_engineer(self, eid):
        res = self._db.delete_engineer(int(eid))
        self._sync.rebuild_dispatches()
        return res

    def restore_engineer(self, eid):
        self._db.restore_engineer(int(eid))
        self._sync.rebuild_dispatches()

    def move_engineer(self, eid, delta):
        self._db.move_engineer(int(eid), int(delta))

    # ---------- 排班 ----------
    def schedule(self, start, days):
        return logic.schedule_grid(self._db, start, days)

    def set_cell(self, eid, day, slot, status):
        if status and status not in STATUSES:
            raise ValueError(tr('未知状态：{{status}}', status=status))
        self._db.set_cell(int(eid), day, slot, status)

    def set_day(self, eid, day, status):
        """排班表按整天改：上午下午一起设。"""
        for slot in SLOTS:
            self.set_cell(eid, day, slot, status)

    def day_status(self, day, slot=""):
        return logic.day_status(self._db, day)

    # ---------- 派单 ----------
    def check_dispatch(self, form):
        return logic.check_dispatch(self._db, form)

    def submit_dispatch(self, form, force=False):
        return logic.submit_dispatch(self._db, form, bool(force))

    def list_dispatches(self, day_from="", day_to=""):
        return logic.list_dispatches(self._db, day_from, day_to)

    def delete_dispatch(self, did):
        d = self._db.one("SELECT * FROM dispatches WHERE id=?", (int(did),))
        self._db.x("DELETE FROM dispatches WHERE id=?", (int(did),))
        if d:
            logic.unmark_out(self._db, d["engineer_id"], d["day"], d["slot"])

    # ---------- 订单 ----------
    def _enrich(self, rows: list[dict]) -> list[dict]:
        s = self._db.settings()
        for r in rows:
            r.pop("d365_json", None)
            logic.enrich(r, s)
        return rows

    def list_orders(self, status="", keyword="", engineer=""):
        sql, p = "SELECT * FROM orders WHERE search_only=0", []
        if status in ("未完成", "超期风险", "待排期"):
            sql += " AND status NOT IN ('已完成','已取消')"
        elif status and status != "待归还配件":
            sql += " AND status=?"
            p.append(status)
        if engineer:
            sql += " AND engineer LIKE ?"
            p.append(f"%{engineer}%")
        if keyword:
            sql += (" AND (service_order_no LIKE ? OR udesk_no LIKE ? OR customer LIKE ? OR serial LIKE ? "
                    "OR problem LIKE ? OR progress LIKE ? OR loan_no LIKE ?)")
            p += [f"%{keyword}%"] * 7
        sql += " ORDER BY day DESC, id DESC"
        rows = self._enrich(self._db.q(sql, p))
        todo = parts.to_return_by_order(self._db)
        for r in rows:
            r["to_return"] = todo.get(r["d365_id"], 0)
        if status == "待归还配件":
            rows = [r for r in rows if r["to_return"]]
        if status == "超期风险":
            rows = [r for r in rows if r["risk"]["level"] in RISK_OPEN]
            rows.sort(key=lambda r: r["appointment"])
        elif status == "待排期":
            rows = [r for r in rows if r["d365_id"] and not r["visit"]]
            rows.sort(key=lambda r: r["appointment"] or "9999")
        return rows

    def unscheduled(self):
        """待排期：还没出发/到达、也没定本地计划的未完结 D365 工单，按预约截止时间排序。"""
        return self.list_orders("待排期")

    def set_plan(self, oid, day, slot=""):
        """设置本地计划上门时间（day 为空 = 清除），并同步派单和排班。只存软件里，不写 D365。"""
        if day and slot not in SLOTS:
            slot = "上午"
        self._db.update_order(int(oid), {"planned_day": day or "", "planned_slot": slot if day else "", "search_only": 0})
        o = self._db.one("SELECT * FROM orders WHERE id=?", (int(oid),))
        self._sync.place_order(o)
        return self.get_order(oid)

    def risk_summary(self):
        rows = self.list_orders("未完成")
        count = lambda lv: sum(1 for r in rows if r["risk"]["level"] == lv)  # noqa: E731
        return {"overdue": count("overdue"), "soon": count("soon"), "plan_late": count("plan_late"),
                "unscheduled": sum(1 for r in rows if r["d365_id"] and not r["visit"]),
                "to_return": sum(parts.to_return_by_order(self._db).values())}

    # ---------- 配件（只读，来自 D365） ----------
    def _mat_link(self, rows: list[dict], key: str = "id"):
        for r in rows:
            if r.get(key):
                r["d365_link"] = self._d365.record_url(r[key], "mcs_repairmaterialorder")
        return rows

    def parts_borrows(self, state=""):
        rows = parts.borrows(self._db)
        counts: dict = {}
        for r in rows:
            counts[r["state"]] = counts.get(r["state"], 0) + 1
        if state == "需处理":
            rows = [r for r in rows if r["state"] in parts.TODO]
        elif state:
            rows = [r for r in rows if r["state"] == state]
        order = {"归还被拒": 0, "待归还": 1, "审批通过待退": 2, "归还审批中": 3, "借用中": 4, "已用完": 5, "已归还": 6}
        rows.sort(key=lambda r: (order.get(r["state"], 9), r["created"]))
        return {"rows": self._mat_link(rows), "counts": counts}

    def parts_charges(self, day_from="", day_to="", engineer="", only_charge=True):
        return parts.charges(self._db, day_from, day_to, engineer, bool(only_charge))

    def order_parts(self, oid):
        o = self._db.one("SELECT d365_id FROM orders WHERE id=?", (int(oid),))
        if not o or not o["d365_id"]:
            return {"parts": [], "materials": [], "borrows": [], "progress": [], "writeoffs": [], "changes": [], "charge_total": 0, "currency": ""}
        res = parts.order_parts(self._db, o["d365_id"])
        self._mat_link(res["materials"])
        for c in res["changes"]:
            c["d365_link"] = self._d365.record_url(c["id"], "mcs_repairmaterialorderchange")
        return res

    @_keeps_order
    def set_part_consumption(self, oid, part_id, qty):
        """把配件消耗数量写回 D365，然后重新读取这一单的配件（剩余数量由 D365 重算）。"""
        try:
            r = self._d365.set_consumption(part_id, float(qty))
        except NeedLogin as e:
            raise RuntimeError(tr('{{e}}，请先点「同步 D365」登录', e=e)) from e
        self._sync.sync_parts([r["order_d365_id"]])
        p = self._db.one("SELECT remaining_qty FROM parts WHERE id=?", (part_id,))
        r["remaining"] = p["remaining_qty"] if p else None
        return {**self.order_parts(oid), "changed": r}

    # ---------- 加配件 / 申请借料 / 提交审批（写入 D365） ----------
    def _d365_call(self, fn, *a):
        try:
            return fn(*a)
        except NeedLogin as e:
            raise RuntimeError(tr('{{e}}，请先点「同步 D365」登录', e=e)) from e

    def search_parts(self, keyword):
        return self._d365_call(self._d365.search_parts, keyword or "")

    def find_parts(self, nos):
        """添加配件时批量加：按完整物料号查 D365 物料，返回 {found: [{id, no, name}]（按输入顺序）, missing: [没找到的物料号]}。"""
        nos = [str(n).strip() for n in (nos or []) if str(n).strip()][:100]
        m = self._d365_call(self._d365.find_parts, nos)
        return {"found": [m[n.upper()] for n in nos if n.upper() in m],
                "missing": [n for n in nos if n.upper() not in m]}

    def part_names(self, nos):
        """批量查库存/图片时补上配件名称；D365 没登录或出错时返回空，不影响查库存和图片。"""
        try:
            return self._d365.part_names(list(nos or [])[:100])
        except Exception:  # noqa: BLE001 - 名称只是补充信息
            return {}

    def part_prices(self, part_no):
        """D365 里这个配件的销售价格（同 D365 Price Inquiry，英国销售组织、英镑）。D365 没登录时返回 need_login。"""
        try:
            return self._d365.part_prices(part_no or "")
        except NeedLogin as e:
            return {"need_login": True, "message": str(e)}

    # ---------- SIS 配件图片 ----------
    def part_photos(self, part_no):
        """SIS 里的配件图片。SIS 没登录 / 过期时返回 need_login，界面提示去登录。"""
        try:
            return {"photos": self._sis.photos(part_no or "")}
        except NeedLogin as e:
            return {"need_login": True, "message": str(e)}

    def part_replacements(self, part_no):
        """SIS 里这个配件的替代件。SIS 没登录 / 过期时返回 need_login。"""
        try:
            return {"rows": self._sis.replacements(part_no or "")}
        except NeedLogin as e:
            return {"need_login": True, "message": str(e)}

    def part_stock(self, part_no):
        """iWMS 里这个配件在英国各仓（英格兰配件库优先）的库存和库位。没登录 / 过期时返回 need_login。"""
        try:
            return self._iwms.stock(part_no or "")
        except NeedLogin as e:
            return {"need_login": True, "message": str(e)}

    def iwms_login(self):
        """弹出浏览器窗口让用户登录 iWMS（三一统一登录），登录后窗口自动关闭。"""
        try:
            return self._iwms.login()
        except NeedLogin as e:
            raise RuntimeError(str(e)) from e

    # ---------- 维修三快（GSC 维修调度） ----------
    def gsc_board(self):
        """GSC 维修调度：直销和合资公司的单在各节点的单数、预警、超时，和每单明细。
        已在订单清单里的单带上本地 id，点单号直接打开详情。GSC 没登录 / 过期时返回 need_login。"""
        try:
            r = self._gsc.board()
        except NeedLogin as e:
            return {"need_login": True, "message": str(e)}
        for row in r["rows"]:
            o = self._db.one("SELECT id FROM orders WHERE d365_id=? OR (service_order_no=? AND service_order_no<>'')",
                             (row["d365_id"], row["order_no"]))
            row["order_id"] = o["id"] if o else None
        return r

    def gsc_open(self, d365_id):
        """打开三快列表里不在本地的单：同「查工单」打开结果，只查看、不进订单清单。"""
        return self.open_d365_order(d365_id)

    def gsc_login(self):
        """弹出浏览器窗口让用户登录 GSC 指挥中心（三一统一登录），登录后窗口自动关闭。"""
        try:
            return self._gsc.login()
        except NeedLogin as e:
            raise RuntimeError(str(e)) from e

    # ---------- WorkPal 同步 ----------
    # 设置里填了服务器（wp_server）时，同步在服务器上的同步服务端运行，这里经 SSH 隧道查看和操作它；没填就在本机同步。
    WP_SYNC_KEYS = ("wp_enabled", "wp_engineers", "wp_interval_sec", "wp_auto_accept", "wp_vehicle", "wp_pause_reason", "wp_new_client_group")
    WP_TOKEN_KEYS = ("wp_token", "wp_refresh_token", "wp_token_expires")

    def wp_login(self):
        """弹出浏览器窗口让用户登录 WorkPal，登录后窗口自动关闭，之后 token 自动续期。
        连着服务器时，登录后把 token 交给服务器，本机不留（两边都续期会把对方顶掉）。"""
        try:
            r = self._wp.login()
        except NeedLogin as e:
            raise RuntimeError(str(e)) from e
        if self._remote.configured():
            s = self._db.settings()
            r = self._remote.call("set_wp_tokens", {k: s.get(k) for k in self.WP_TOKEN_KEYS})
            with self._db.lock:
                self._db.conn.execute(f"DELETE FROM settings WHERE key IN ({','.join('?' * len(self.WP_TOKEN_KEYS))})",
                                      self.WP_TOKEN_KEYS)
                self._db.conn.commit()
        else:
            self._wpsync.state["need_login"] = ""
        return r

    def wp_d365_login(self):
        """服务器上的 D365 登录（设备代码）：返回要在浏览器里输入的代码。"""
        return self._remote.call("d365_login", timeout=60)

    def wp_state(self):
        if self._remote.configured():
            try:
                st = self._remote.call("state")
            except Exception as e:  # noqa: BLE001 - 连不上服务器：页面上显示原因
                return {"remote": self._remote.target(), "remote_error": str(e), "links": [], "log": []}
            st["remote"] = self._remote.target()
            return st
        st = {k: v for k, v in self._wpsync.state.items() if not k.startswith("_")}
        st["links"] = self._wpsync.links()
        st["log"] = self._wpsync.logs()
        s = self._db.settings()
        st["settings"] = {k: s.get(k) for k in self.WP_SYNC_KEYS}
        st["remote"] = ""
        return st

    def wp_check(self):
        """D365、WorkPal 能不能用（连着服务器时查服务器上的）。"""
        if self._remote.configured():
            return self._remote.call("check")
        r = self.check_login()
        return {"d365": {"ok": r["ok"], "message": r.get("message", "")}, "wp": {"ok": self._wp.status()["logged_in"]}}

    def wp_save_settings(self, data):
        """同步设置存到同步在跑的地方（服务器或本机）；服务器地址、常驻、开机启动存本机。"""
        data = dict(data or {})
        sync = {k: data.pop(k) for k in self.WP_SYNC_KEYS if k in data}
        local = {k: v for k, v in data.items() if k in ("wp_server", "wp_server_key", "keep_running", "autostart")}
        if local:
            self.save_settings(local)
        if sync:
            if self._remote.configured():
                self._remote.call("save_settings", sync)
            else:
                self.save_settings(sync)
        return self.wp_state()

    def wp_run_now(self):
        if self._remote.configured():
            return self._remote.call("run_now")
        if not self._db.settings().get("wp_enabled"):
            raise RuntimeError(tr('先在下面打开「启用 WorkPal 同步」'))
        return {"started": self._wpsync.start()}

    def wp_retry(self, d365_id):
        if self._remote.configured():
            self._remote.call("retry", d365_id)
        else:
            self._wpsync.retry(d365_id)
        return self.wp_state()

    def wp_stop_link(self, d365_id):
        if self._remote.configured():
            self._remote.call("stop_link", d365_id)
        else:
            self._wpsync.stop_link(d365_id)
        return self.wp_state()

    def wp_link_manual(self, order_no, job_ref="", engineer=""):
        """人工把 D365 订单接进同步：关联 WorkPal 里已有的工单，或不填工单号在 WorkPal 新建；D365 保持原工程师。"""
        if self._remote.configured():
            self._remote.call("link_manual", order_no, job_ref, engineer, timeout=120)
        else:
            self._wpsync.link_manual(order_no, job_ref, engineer)
        return self.wp_state()

    def wp_d365_detail(self, d365_id):
        """同步列表点 D365 订单号：订单信息（连着服务器时由服务器读）。"""
        if self._remote.configured():
            return self._remote.call("d365_detail", d365_id, timeout=60)
        return self._wpsync.d365_detail(d365_id)

    def wp_job_detail(self, d365_id):
        """同步列表点 WorkPal 工单号：WorkPal 里这张工单的信息。"""
        if self._remote.configured():
            return self._remote.call("wp_detail", d365_id, timeout=60)
        return self._wpsync.wp_detail(d365_id)

    def quit_app(self):
        """「退出程序」：后台常驻时关窗口不退出，要从这里退。"""
        self._quitting = True

        def bye():
            time.sleep(0.5)
            self.shutdown()
            os._exit(0)
        threading.Thread(target=bye, daemon=True).start()
        return {"ok": True}

    def sis_login(self):
        """弹出浏览器窗口让用户登录 SIS（有验证码，需要本人操作），登录后窗口自动关闭。"""
        try:
            return self._sis.login()
        except NeedLogin as e:
            raise RuntimeError(str(e)) from e

    @_keeps_order
    def add_order_parts(self, oid, items):
        """一次加多个配件：items = [{part: {id, no, name}（来自 search_parts）, qty}]。"""
        o = self._d365_order(oid)
        r = self._d365_call(self._d365.add_parts, o["d365_id"],
                            [{"part": it["part"], "qty": float(it.get("qty") or 0)} for it in items or []])
        if r["added"]:
            self._sync.sync_parts([o["d365_id"]])
        return {**self.order_parts(oid), **r}

    # ---------- 服务项目 → 其他费用（直接读写 D365，不存本地） ----------
    def order_fees(self, oid):
        """这单的其他费用。D365 没登录时返回 need_login，界面提示。"""
        o = self._d365_order(oid)
        try:
            return {"fees": self._d365.other_fees(o["d365_id"])}
        except NeedLogin as e:
            return {"need_login": True, "message": str(e)}

    def fee_types(self, oid):
        o = self._d365_order(oid)
        return self._d365_call(self._d365.fee_types, o["d365_id"])

    @_keeps_order
    def add_order_fees(self, oid, items):
        """一次加多项其他费用：items = [{fee: {id, code, name}, qty, description}]。"""
        o = self._d365_order(oid)
        r = self._d365_call(self._d365.add_other_fees, o["d365_id"],
                            [{"fee": it["fee"], "qty": float(it.get("qty") or 0), "description": it.get("description") or "",
                              "price": None if it.get("price") in (None, "") else float(it["price"])} for it in items or []])
        return {**self.order_fees(oid), **r}

    # ---------- 故障诊断 → 故障代码（故障部位从 SIS 整机结构里选，直接读写 D365） ----------
    def order_faults(self, oid):
        o = self._d365_order(oid)
        try:
            return {"faults": self._d365.fault_codes(o["d365_id"])}
        except NeedLogin as e:
            return {"need_login": True, "message": str(e)}

    def fault_options(self, oid):
        o = self._d365_order(oid)
        return self._d365_call(self._d365.fault_options, o["d365_id"])

    def sis_structure(self, equipment):
        """这台机器在 SIS 里的整机结构（整机和下面一级）。SIS 没登录 / 过期时返回 need_login。"""
        try:
            return {"nodes": self._sis.structure(equipment or "")}
        except NeedLogin as e:
            return {"need_login": True, "message": str(e)}

    def sis_children(self, equipment, node):
        try:
            return {"nodes": self._sis.children(equipment or "", node or {})}
        except NeedLogin as e:
            return {"need_login": True, "message": str(e)}

    @_keeps_order
    def add_order_fault(self, oid, fault):
        o = self._d365_order(oid)
        r = self._d365_call(self._d365.add_fault_code, o["d365_id"], fault or {})
        return {**self.order_faults(oid), "added": r}

    @_keeps_order
    def update_order_fee(self, oid, fee_id, qty=None, price=None, is_charge=None):
        """改其他费用的数量 / 单价 / 是否收费（写回 D365，金额由 D365 重算）。"""
        o = self._d365_order(oid)
        self._d365_call(self._d365.update_other_fee, o["d365_id"], fee_id,
                        None if qty in (None, "") else float(qty), None if price in (None, "") else float(price),
                        None if is_charge is None else bool(is_charge))
        return self.order_fees(oid)

    def fix_order_fee_names(self, oid):
        """把这单名称空着 / 不是英文的其他费用改成费用类型的英文名（写回 D365）。"""
        o = self._d365_order(oid)
        fixed = self._d365_call(self._d365.fix_other_fee_names, o["d365_id"])
        return {**self.order_fees(oid), "fixed": fixed}

    def order_files(self, oid):
        """这单 D365 附件页上的照片和文件，以及能不能改照片分类、能改成哪些。D365 没登录时返回 need_login。"""
        o = self._d365_order(oid)
        try:
            files = self._d365.order_files(o["d365_id"])
            try:
                rules = self._d365.file_rules(o["d365_id"])
            except NeedLogin:
                raise
            except Exception:  # noqa: BLE001  读不到规则时照片照样能看，只是不能改分类
                rules = {"editable": False, "types": []}
            return {"files": files, "editable": rules["editable"], "types": rules["types"]}
        except NeedLogin as e:
            return {"need_login": True, "message": str(e)}

    @_keeps_order
    def set_file_type(self, oid, ids, code):
        """改几张照片的附件类型（写回 D365）。"""
        o = self._d365_order(oid)
        n = self._d365_call(self._d365.set_file_type, o["d365_id"], [str(i) for i in ids or []], str(code or ""))
        return {**self.order_files(oid), "changed": n}

    @_keeps_order
    def add_order_photo(self, oid, name, b64, code):
        """往 D365 工单附件里加一张照片（b64 是文件内容）。一次一张，界面逐张调用、显示进度。返回 {id}。"""
        o = self._d365_order(oid)
        return {"id": self._d365_call(self._d365.add_photo, o["d365_id"], str(name or ""), base64.b64decode(b64 or ""), str(code or ""))}

    def order_nodes(self, oid):
        """工单各节点时间和按节点算的路途 / 现场小时数。D365 没登录时返回 need_login。"""
        o = self._d365_order(oid)
        try:
            return self._d365.order_nodes(o["d365_id"])
        except NeedLogin as e:
            return {"need_login": True, "message": str(e)}

    @_keeps_order
    def delete_order_part(self, oid, part_id):
        o = self._d365_order(oid)
        name = self._d365_call(self._d365.delete_part, part_id)
        self._sync.sync_parts([o["d365_id"]])
        return {**self.order_parts(oid), "deleted": name}

    def apply_check(self, oid):
        o = self._d365_order(oid)
        return self._d365_call(self._d365.apply_check, o["d365_id"])

    @_keeps_order
    def set_existfault(self, oid, data=None):
        """申请借料时把工单改为「存在故障」，写回 D365 后重新检查。"""
        o = self._d365_order(oid)
        d = data or {}
        self._d365_call(self._d365.set_existfault, o["d365_id"], d.get("level"), d.get("priority"), d.get("confirm_time") or "")
        self._refresh_from_d365([o["d365_id"]])
        return self._d365_call(self._d365.apply_check, o["d365_id"])

    @_keeps_order
    def apply_parts(self, oid, receiver=None, part_ids=None):
        """申请借料：收货信息有改动时先写回工单，再调 D365「申请备件」，返回新借料单。
        part_ids：只申请勾选的待申请配件，没勾的申请后从借料单上移出（见 D365.apply_parts）。"""
        o = self._d365_order(oid)
        if receiver:
            cur = self._d365_call(self._d365.apply_check, o["d365_id"])
            new = {k: str(receiver.get(k) or "").strip() for k in ("receiver", "phone", "address")}
            if any(new[k] != (cur.get(k) or "").strip() for k in new):
                missing = [n for n, k in (("收货人", "receiver"), ("收货电话", "phone"), ("收货地址", "address")) if not new[k]]
                if missing:
                    raise ValueError(tr('请先填写{{x}}', x=join(tr(m) for m in missing)))
                self._d365_call(self._d365.set_receiver, o["d365_id"], new["receiver"], new["phone"], new["address"])
        r = self._d365_call(self._d365.apply_parts, o["d365_id"], part_ids)
        mid = r["material_id"]
        self._sync.sync_parts([o["d365_id"]])
        res = self.order_parts(oid)
        mat = next((m for m in res["materials"] if m["id"] == mid), None)
        return {**res, "material": mat or {"id": mid, "code": ""}, "released": r["released"],
                "release_failed": r["release_failed"]}

    @_keeps_order
    def release_order_part(self, oid, part_id):
        """把配件从还没提交的借料单上移出，回到待申请。"""
        o = self._d365_order(oid)
        name = self._d365_call(self._d365.release_part, part_id)
        self._sync.sync_parts([o["d365_id"]])
        return {**self.order_parts(oid), "released": name}

    def material_check(self, oid, mid):
        self._d365_order(oid)
        return self._d365_call(self._d365.material_check, mid)

    def material_form(self, oid, mid):
        self._d365_order(oid)
        return self._d365_call(self._d365.material_form, mid)

    @_keeps_order
    def save_material(self, oid, mid, data):
        o = self._d365_order(oid)
        r = self._d365_call(self._d365.save_material, mid, data or {})
        self._sync.sync_parts([o["d365_id"]])
        return {**self.order_parts(oid), "saved": r}

    def writeoff_list(self, oid):
        o = self._d365_order(oid)
        return self._d365_call(self._d365.writeoff_list, o["d365_id"])

    @_keeps_order
    def writeoff_parts(self, oid, part_ids, kind=1):
        o = self._d365_order(oid)
        n = self._d365_call(self._d365.writeoff, o["d365_id"], list(part_ids or []), int(kind))
        self._sync.sync_parts([o["d365_id"]])
        return {**self.order_parts(oid), "written_off": n}

    @_keeps_order
    def submit_material(self, oid, mid):
        o = self._d365_order(oid)
        code = self._d365_call(self._d365.submit_material, mid)
        self._sync.sync_parts([o["d365_id"]])
        return {**self.order_parts(oid), "submitted": code}

    def material_change_info(self, oid, mid):
        """借料单能不能申请变更、上面的配件行。"""
        self._d365_order(oid)
        return self._d365_call(self._d365.material_change_info, mid)

    @_keeps_order
    def request_material_change(self, oid, mid, lines, reason):
        """申请变更借料单：删掉选中的配件行，提交 BPP 审批。"""
        o = self._d365_order(oid)
        r = self._d365_call(self._d365.request_material_change, mid, list(lines or []), reason or "")
        self._sync.sync_parts([o["d365_id"]])
        return {**self.order_parts(oid), "change": r}

    def refresh_order_parts(self, oid, quiet=False):
        """从 D365 重新读取这一单（工程师、状态、时间等）和它的配件、借料/归还单。
        quiet：打开详情时的自动刷新，失败就用本地数据。工单本身有变化时返回 order_changed，界面据此重新显示。"""
        o = self._d365_order(oid)
        # 打开详情时的自动刷新：同一单 1 分钟内刚从 D365 读过就不再读（连点、改派后重开详情时）
        if quiet and time.time() - self._refreshed.get(o["id"], 0) < AUTO_REFRESH_GAP:
            return self.order_parts(oid)
        before = self._db.one("SELECT * FROM orders WHERE id=?", (o["id"],))
        try:
            self._refresh_from_d365([o["d365_id"]])
            self._sync.sync_parts([o["d365_id"]])
            self._refreshed[o["id"]] = time.time()
        except Exception as e:  # noqa: BLE001
            if not quiet:
                if isinstance(e, NeedLogin):
                    raise RuntimeError(tr('{{e}}，请先点「同步 D365」登录', e=e)) from e
                raise
            res = self.order_parts(oid)
            res["stale"] = tr('没登录 D365，显示的是上次同步的数据') if isinstance(e, NeedLogin) else tr('没连上 D365，显示的是上次同步的数据')
            res["stale_detail"] = str(e).splitlines()[0][:200] if str(e) else ""
            return res
        res = self.order_parts(oid)
        after = self._db.one("SELECT * FROM orders WHERE id=?", (o["id"],))
        res["order_changed"] = any(before.get(k) != after.get(k) for k in ORDER_LIVE_KEYS)
        return res

    def orders_since(self, day, status=""):
        """创建日期在 day 及之后的工单，按创建时间倒序。"""
        sql, p = "SELECT * FROM orders WHERE search_only=0 AND day >= ?", [day]
        if status == "未完成":
            sql += " AND status NOT IN ('已完成','已取消')"
        elif status:
            sql += " AND status=?"
            p.append(status)
        rows = self._enrich(self._db.q(sql + " ORDER BY day DESC, id DESC", p))
        lookback = int(self._db.settings().get("lookback_days") or 30)
        earliest = (date.today() - timedelta(days=lookback)).isoformat()
        return {"rows": rows, "synced_from": earliest, "beyond_sync": day < earliest}

    def sync_since(self, day):
        """从 D365 拉取 day 及之后创建的工单（超出平时同步范围时用）。"""
        return self._sync.start(since=day)

    def get_order(self, oid):
        o = self._db.one("SELECT * FROM orders WHERE id=?", (int(oid),))
        if o:
            self._enrich([o])
            if o.get("d365_id"):
                o["d365_link"] = self._d365.record_url(o["d365_id"])
        return o

    def save_order(self, data):
        fields = {k: (data.get(k) or "") for k in ORDER_EDITABLE if k in data}
        if data.get("id"):
            self._db.update_order(int(data["id"]), fields)
            return int(data["id"])
        cols = list(fields)
        return self._db.x(f"INSERT INTO orders({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                          list(fields.values()))

    def delete_order(self, oid):
        o = self._db.one("SELECT d365_id FROM orders WHERE id=?", (int(oid),))
        if o and o["d365_id"]:
            self._db.x("DELETE FROM dispatches WHERE booking_id=?", (f"so:{o['d365_id']}",))
        self._db.x("DELETE FROM orders WHERE id=?", (int(oid),))

    def open_url(self, url):
        webbrowser.open(url)

    # ---------- D365 ----------
    def login_d365(self):
        """弹出登录窗口，登录成功后自动关窗并同步一次。"""
        return self._sync.start(login_first=True)

    def site_status(self, site):
        """设置页「系统登录」：各系统是否已登录。d365 / iwms 会实际请求一次接口，sis 看 token 有效期。"""
        if site == "d365":
            r = self.check_login()
            return {"ok": r["ok"], "message": tr('已登录') if r["ok"] else r.get("message", "")}
        try:
            if site == "sis":
                s = self._sis.status()
                return {"ok": s["logged_in"], "message": tr('已登录，{{s}} 前有效', s=s['expires']) if s["logged_in"]
                        else tr('未登录或登录已过期（SIS 登录 12 小时有效）')}
            if site == "gsc":
                s = self._gsc.status()
                return {"ok": s["logged_in"], "message": tr('已登录') if s["logged_in"] else tr('未登录或登录已过期')}
            if site == "wp":
                ok = self._remote.call("check")["wp"]["ok"] if self._remote.configured() else self._wp.status()["logged_in"]
                return {"ok": ok, "message": tr('已登录') if ok else tr('未登录或登录已过期')}
            if site == "iwms":
                s = self._iwms.status()
                return {"ok": s["logged_in"], "message": tr('已登录') if s["logged_in"]
                        else tr('未登录或登录已过期（约 24 小时有效）')}
        except Exception as e:  # noqa: BLE001 - 网络问题等，显示给用户
            return {"ok": None, "message": str(e).splitlines()[0][:200]}
        raise ValueError(tr('未知系统：{{site}}', site=site))

    def check_login(self):
        try:
            me = self._d365.whoami()
            self._sync.state["need_login"] = False
            return {"ok": True, "user_id": me.get("UserId", "")}
        except NeedLogin as e:
            self._sync.state["need_login"] = True
            return {"ok": False, "message": str(e)}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": str(e)}

    def search_d365(self, keyword):
        """查工单：按机台号、服务订单号或 Udesk 工单号直接查 D365（全部来源、不限时间、不限网点）。只读，不写本地。"""
        keyword = (keyword or "").strip()
        if not keyword:
            return {"ok": True, "rows": [], "exact": True}
        try:
            recs, exact = self._d365.search(keyword)
        except NeedLogin as e:
            return {"ok": False, "need_login": True, "message": str(e)}
        rows = [normalize(r) for r in recs]
        for r in rows:
            r.pop("d365_json", None)
            o = self._db.one("SELECT search_only FROM orders WHERE d365_id=?", (r["d365_id"],))
            r["in_list"] = bool(o) and not o["search_only"]
        return {"ok": True, "rows": rows, "exact": exact}

    def open_d365_order(self, d365_id):
        """打开查工单的结果：存一条本地记录（详情页的读取和操作都按本地工单走），返回本地 id。
        还不在订单清单里的只标记为查看，不进清单、排班和统计。"""
        recs = self._d365_call(self._d365.by_ids, [d365_id])
        if not recs:
            raise ValueError(tr('D365 里没有找到这张工单'))
        self._sync.upsert(normalize(recs[0]), self._db.settings(), search_only=True)
        return self._db.one("SELECT id FROM orders WHERE d365_id=?", (d365_id,))["id"]

    def keep_order(self, oid):
        """把查工单打开的工单加入订单清单（也进排班和统计）。"""
        self._promote(int(oid))
        return self.get_order(oid)

    def add_from_d365(self, number):
        recs = self._d365.find(number)
        engineers = self._db.engineers(include_inactive=True)
        s = self._db.settings()
        for rec in recs:
            row = normalize(rec)
            self._sync.upsert(row, s, promote=True)
            if s.get("d365_to_dispatch", True):
                self._sync.sync_dispatch(row, engineers)
        return len(recs)

    # ---------- 在 Udesk 建服务订单（三一中间件） ----------
    def udesk_options(self):
        s = self._db.settings()
        return {"process_types": self._udesk.process_types(), "channels": SOURCE_CHANNELS,
                "agent_id": s.get("udesk_agent_id") or "", "udesk_url": s.get("udesk_url") or ""}

    def udesk_lookup(self, equipment_no):
        return self._udesk.lookup(equipment_no or "")

    def udesk_engineers(self, keyword, country):
        return self._udesk.engineers(keyword or "", country or "")

    def udesk_check(self, form):
        return self._udesk.check(form or {})

    def udesk_create(self, form):
        """建单后马上从 D365 拉这单进订单清单（中间件推送到 D365 可能要等一会，拉不到就等下次同步）。"""
        r = self._udesk.create(form or {})
        imported, oid = 0, None
        if r.get("crm"):
            try:
                imported = self.add_from_d365(r["crm"])
            except Exception as e:  # noqa: BLE001 - 没登录 D365 等，不影响建单结果
                r["import_error"] = str(e).splitlines()[0][:200]
            o = self._db.one("SELECT id FROM orders WHERE service_order_no=? OR udesk_no=?", (r["crm"], r["svc"]))
            oid = o and o["id"]
        return {**r, "imported": imported, "order_id": oid}

    # ---------- 写回 D365 ----------
    def _d365_order(self, oid) -> dict:
        o = self._db.one("SELECT id, d365_id, service_order_no FROM orders WHERE id=?", (int(oid),))
        if not o or not o["d365_id"]:
            raise ValueError(tr('这条订单不是从 D365 同步来的，无法写回 D365'))
        return o

    def _promote(self, oid: int):
        """这单转为正式工单：进订单清单、排班和统计。"""
        o = self._db.one("SELECT * FROM orders WHERE id=?", (oid,))
        if o and o["search_only"]:
            self._db.update_order(oid, {"search_only": 0})
            o["search_only"] = 0
            if self._db.settings().get("d365_to_dispatch", True):
                self._sync.place_order(o)

    def _refresh_from_d365(self, d365_ids: list[str]):
        """写入后立即从 D365 读回最新数据，并同步派单记录和排班表。"""
        s, engineers = self._db.settings(), self._db.engineers(include_inactive=True)
        for rec in self._d365.by_ids(d365_ids):
            row = normalize(rec)
            self._sync.upsert(row, s)
            if s.get("d365_to_dispatch", True):
                self._sync.sync_dispatch(row, engineers)

    def order_word(self, oid):
        """下载这单的电子工单（Word），同 D365 服务订单「服务完工」标签页的「下载 Word」。只读，不改 D365。"""
        o = self._db.one("SELECT d365_id FROM orders WHERE id=?", (int(oid),))
        if not o or not o["d365_id"]:
            raise ValueError(tr('这条订单不是从 D365 同步来的，没有电子工单'))
        name, data = self._d365_call(self._d365.service_order_word, o["d365_id"])
        return self._save_xlsx(data, name, "Word 文件 (*.docx)")

    def d365_engineers(self, oid, keyword=""):
        o = self._d365_order(oid)
        rows = self._d365.engineer_list(o["d365_id"], keyword or "")
        engineers = self._db.engineers()
        for r in rows:  # 人员表里的人排在前面，并标出本地姓名
            r["local"] = (logic.match_engineer(engineers, r["name"]) or {}).get("name", "")
        rows.sort(key=lambda r: (not r["local"], r["name"].lower()))
        return rows

    def d365_assign(self, oids, person_id, person_name=""):
        """把一单或多单派给 / 转派给 D365 里的某位工程师，逐单返回结果。"""
        results, done = [], []
        for oid in oids if isinstance(oids, list) else [oids]:
            o = self._d365_order(oid)
            try:
                verb = self._d365.assign_engineer(o["d365_id"], person_id)
                results.append({"id": o["id"], "no": o["service_order_no"], "ok": True, "message": (tr('已派工给 {{name}}', name=person_name) if verb == '派工' else tr('已转派给 {{name}}', name=person_name))})
                done.append(o["d365_id"])
                self._promote(o["id"])
            except NeedLogin:
                raise
            except Exception as e:  # noqa: BLE001 - 单张失败不影响其它
                results.append({"id": o["id"], "no": o["service_order_no"], "ok": False, "message": str(e)})
        if done:
            self._refresh_from_d365(done)
        return results

    @_keeps_order
    def d365_set_appointment(self, oid, value):
        """value 形如 '2026-10-28T09:30'（本机时间）。"""
        o = self._d365_order(oid)
        self._d365.set_appointment(o["d365_id"], datetime.fromisoformat(value).astimezone())
        self._refresh_from_d365([o["d365_id"]])
        return self.get_order(oid)

    def open_udesk(self):
        webbrowser.open(self._db.settings().get("udesk_url") or "https://sany.s5.udesk.cn/entry/")

    def start_sync(self):
        return self._sync.start()

    def sync_state(self):
        return self._sync.state

    # ---------- Excel ----------
    def import_excel(self, b64):
        return excel_io.import_workbook(self._db, base64.b64decode(b64))

    def export_excel(self, start, days):
        return self._save_xlsx(excel_io.export_workbook(self._db, start, int(days)),
                               f"工程师排班表_{date.today():%Y%m%d}.xlsx")

    def _save_xlsx(self, data: bytes, name: str, file_type: str = "Excel 文件 (*.xlsx)"):
        """桌面模式弹保存对话框；网页模式把内容交给前端下载。"""
        if self._window is not None:
            import webview
            path = self._window.create_file_dialog(webview.SAVE_DIALOG, save_filename=name,
                                                   file_types=(file_type,))
            if not path:
                return {"saved": False}
            path = path if isinstance(path, str) else path[0]
            with open(path, "wb") as f:
                f.write(data)
            return {"saved": True, "path": path}
        return {"saved": False, "name": name, "b64": base64.b64encode(data).decode()}

    # ---------- 工作量 ----------
    def workload(self, day_from, day_to):
        return workload.summary(self._db, day_from, day_to)

    def workload_detail(self, key, day_from, day_to):
        return workload.detail(self._db, key, day_from, day_to)

    def export_workload(self, day_from, day_to):
        return self._save_xlsx(excel_io.export_workload(self._db, day_from, day_to),
                               f"工程师工作量_{day_from}_{day_to}.xlsx")

    def open_data_dir(self):
        webbrowser.open(app_dir().as_uri())

    def shutdown(self):
        self._remote.close()
        self._browser.shutdown()


def call(api: Api, method: str, args: list):
    """网页模式的分发入口：只允许调用公开方法。"""
    if method.startswith("_") or not callable(getattr(api, method, None)):
        raise AttributeError(tr('没有这个接口：{{method}}', method=method))
    return json.loads(json.dumps(getattr(api, method)(*args), ensure_ascii=False, default=str))
