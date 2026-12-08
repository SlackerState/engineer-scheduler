"""同步：从 D365 拉取 Udesk 创建的服务订单 → 写入订单清单 → 按预约时间同步派单记录和排班表。"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

from .i18n import join, tr
from . import logic
from .browser import NeedLogin
from .d365 import D365, FINAL_CODES, MAT_BORROW, normalize
from .db import DB

D365_COLUMNS = ["udesk_no", "order_type", "d365_status", "d365_status_code", "appointment",
                "dispatch_time", "setoff_time", "arrival_time", "complete_time", "address",
                "contact", "network", "model", "warranty", "d365_json"]
FILL_IF_EMPTY = ["day", "service_order_no", "customer", "serial", "problem"]


# 配件同步字段版本：改了 PART_SELECT 就加 1，下次同步会全量重拉配件
PARTS_SYNC_V = 5


class Syncer:
    def __init__(self, db: DB, d365: D365):
        self.db, self.d365 = db, d365
        self.lock = threading.Lock()
        self.new_erp: list[str] = []  # 最近一次配件同步里新拿到 ERP 号的借料单
        self.state = {"running": False, "last_run": "", "ok": None, "message": tr('尚未同步'),
                      "need_login": False, "log": []}
        threading.Thread(target=self._auto_loop, name="auto-sync", daemon=True).start()

    def _log(self, msg: str):
        self.state["log"] = (self.state["log"] + [f"{datetime.now():%H:%M:%S} {msg}"])[-200:]

    def start(self, interactive: bool = True, login_first: bool = False, since: str | None = None) -> bool:
        """interactive：没登录时弹出登录窗口（自动同步时不弹）；login_first：先登录再同步；
        since：'YYYY-MM-DD'，拉取这天及之后创建的订单（默认按设置里的回看天数）。"""
        if not self.lock.acquire(blocking=False):
            return False
        self.state.update(running=True, message=tr('同步中…'))
        threading.Thread(target=self._run_locked, args=(interactive, login_first, since),
                         name="sync", daemon=True).start()
        return True

    def _login(self):
        self.state["message"] = tr('请在弹出的浏览器窗口里登录 D365（5 分钟内），登录后会自动继续…')
        self._log(tr('等待登录 D365…'))
        self.d365.login()
        self.state["need_login"] = False
        self._log(tr('D365 登录成功'))
        self.state["message"] = tr('登录成功，同步中…')

    def _run_locked(self, interactive: bool, login_first: bool, since: str | None = None):
        try:
            if login_first:
                self._login()
            try:
                summary = self.run(since)
            except NeedLogin:
                if not interactive or login_first:
                    raise
                self._login()
                summary = self.run(since)
            self.state.update(ok=True, need_login=False, message=summary)
        except NeedLogin as e:
            self.state.update(ok=False, need_login=True, message=tr('{{e}}，请点「同步 D365」重新登录', e=e))
        except Exception as e:  # noqa: BLE001 - 错误显示给用户
            self.state.update(ok=False, message=tr('同步失败：{{e}}', e=e))
        finally:
            self._log(self.state["message"])
            self.state.update(running=False, last_run=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            self.lock.release()

    def _auto_loop(self):
        while True:
            time.sleep(30)
            s = self.db.settings()
            if not s.get("auto_sync") or self.state["running"] or self.state["need_login"]:
                continue
            last = self.state["last_run"]
            due = not last or datetime.now() - datetime.strptime(last, "%Y-%m-%d %H:%M:%S") >= \
                timedelta(minutes=max(1, int(s.get("sync_interval_min") or 15)))
            if due:
                self.start(interactive=False)

    # ---------- 主流程 ----------
    def run(self, since_day: str | None = None) -> str:
        s = self.db.settings()
        sources = [int(x) for x in str(s.get("order_sources") or "").replace("，", ",").split(",") if x.strip()]
        network = (s.get("network_filter") or "").strip()
        if since_day:  # 本机当天 0 点
            since = datetime.fromisoformat(since_day).astimezone().astimezone(timezone.utc)
        else:
            since = datetime.now(timezone.utc) - timedelta(days=int(s.get("lookback_days") or 30))
        self._log(tr('从 D365 拉取 {{astimezone}} 之后创建的订单…', astimezone=format(since.astimezone(), '%Y-%m-%d')))
        recs = self.d365.list_orders(since, sources)
        seen = {r["mcs_serviceorderid"] for r in recs}
        # 回看期之外、但本地还没完结的订单也刷新一下状态
        pending = [r["d365_id"] for r in self.db.q(
            "SELECT d365_id FROM orders WHERE d365_id IS NOT NULL AND search_only=0 AND status NOT IN ('已完成','已取消')")
            if r["d365_id"] not in seen]
        if pending:
            recs += self.d365.by_ids(pending)
        new = upd = skipped = 0
        engineers = self.db.engineers(include_inactive=True)
        synced_ids = []
        for rec in recs:
            row = normalize(rec)
            if network and row["network"] and row["network"] != network:
                skipped += 1
                continue
            created = self.upsert(row, s, promote=True)
            new += created
            upd += not created
            synced_ids.append(row["d365_id"])
            if s.get("d365_to_dispatch", True):
                self.sync_dispatch(row, engineers)
        msg = tr('同步完成：新增 {{new}} 单，更新 {{upd}} 单', new=new, upd=upd)
        if skipped:
            msg += tr('，跳过其它网点 {{skipped}} 单', skipped=skipped)
        # 配件新增了同步字段（如消耗数量）后，第一次同步把本地所有 D365 工单的配件都重拉一遍，
        # 否则回看期外、已完结的老工单会一直停留在旧数据
        full = int(s.get("parts_synced_v") or 0) < PARTS_SYNC_V
        part_ids = synced_ids
        if full:
            part_ids = list(dict.fromkeys(synced_ids + [r["d365_id"] for r in self.db.q(
                "SELECT d365_id FROM orders WHERE d365_id IS NOT NULL AND d365_id <> ''")]))
        try:
            n_parts, n_mats = self.sync_parts(part_ids)
            if full:
                self.db.set_raw_setting("parts_synced_v", PARTS_SYNC_V)
            msg += tr('；配件 {{n_parts}} 条、借料/归还单 {{n_mats}} 张', n_parts=n_parts, n_mats=n_mats)
            if self.new_erp:
                codes = join(self.new_erp) if len(self.new_erp) <= 5 else tr('等 {{n}} 张', n=len(self.new_erp))
                msg += tr('；借料单 {{codes}} 已拿到 ERP 号（可在「配件 → 借料邮件」复制邮件）', codes=codes)
        except NeedLogin:
            raise
        except Exception as e:  # noqa: BLE001 - 配件同步失败不影响工单同步
            self._log(tr('配件同步失败：{{e}}', e=e))
            msg += tr('；配件同步失败（见同步日志）')
        self.d365.browser.save_state()
        return msg

    def sync_parts(self, order_ids: list[str]) -> tuple[int, int]:
        """拉取这些工单的服务配件、领料/借料/归还单、核销单和处理进度，整单替换本地记录（D365 里删掉的也会消失）。"""
        if not order_ids:
            return 0, 0
        parts = self.d365.parts_for(order_ids)
        mats = self.d365.materials_for(order_ids)
        progress = self.d365.progress_for(order_ids)
        wos = self.d365.writeoffs_for(order_ids)
        try:  # 变更单读不到（如没有权限）不影响其它配件数据，保留上次的
            changes = self.d365.material_changes_for(mats) if mats else []
        except NeedLogin:
            raise
        except Exception as e:  # noqa: BLE001
            self._log(tr('借料单变更单读取失败：{{e}}', e=str(e).splitlines()[0][:200] if str(e) else e))
            changes = None
        with self.db.lock:
            marks = ",".join("?" * len(order_ids))
            had_erp = {r["id"] for r in self.db.q(f"SELECT id FROM material_orders WHERE order_d365_id IN ({marks}) "
                                                  "AND sap_number <> ''", order_ids)}
            self.db.conn.execute(f"DELETE FROM parts WHERE order_d365_id IN ({marks})", order_ids)
            self.db.conn.execute(f"DELETE FROM material_orders WHERE order_d365_id IN ({marks})", order_ids)
            self.db.conn.execute(f"DELETE FROM order_progress WHERE order_d365_id IN ({marks})", order_ids)
            self.db.conn.execute(f"DELETE FROM writeoff_docs WHERE order_d365_id IN ({marks})", order_ids)
            if changes is not None:
                self.db.conn.execute(f"DELETE FROM material_changes WHERE order_d365_id IN ({marks})", order_ids)
            for table, rows in (("parts", parts), ("material_orders", mats), ("order_progress", progress),
                                ("writeoff_docs", wos), ("material_changes", changes or [])):
                for r in rows:
                    cols = list(r)
                    self.db.conn.execute(f"INSERT OR REPLACE INTO {table}({','.join(cols)}) "
                                         f"VALUES({','.join('?' * len(cols))})", [r[c] for c in cols])
            self.db.conn.commit()
        # 借料单审批后拿到 ERP 号：同步结果里提示，可以去复制借料邮件
        self.new_erp = [m["code"] for m in mats if m.get("sap_number") and m["id"] not in had_erp
                        and m.get("type_code") == MAT_BORROW]
        return len(parts), len(mats)

    def upsert(self, row: dict, s: dict, search_only: bool = False, promote: bool = False) -> bool:
        """search_only：新建时标记为只是查看；promote：已有的「只是查看」工单转为正式进订单清单。"""
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        cur = self.db.one("SELECT * FROM orders WHERE d365_id=?", (row["d365_id"],))
        if not cur and row["service_order_no"]:
            # 从 Excel 导入的旧记录只有服务订单号，这里把它和 D365 关联起来
            cur = self.db.one("SELECT * FROM orders WHERE d365_id IS NULL AND service_order_no=?",
                              (row["service_order_no"],))
        if not cur:
            cols = ["d365_id", *FILL_IF_EMPTY, "engineer", "status", *D365_COLUMNS, "synced_at", "search_only"]
            vals = [row["d365_id"], *(row[c] for c in FILL_IF_EMPTY), row["engineer"],
                    row["status"] or "待处理", *(row[c] for c in D365_COLUMNS), now, int(search_only)]
            self.db.x(f"INSERT INTO orders({','.join(cols)}) VALUES({','.join('?' * len(cols))})", vals)
            return True
        fields = {c: row[c] for c in D365_COLUMNS}
        fields.update(d365_id=row["d365_id"], synced_at=now)
        if promote:
            fields["search_only"] = 0
        for c in FILL_IF_EMPTY:
            if not cur.get(c) and row[c]:
                fields[c] = row[c]
        # 工程师以 D365 为准：D365 改派、撤销派工（变成空）都要跟着变。只有 Excel 导入、
        # 第一次和 D365 关联的老记录，D365 里没有工程师时保留 Excel 里填的
        if row["engineer"] or cur.get("d365_id"):
            fields["engineer"] = row["engineer"]
        if s.get("d365_status_overrides_local", True) and row["status"]:
            fields["status"] = row["status"]
        self.db.update_order(cur["id"], fields)
        return False

    def sync_dispatch(self, row: dict, engineers: list[dict]):
        o = self.db.one("SELECT * FROM orders WHERE d365_id=?", (row["d365_id"],))
        if o:
            self.place_order(o, engineers)

    def place_order(self, o: dict, engineers: list[dict] | None = None):
        """工单 → 派单记录（每单一条）。上门时间按 实际到达 > 出发 > 本地计划；
        D365 的预约上门时间是考核截止，往往比实际晚很多天，不用来排班。时间变了会自动挪动。"""
        if not o.get("d365_id") or o.get("search_only"):
            return
        engineers = engineers if engineers is not None else self.db.engineers(include_inactive=True)
        key = f"so:{o['d365_id']}"
        old = self.db.q("SELECT * FROM dispatches WHERE booking_id=?", (key,))
        eng = logic.match_engineer(engineers, o["engineer"])
        v = logic.visit_of(o, int(self.db.settings().get("noon_hour") or 12))
        want = (v["day"], eng["id"], v["slot"]) if eng and v else None
        keep = None
        for d in old:
            if want and (d["day"], d["engineer_id"], d["slot"]) == want and keep is None:
                keep = d
            else:
                self.db.x("DELETE FROM dispatches WHERE id=?", (d["id"],))
                logic.unmark_out(self.db, d["engineer_id"], d["day"], d["slot"])
        if not want:
            return
        info = (o["customer"], o["address"], o["service_order_no"])
        if keep:
            self.db.x("UPDATE dispatches SET customer=?, address=?, order_no=? WHERE id=?", (*info, keep["id"]))
            return
        day, eid, slot = want
        self.db.x("INSERT INTO dispatches(day, engineer_id, slot, customer, address, order_no, source, booking_id) "
                  "VALUES(?,?,?,?,?,?, 'd365', ?)", (day, eid, slot, *info, key))
        warn = logic.mark_out(self.db, eid, day, slot)
        if warn:
            self._log(f"{o['service_order_no']} {eng['name']} {day}：{warn}")

    def rebuild_dispatches(self) -> int:
        """按当前规则重排所有 D365 工单的派单（升级后、改了人员别名后用）。"""
        engineers = self.db.engineers(include_inactive=True)
        rows = self.db.q("SELECT * FROM orders WHERE d365_id IS NOT NULL")
        for o in rows:
            self.place_order(o, engineers)
        return len(rows)
