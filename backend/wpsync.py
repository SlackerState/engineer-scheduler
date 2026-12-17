"""WorkPal 同步：工程师只用 WorkPal，D365 由软件跟着写。

D365 → WorkPal：派给试点工程师的新单（服务订单和检验单 PDI / 交机等，启用同步之后派工的），在 WorkPal 里建好工单（Client Reference = D365 订单号）
  并指派给这位工程师；D365 里改派了，WorkPal 里跟着取消指派；取消了（包括完工以后才取消的），
  WorkPal 里把工单删掉，工程师已经在上面干过活的不删、只取消指派。
WorkPal → D365：读每单的操作记录（action-log），工程师的接收、开始 / 停止出发、开始作业、暂停、加备注、完成，
  按 D365 表单按钮的做法推进状态（服务订单见 fieldops.py，检验单见 inspectionops.py，两者接口相同、状态码不同），
  再把节点时间改成实际时间、操作人改成工程师。
  电脑关着的时候没同步也不要紧：下次运行时按顺序补上，时间仍是工程师实际操作的时间。

本地表：wp_links（D365 订单 ↔ WorkPal 工单，处理到哪条操作记录）、wp_log（同步日志）、wp_clients（D365 客户 ↔ WorkPal 客户）。
"""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path
import time
from datetime import datetime, timedelta, timezone

from .i18n import tr
from .browser import NeedLogin
from .d365 import FV
from .db import DB
from . import fieldops as F
from .inspectionops import InspectionOps
from .workpal import (A_COMPLETED, A_FILE, A_FORM, A_TRAVEL_RESUME, A_NOTE, A_NOTE_EDIT, A_PAUSED, A_RECEIVED, A_STARTED, A_TRAVEL_START, A_TRAVEL_STOP, WorkPal, norm_name,
                      postcode, uk_local, utc)

SCHEMA = """
CREATE TABLE IF NOT EXISTS wp_links (
    d365_id TEXT PRIMARY KEY,
    order_no TEXT DEFAULT '',
    customer TEXT DEFAULT '',
    engineer TEXT DEFAULT '',
    personnel_id TEXT DEFAULT '',
    user_id TEXT DEFAULT '',         -- 工程师在 D365 的系统用户（改操作人用）
    kind TEXT NOT NULL DEFAULT 'so', -- so 服务订单 / co 检验单（PDI、交机等）
    wp_job_id TEXT DEFAULT '',
    wp_job_ref TEXT DEFAULT '',
    wp_user_id TEXT DEFAULT '',
    last_action_id INTEGER NOT NULL DEFAULT 0,
    d365_status INTEGER,
    d365_status_name TEXT DEFAULT '',
    hours REAL,                      -- 工程师在 WorkPal 备注里写的当前工作小时（现场完工要用）
    form_hours REAL,                 -- SANY Service Report 表单里填的工作小时（比备注优先）
    status_done_to INTEGER NOT NULL DEFAULT 0,  -- 手动关联：WorkPal 这条操作和之前的状态操作 D365 已经有了，不再写
    state TEXT NOT NULL DEFAULT 'open',  -- open 同步中 / done 已完工 / cancelled 已取消 / handed_off 改派给非试点工程师 / error
    error TEXT DEFAULT '',
    retries INTEGER NOT NULL DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS wp_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT DEFAULT (datetime('now', 'localtime')),
    level TEXT DEFAULT 'info',      -- info / ok / warn / error
    order_no TEXT DEFAULT '',
    msg TEXT DEFAULT '',
    kind TEXT DEFAULT ''            -- 分类，见 WpSync.log
);
CREATE TABLE IF NOT EXISTS wp_files (
    doc_id TEXT PRIMARY KEY,         -- WorkPal 的 DOC-…
    d365_id TEXT NOT NULL,
    file_id TEXT DEFAULT '',         -- D365 的文件号
    name TEXT DEFAULT '',
    at TEXT DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS wp_part_lines (
    sp_id TEXT PRIMARY KEY,          -- D365 服务配件 mcs_servicepartid
    d365_id TEXT NOT NULL,
    prt_id TEXT DEFAULT '',          -- 列到 WorkPal 工单 Parts 的那一行 PRT-…
    code TEXT DEFAULT '',
    qty REAL,                        -- 列过去的数量（Required），也是消耗的上限
    used REAL,                       -- 写进 D365 的消耗数量（完工时写；空 = 还没写）
    at TEXT DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS wp_tasks (
    task_id TEXT PRIMARY KEY,        -- WorkPal 的 TSK-…
    d365_id TEXT NOT NULL,
    text TEXT DEFAULT '',            -- 上次写进 D365 处理进度的内容（改了才再写）
    at TEXT DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS wp_part_notes (
    d365_id TEXT PRIMARY KEY,        -- 上次写进 WorkPal 的配件 / 借料进度（变了才再写）
    text TEXT DEFAULT '',
    at TEXT DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS wp_vehicle (
    d365_id TEXT PRIMARY KEY,        -- 这单的服务车：出发时领车、完工时还车
    miles TEXT DEFAULT '',           -- 工程师在 WorkPal 写的 Van Mileage 里程 {备注号: 里程}，按先后
    form_before REAL,                -- SANY Service Report 表单里填的出发 / 完工里程（比备注优先）
    form_after REAL,
    apply_id TEXT DEFAULT '',        -- D365 用车申请
    apply_name TEXT DEFAULT '',
    vehicle_id TEXT DEFAULT '',
    vehicle_name TEXT DEFAULT '',
    picked INTEGER NOT NULL DEFAULT 0,   -- 领用记录 / 工单服务车 / 车辆使用中 已写
    returned_api INTEGER NOT NULL DEFAULT 0,  -- 已调 D365 还车接口
    returned_at TEXT DEFAULT '',
    skip TEXT DEFAULT '',            -- app = 工程师自己在 App / D365 领过车；no-vehicle = 没找到车
    tries INTEGER NOT NULL DEFAULT 0,
    error TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS wp_clients (
    account_id TEXT PRIMARY KEY,
    wp_client_id TEXT NOT NULL,
    wp_group_id TEXT NOT NULL,
    name TEXT DEFAULT ''
);
"""

MAX_RETRIES = 5
NOTE_SETTLE = 300  # 配件进度备注：内容不再变 5 分钟才写
LOG_KEEP = 3000
CACHE_SECONDS = 30 * 60
# D365 订单类型 → WorkPal 的工单类型 id、优先级 id（WorkPal 设置里的 job_types / PRIORITY_CODES）
#   召请（维修 30）→ VOR / VOR；保养 80 → Routine Maintenance / Routine；开机 20、交机 50 → Machine PDI / Routine
JOB_TYPE = {30: ("1", "2"), 80: ("2", "1"), 20: ("8", "1"), 50: ("8", "1")}
JOB_TYPE_DEFAULT = ("2", "1")
# D365 订单类型的英文名（mcs_ordertype 选项的 1033 标签）：WorkPal 工单描述给英国工程师看，不用中文显示名
ORDER_TYPE_EN = {1: "Shipment PDI", 10: "Arrival PDI", 20: "Startup Order", 30: "Repair", 40: "Tech Improve",
                 50: "EQUIP. Handover", 60: "Patrol Inspection", 70: "Stock Inspection", 80: "Maintenance",
                 90: "Advance Order", 100: "Overhaul shop order", 110: "Engine Repair Form"}
# 备注内容里的当前工作小时：「Hours: 1234」「Hours 1234.5」「Hrs 1234」「Hour meter 1234」（WorkPal 没有 Hours 这种备注类型）
_NUM = r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"  # 1234、1234.5、2,500
HOURS_IN_NOTE = re.compile(r"\b(?:machine\s+)?(?:hours?|hrs?|hour\s*meter|hourmeter)\b\s*(?:reading)?\s*[:=\-]?\s*" + _NUM
                           + r"|工作小时\s*[:：]?\s*" + _NUM, re.I)
RISK_FORM = re.compile(r"added a completed .*risk assessment", re.I)  # WorkPal 的 Dynamic Risk Assessment 表单提交了
NOTE_TYPE = re.compile(r"(?:added|edited) an? (.+?) note", re.I)  # 操作记录「Lee Ryan added a Van Mileage note.」里的备注类型
MILEAGE_NOTE = re.compile(r"mileage", re.I)  # WorkPal 的 Van Mileage 备注：车的里程表读数（还车时填用车前 / 后里程）
# 维修完工表单 SANY Service Report（WorkPal Preferences → Forms 里建的）：按字段的标题认，字段名是 WorkPal 生成的
REPORT_FORM = re.compile(r"sany service report", re.I)
REPORT_FIELDS = {"hours": re.compile(r"machine hours|hour meter reading", re.I),
                 "before": re.compile(r"mileage when you set off", re.I),
                 "after": re.compile(r"mileage when you finished", re.I)}


def note_number(text: str) -> float | None:
    m = re.search(_NUM, text or "")
    return float(m.group(1).replace(",", "")) if m else None


def trip_miles(readings: list[float]) -> tuple[float, float]:
    """用车前 / 后里程：两条以上 = 第一条和最后一条里程表读数。
    不到两条记 0（只有一条时分不清是出发还是完工的读数，乱填不如留给办公室补）。"""
    if len(readings) >= 2:
        return readings[0], readings[-1]
    return 0.0, 0.0


STATUS_ACTIONS = (A_RECEIVED, A_TRAVEL_START, A_TRAVEL_RESUME, A_TRAVEL_STOP, A_STARTED, A_PAUSED)
WORK_ACTIONS = (A_TRAVEL_START, A_TRAVEL_RESUME, A_TRAVEL_STOP, A_STARTED, 73, A_PAUSED, A_COMPLETED, A_FORM, A_FILE, 59)  # 73 恢复作业、59 签名


def has_work(log: list[dict], wp_user_id: str) -> bool:
    """这张 WorkPal 工单上有没有干过活的记录（出行、作业、表单、照片、签名；工程师自己写的备注、Task 也算）。
    删工单不能恢复，有这些记录的不自动删。"""
    return any(int(a.get("action_id") or 0) in WORK_ACTIONS
               or (a.get("meta_user") == wp_user_id and (int(a.get("action_id") or 0) in (A_NOTE, A_NOTE_EDIT)
                                                         or str(a.get("related_id") or "").startswith("TSK-"))) for a in log)


PAUSE_SETTLE_SEC = 300  # 暂停后这么久内就完成了：是 App 点完成时自动停计时，不是真的暂停维修


def timer_stop_pause(pause: dict, later: list[dict], now: datetime) -> str:
    """WorkPal App 点完成时先自动记一条「paused」停计时，几秒后才是「completed」：这条暂停不该在 D365 写暂停维修
    （不然 D365 多一条恢复时间早于暂停时间的暂停记录）。
    返回 skip 跳过这条暂停 / wait 刚暂停、后面还没别的状态操作，下一轮再看 / 空 真的暂停维修。"""
    t = utc(pause.get("timestamp"))
    nxt = next((b for b in later if int(b.get("action_id") or 0) in (*STATUS_ACTIONS, A_COMPLETED)), None)
    if nxt is None:
        return "wait" if t and now - t < timedelta(seconds=PAUSE_SETTLE_SEC) else ""
    t2 = utc(nxt.get("timestamp"))
    if int(nxt.get("action_id") or 0) == A_COMPLETED and t and t2 and t2 - t <= timedelta(seconds=PAUSE_SETTLE_SEC):
        return "skip"
    return ""


def assignee_ids(job: dict | None) -> list[str]:
    """WorkPal 工单列表里的 assignees（JSON 串或列表）→ 指派的人（USR-…）。"""
    a = (job or {}).get("assignees") or []
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except ValueError:
            a = []
    return [x["uri"].rsplit("/", 1)[-1] for x in a if isinstance(x, dict) and x.get("uri")]


def status_done_to(log: list[dict], wp_user_id: str, status: int, ops) -> int:
    """手动关联时 D365 已经在某个状态：工程师在 WorkPal 里最后一次到这个状态的那条操作号。
    它和之前的状态操作（接收、出发、到达、暂停）不再写 D365，免得改掉 D365 已有的状态；之后的照常写。没有对应的返回 0。"""
    level = {A_RECEIVED: ops.ACCEPTED, A_TRAVEL_START: ops.DEPARTED, A_TRAVEL_RESUME: ops.DEPARTED,
             A_TRAVEL_STOP: ops.ARRIVED, A_STARTED: ops.ARRIVED, A_PAUSED: ops.PAUSE}
    ids = [int(a.get("id") or 0) for a in log if a.get("meta_user") == wp_user_id
           and level.get(int(a.get("action_id") or 0)) is not None and level[int(a.get("action_id") or 0)] == status]
    return max(ids, default=0)


def report_values(fields: dict, data: dict) -> dict:
    """SANY Service Report 填的值 → {hours, before, after}（没填的不给）。fields 是表单模板的字段，data 是填的值。"""
    out = {}
    for key, f in fields.items():
        label = (f.get("label_text") or "") if isinstance(f, dict) else ""
        for name, pat in REPORT_FIELDS.items():
            if name not in out and pat.search(label):
                v = note_number(str(data.get(key) or ""))
                if v is not None:
                    out[name] = v
    return out


def note_hours(text: str) -> float | None:
    m = HOURS_IN_NOTE.search(text or "")
    return float((m.group(1) or m.group(2)).replace(",", "")) if m else None


# 工程师在 WorkPal 给照片写的说明 → D365 工单附件的类型（D365 附件页的分类）；对不上的算「其他照片」
# 类型代码和名字见 D365 语言包 ms_languagefile_2052 的 mcs_serviceorder_filetype_*（按顺序匹配，先到先得）
FILE_TYPE_OTHER_PHOTO = FILE_TYPE_OTHER_FILE = "011"   # 其他照片
FILE_TYPES: list[tuple[str, str]] = [
    (r"serial|name ?plate|\bplate\b|\bvin\b|\bpin\b|s/n|铭牌", "001"),                 # 铭牌号
    (r"hour|\bhrs?\b|hour ?meter|工时|小时", "003"),                                     # 工时小时照
    (r"(start|depart|before|leav).*(mileage|odometer)|(mileage|odometer).*(start|depart|before|leav)", "007"),  # 出发前里程照
    (r"mileage|odometer|里程", "008"),                                                     # 到达后里程照
    (r"job ?sheet|work ?sheet|work ?order|service ?report|工作单", "009"),                 # 服务工作单照
    (r"old.*new|new.*old|replaced|replacement|old part|new part|新旧", "006"),             # 换件新旧对比照
    (r"(fault|damage|leak|broken|crack|issue).*(wide|overall|area|distance|far|general|location)"
     r"|(wide|overall|area|distance|far|general|location).*(fault|damage|leak|broken|crack|issue)|故障远", "005"),  # 故障远照（维修单有故障时 D365 必传）
    (r"fault|damage|leak|broken|crack|issue|error|close|故障", "004"),                     # 故障近照
    (r"whole|overall|machine|front|back|rear|side|left|right|整机", "002"),                # 整机远照
    (r"customer|客户", "013"),                                                             # 与客户合影
]


# 检验单另有的附件类型（D365 语言包 mcs_consultationorder_filetype_*；前面这些代码和服务订单相同）
CO_FILE_TYPES: list[tuple[str, str]] = [
    (r"accessor|standard kit|tool ?kit|随机|附件", "012"),                                   # 随机附件 Standard Accessories
    (r"ticket|job ?sheet|service ?report|work ?sheet", "118"),                             # Service Ticket
    (r"receipt|delivery note|签收", "014"),                                                 # Confirmation of Receipt
]


def file_type(caption: str, photo: bool = True, kind: str = "so") -> str:
    c = (caption or "").lower()
    for pattern, code in (CO_FILE_TYPES if kind == "co" else []) + FILE_TYPES:
        if re.search(pattern, c):
            return code
    return FILE_TYPE_OTHER_PHOTO if photo else FILE_TYPE_OTHER_FILE


# ---------- 配件 ----------
# 借料单状态（mcs_repairmaterialorder.mcs_orderstatus / mcs_shipmentstatus）→ 给工程师看的英文
BORROW_STATUS = {10: "parts request being prepared", 20: "parts request waiting for approval", 30: "parts request approved",
                 40: "parts request rejected, please contact the office", 50: "parts request confirmed", 60: "parts request cancelled"}


def parts_note_text(order_no: str, parts: list[dict], borrows: dict[str, dict]) -> str:
    """D365 配件 / 借料进度 → WorkPal 备注内容。没有配件返回空。"""
    lines = []
    for p in sorted(parts, key=lambda x: (x.get("part_no") or "", x.get("name") or "")):
        qty = format(float(p.get("quantity") or 0), "g")
        b = borrows.get(p.get("material_id") or "")
        if not b:
            status = "logged, waiting for parts request"
        else:
            status = BORROW_STATUS.get(b.get("status_code"), str(b.get("status") or ""))
            if b.get("status_code") in (30, 50):
                shipped = p.get("shipped_qty")
                if shipped:
                    status = f"shipped {format(float(shipped), 'g')}, please enter the quantity used under Parts"
                elif b.get("sap_number"):
                    status = "approved, sent to warehouse"
            ref = f"request {b['code']}" if b.get("code") else ""
            if b.get("sap_number"):
                ref += f", ERP {b['sap_number']}"
            status += f" ({ref})" if ref else ""
        lines.append(f"- {p.get('part_no') or ''} {p.get('name') or ''} x{qty}: {status}".replace("  ", " "))
    if not lines:
        return ""
    return f"Parts update from D365 order {order_no}:\n" + "\n".join(lines)


# 加分类之前的老日志按内容猜分类（中英文都认）
_KIND_GUESS = [
    ("system", r"登录|同步出错|操作记录失败|log ?in|sign|sync error"),
    ("van", r"还车|领车|服务车|车辆|里程|van|vehicle|mileage"),
    ("parts", r"配件|借料|消耗|part"),
    ("note", r"备注|note"),
    ("photo", r"照片|附件|photo|file"),
    ("order", r"建单|指派|改派|客户|取消|job|assign|client|cancel"),
]


def name_key(name: str) -> str:
    """人名比较用：不分大小写、词的先后（D365 人员名是「姓 名」）。"""
    return " ".join(sorted(norm_name(name).split()))


def engineer_names(text: str) -> list[tuple[str, str]]:
    """试点工程师设置 → [(D365 名字, WorkPal 名字)]。两边名字不一样时写「D365 名字=WorkPal 名字」，如 Charles Winzar=Charlie Winzar。"""
    out = []
    for item in re.split(r"[,，;；\n]", text or ""):
        d, _, w = item.partition("=")
        d, w = d.strip(), w.strip()
        if d:
            out.append((d, w or d))
    return out


def guess_kind(msg: str) -> str:
    return next((k for k, rx in _KIND_GUESS if re.search(rx, msg or "", re.I)), "status")


def part_label(name: str, qty: float) -> str:
    """WorkPal 配件行的名称：D365 名称 + 配的数量（「… · Qty 2」）。"""
    return f"{' '.join((name or '').split())} · Qty {format(float(qty), 'g')}"


def safe_name(name: str) -> str:
    return re.sub(r"[\\/:*?\"<>|\s]+", "_", name).strip("_")[:120]


def coord(v) -> float | None:
    """WorkPal 操作记录的经纬度是文字（'51.346720'），D365 的经纬度字段是 Decimal，要传数字。"""
    try:
        return round(float(v), 6) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


class WpSync:
    def __init__(self, db: DB, d365, wp: WorkPal):
        self.db, self.d365, self.wp = db, d365, wp
        self.ops = F.FieldOps(d365)         # 服务订单
        self.co_ops = InspectionOps(d365)   # 检验单（PDI、交机等）
        with db.lock:
            db.conn.executescript(SCHEMA)
            if "kind" not in {r[1] for r in db.conn.execute("PRAGMA table_info(wp_log)")}:
                db.conn.execute("ALTER TABLE wp_log ADD COLUMN kind TEXT DEFAULT ''")
            cols = {r[1] for r in db.conn.execute("PRAGMA table_info(wp_links)")}
            if "kind" not in cols:
                db.conn.execute("ALTER TABLE wp_links ADD COLUMN kind TEXT NOT NULL DEFAULT 'so'")
            if "form_hours" not in cols:
                db.conn.execute("ALTER TABLE wp_links ADD COLUMN form_hours REAL")
            if "status_done_to" not in cols:
                db.conn.execute("ALTER TABLE wp_links ADD COLUMN status_done_to INTEGER NOT NULL DEFAULT 0")
            vcols = {r[1] for r in db.conn.execute("PRAGMA table_info(wp_vehicle)")}
            for c in ("form_before", "form_after"):
                if c not in vcols:
                    db.conn.execute(f"ALTER TABLE wp_vehicle ADD COLUMN {c} REAL")
            db.conn.commit()
        self.lock = threading.Lock()
        self.state = {"running": False, "last_run": "", "ok": None, "message": "", "need_login": ""}
        self._cache: dict = {}
        self._pilots: list[dict] = []
        self._warned: set = set()
        self._note_pending: dict = {}  # 配件进度备注：{d365_id: (内容, 第一次看到的时间)}，稳定了才写
        self.echo = None  # 服务器上的同步服务把日志也打到标准输出（systemd 日志）
        threading.Thread(target=self._loop, name="wp-sync", daemon=True).start()

    # ---------- 日志 ----------
    def log(self, level: str, order_no: str, msg: str, kind: str = ""):
        """kind：日志分类，工作台按它分组筛选——order 工单 / status 状态 / note 备注 / photo 照片 / parts 配件 / van 用车 / system 系统。"""
        if self.echo:
            self.echo(f"[{level}] {order_no + ' ' if order_no else ''}{msg}")
        self.db.x("INSERT INTO wp_log(level, order_no, msg, kind) VALUES(?,?,?,?)", (level, order_no or "", msg, kind))
        if level in ("warn", "error"):
            self.db.x(f"DELETE FROM wp_log WHERE id <= (SELECT MAX(id) FROM wp_log) - {LOG_KEEP}")

    def logs(self, limit: int = 300) -> list[dict]:
        rows = self.db.q("SELECT * FROM wp_log ORDER BY id DESC LIMIT ?", (int(limit),))
        for r in rows:
            r["kind"] = r.get("kind") or guess_kind(r["msg"])
        return rows

    def _ops(self, link_or_order: dict):
        """这单用哪套写法：检验单 / 服务订单。"""
        kind = link_or_order.get("kind") or link_or_order.get("_kind")
        return self.co_ops if kind == "co" else self.ops

    def links(self) -> list[dict]:
        return self.db.q("SELECT * FROM wp_links ORDER BY created_at DESC LIMIT 300")

    def _set_link(self, d365_id: str, **kw):
        kw["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cols = ", ".join(f"{k}=?" for k in kw)
        self.db.x(f"UPDATE wp_links SET {cols} WHERE d365_id=?", (*kw.values(), d365_id))

    # ---------- 定时 ----------
    def _loop(self):
        while True:
            time.sleep(10)
            s = self.db.settings()
            if not s.get("wp_enabled") or s.get("wp_server") or self.state["running"]:  # 同步在服务器上跑时本机不跑
                continue
            last = self.state["last_run"]
            gap = max(30, int(s.get("wp_interval_sec") or 60))
            if self.state["need_login"]:
                gap = max(gap, 600)  # 没登录时少试几次，等人来登录
            if not last or time.time() - self.state.get("_t", 0) >= gap:
                self.start()

    def start(self) -> bool:
        if not self.lock.acquire(blocking=False):
            return False
        self.state.update(running=True, message=tr('同步中…'))
        threading.Thread(target=self._run_locked, name="wp-sync-run", daemon=True).start()
        return True

    def _run_locked(self):
        try:
            msg = self.run_once()
            self.state.update(ok=True, need_login="", message=msg)
        except NeedLogin as e:
            system = "WorkPal" if "WorkPal" in str(e) else "D365"
            if self.state["need_login"] != system:
                self.log("error", "", tr('{{e}}，请在「WorkPal 同步」页登录 {{system}}', e=e, system=system), kind="system")
            self.state.update(ok=False, need_login=system, message=str(e))
        except Exception as e:  # noqa: BLE001 - 显示给用户
            self.log("error", "", tr('同步出错：{{e}}', e=e), kind="system")
            self.state.update(ok=False, message=tr('同步出错：{{e}}', e=e))
        finally:
            self.state.update(running=False, last_run=datetime.now().strftime("%Y-%m-%d %H:%M:%S"), _t=time.time())
            self.lock.release()

    def _cached(self, key: str, fn):
        hit = self._cache.get(key)
        if hit and time.time() - hit[0] < CACHE_SECONDS:
            return hit[1]
        val = fn()
        self._cache[key] = (time.time(), val)
        return val

    # ---------- 主流程 ----------
    def run_once(self) -> str:
        s = self.db.settings()
        pairs = engineer_names(s.get("wp_engineers") or "")
        if not pairs:
            return tr('还没选试点工程师')
        pilots, missing = self._load_pilots(s, pairs)
        created = 0
        ids = [p["id"] for p in pilots]
        since = min((p["since"] for p in pilots), default=datetime.now(timezone.utc))
        for o in [*self.ops.orders_for(ids, since), *self.co_ops.orders_for(ids, since)]:
            try:
                created += self._push(o, pilots)
            except NeedLogin:
                raise
            except Exception as e:  # noqa: BLE001 - 一单出错不影响别的单
                self.log("error", o.get("mcs_ordernumber"), tr('在 WorkPal 建单 / 指派失败：{{e}}', e=e), kind="order")
        steps = 0
        for link in self.db.q("SELECT * FROM wp_links WHERE state='open'"):
            try:
                steps += self._pull(link)
            except NeedLogin:
                raise
            except Exception as e:  # noqa: BLE001
                self.log("error", link["order_no"], tr('同步 WorkPal 操作记录失败：{{e}}', e=e), kind="system")
        self._cancelled_later()
        for link in self.db.q("SELECT l.* FROM wp_links l JOIN wp_vehicle v ON v.d365_id = l.d365_id WHERE l.state='done' "
                              "AND v.apply_id != '' AND v.returned_at = '' AND v.tries < ?", (MAX_RETRIES,)):
            try:
                steps += self._vehicle(link, self._ops(link).order(link["d365_id"]))
            except NeedLogin:
                raise
            except Exception as e:  # noqa: BLE001
                self.log("error", link["order_no"], tr('自动还车失败：{{e}}', e=e), kind="van")
        n_open = self.db.one("SELECT COUNT(*) n FROM wp_links WHERE state='open'")["n"]
        msg = tr('{{time}} 同步完成：同步中 {{n}} 单，新建 {{c}} 单，写入 D365 {{s}} 步', time=datetime.now().strftime("%H:%M"),
                 n=n_open, c=created, s=steps)
        if missing:
            msg += tr('；D365 里没找到工程师：{{names}}', names=", ".join(missing))
        return msg

    def _load_pilots(self, s: dict, pairs: list[tuple[str, str]]) -> tuple[list[dict], list[str]]:
        """试点工程师：D365 人员 + 对应的 WorkPal 账号（wp_user）+ 从什么时候开始同步（since）。返回（工程师, D365 里没找到的名字）。"""
        names = [d for d, _ in pairs]
        starts = self._pilot_starts(s, pairs)
        pilots = self._cached("pilots:" + "|".join(names), lambda: self.ops.personnel(names))
        missing = {name_key(n) for n in names} - {name_key(p["name"]) for p in pilots}
        missing = sorted(n for n in names if name_key(n) in missing)
        wp_name = {name_key(d): w for d, w in pairs}
        wp_users = self._cached("wp_users", self.wp.users)
        by_name = {norm_name(u["name"]): u for u in wp_users}
        for p in pilots:
            p["since"] = starts.get(name_key(p["name"])) or datetime.now(timezone.utc)
            want = wp_name.get(name_key(p["name"])) or p["name"]  # WorkPal 里名字不一样的（D365 Charles Winzar = WorkPal Charlie Winzar）
            p["wp_user"] = by_name.get(norm_name(want)) or by_name.get(norm_name(" ".join(reversed(want.split()))))
        self._pilots = pilots
        return pilots, missing

    def _pilot_starts(self, s: dict, pairs: list[tuple[str, str]]) -> dict[str, datetime]:
        """每位试点工程师从什么时候开始同步：加进名单时记下当时（只同步以后新派的单，之前派的他自己在 App 做完）。
        第一次用这个功能时，名单上已有的人按启用同步的时间（wp_since）。从名单删掉的人不再记，再加回来重新算。"""
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        old = s.get("wp_pilot_since") or {}
        first = s.get("wp_since") or now
        known = {name_key(d): old.get(name_key(d)) or (now if old else first) for d, _ in pairs}
        if known != old:
            self.db.set_raw_setting("wp_pilot_since", known)
        g = parse_iso(s.get("wp_since"))
        return {k: max(x for x in (parse_iso(v), g) if x) for k, v in known.items() if parse_iso(v) or g}

    # ---------- D365 → WorkPal ----------
    def _push(self, o: dict, pilots: list[dict]) -> int:
        rid, no = o["mcs_serviceorderid"], o.get("mcs_ordernumber") or ""
        status = int(o.get("mcs_orderstatus") or 0)
        ops = self._ops(o)
        eng = next((p for p in pilots if p["id"] == o.get("_mcs_engineer_value")), None)
        if self.db.one("SELECT 1 FROM wp_links WHERE d365_id=?", (rid,)):
            return 0
        if status == ops.CANCELLED or status >= ops.ONSITE_DONE or not eng:
            return 0
        dispatched = parse_iso(o.get("mcs_dispatchdate"))
        if eng.get("since") and dispatched and dispatched < eng["since"]:
            return 0  # 他加进试点之前派的单，不同步
        if not eng.get("wp_user"):
            if eng["id"] not in self._warned:
                self._warned.add(eng["id"])
                self.log("warn", no, tr('{{name}} 在 WorkPal 里没有账号，没建单', name=eng["name"]), kind="order")
            return 0
        job = self._create_job(o, eng)
        ref = job.get("job_reference") or ""
        if not ref:
            try:
                ref = ((self.wp.job(job["object_id"]) or {}).get("job") or {}).get("job_reference") or ""
            except Exception:  # noqa: BLE001 - 只是显示用
                pass
        self.db.x("INSERT INTO wp_links(d365_id, order_no, customer, engineer, personnel_id, user_id, wp_job_id, wp_job_ref,"
                  " wp_user_id, d365_status, d365_status_name, kind) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                  (rid, no, str(o.get("_mcs_customer_value" + FV) or ""), eng["name"], eng["id"], eng["user_id"],
                   job["object_id"], ref, eng["wp_user"]["id"], status, ops.status_name(o), ops.KIND))
        self.log("ok", no, tr('已在 WorkPal 建单 {{ref}} 并指派给 {{name}}', ref=ref or job["object_id"], name=eng["name"]), kind="order")
        return 1

    def _cancelled_later(self):
        """完工以后（或出错暂停时）才在 D365 取消的单：这些单平时不再逐单检查，每轮一次查出来，同样在 WorkPal 里撤掉。"""
        links = self.db.q("SELECT * FROM wp_links WHERE state IN ('done', 'error') AND updated_at >= datetime('now', 'localtime', '-90 days')")
        for ops, kind in ((self.ops, "so"), (self.co_ops, "co")):
            mine = {x["d365_id"]: x for x in links if (x.get("kind") or "so") == kind}
            if not mine:
                continue
            try:
                for rid in ops.cancelled_ids(list(mine)):
                    self._cancel(mine[rid], ops)
            except NeedLogin:
                raise
            except Exception as e:  # noqa: BLE001 - 下一轮再查
                self.log("error", "", tr('检查已完工的单有没有在 D365 取消失败：{{e}}', e=e), kind="system")

    def _cancel(self, link: dict, ops, name: str = "已取消"):
        """D365 取消了这单：WorkPal 里没干过活的工单直接删掉；干过活的（有工时、照片、表单）只取消指派，留给办公室处理。"""
        rid, no, ref = link["d365_id"], link["order_no"], link["wp_job_ref"]
        log = self.wp.action_log(link["wp_job_id"])
        if has_work(log, link["wp_user_id"]):
            self._unassign(link)
            self.log("warn", no, tr('D365 已取消这单。{{ref}} 上已经有工程师的工作记录，没有删，只在 WorkPal 取消了指派；不要了请在 WorkPal 里删除', ref=ref), kind="order")
        else:
            try:
                if not log:  # 正常的工单至少有建单记录；没读到就不知道有没有干过活，不能删
                    raise RuntimeError(tr('没读到工单的操作记录'))
                self.wp.delete_job(link["wp_job_id"])
                self.log("ok", no, tr('D365 已取消这单，WorkPal 工单 {{ref}} 已删除', ref=ref), kind="order")
            except NeedLogin:
                raise
            except Exception as e:  # noqa: BLE001 - 删不掉就退回到取消指派
                self._unassign(link)
                self.log("warn", no, tr('D365 已取消这单，WorkPal 工单 {{ref}} 没删成（{{e}}），已改成取消指派，请在 WorkPal 里删除', ref=ref, e=e), kind="order")
        self._set_link(rid, state="cancelled", d365_status=ops.CANCELLED, d365_status_name=name)

    def _unassign(self, link: dict):
        try:
            self.wp.unassign(link["wp_job_id"], link["wp_user_id"])
        except Exception as e:  # noqa: BLE001
            self.log("warn", link["order_no"], tr('WorkPal 取消指派失败：{{e}}', e=e), kind="order")

    def _client(self, o: dict) -> tuple[str, str]:
        """这单客户在 WorkPal 里的 (组, 客户)：先看记住的；再按 SAP 编号（WorkPal 客户的 client_id）、客户名对；都没有就新建。"""
        aid = o.get("_mcs_customer_value") or ""
        known = self.db.one("SELECT * FROM wp_clients WHERE account_id=?", (aid,)) if aid else None
        if known:
            return known["wp_group_id"], known["wp_client_id"]
        try:
            acc = self.ops.account(aid) if aid else {}
        except RuntimeError as e:
            # 登录账号读不到别的业务部门的客户（如「重机英国子公司」的 C&O 客户，D365 返回 403）：用订单上带的客户名和设备位置建
            if "403" not in str(e):
                raise
            acc = {}
            self.log("warn", o.get("mcs_ordernumber"), tr('D365 登录账号没有权限读客户「{{name}}」的详情，按订单上的客户名和设备位置在 WorkPal 找 / 建客户（没有 SAP 编号）',
                                                          name=str(o.get("_mcs_customer_value" + FV) or aid)), kind="order")
        name = acc.get("name") or str(o.get("_mcs_customer_value" + FV) or "") or tr('未知客户')
        sap = (acc.get("mcs_sapnumber") or "").lstrip("0")
        clients = self._cached("wp_clients", self.wp.all_clients)
        hit = next((c for c in clients if sap and (c.get("client_id") or "").strip().lstrip("0") == sap), None)
        if not hit:
            same = [c for c in clients if norm_name(c.get("client_name")) == norm_name(name)]
            hit = same[0] if len(same) == 1 else None
        if hit:
            gid, cid = hit["group_id"], hit["object_id"]
        else:
            groups = self.wp.contract_groups()
            want = (self.db.settings().get("wp_new_client_group") or "Direct Customer").lower()
            g = next((x for x in groups if (x.get("contract_group_name") or "").lower() == want), groups[0] if groups else None)
            if not g:
                raise RuntimeError(tr('WorkPal 里没有客户分组'))
            address = acc.get("address1_composite") or o.get("mcs_equipmentlocation") or name
            gid, cid = g["object_id"], self.wp.create_client(g["object_id"], name, address, sap)
            if not cid:
                raise RuntimeError(tr('WorkPal 新建客户没有返回客户号'))
            self._cache.pop("wp_clients", None)
            self.log("warn", o.get("mcs_ordernumber"), tr('WorkPal 里没找到客户「{{name}}」，已新建（SAP {{sap}}），如果其实是已有客户请在 WorkPal 里合并',
                                                          name=name, sap=sap or "-"), kind="order")
        self.db.x("INSERT OR REPLACE INTO wp_clients(account_id, wp_client_id, wp_group_id, name) VALUES(?,?,?,?)",
                  (aid, cid, gid, name))
        return gid, cid

    def _site(self, gid: str, cid: str, o: dict) -> str:
        address = (o.get("mcs_equipmentlocation") or "").strip()
        sites = self.wp.sites(gid, cid)
        pc = postcode(address)
        for s in sites:
            sa = s.get("site_address") or ""
            if address and (norm_name(sa) == norm_name(address) or (pc and postcode(sa) == pc)):
                return s["object_id"]
        if not address:
            # D365 单上没地址：客户只有一个现场就用它；有几个现场不乱挑（如 Sany UK 有 Ramsbottom、Coatbridge 两个场地），
            # 用 / 建一个以客户名为地址的现场，并提醒办公室
            if len(sites) == 1:
                return sites[0]["object_id"]
            address = str(o.get("_mcs_customer_value" + FV) or "Site")
            same = next((s for s in sites if norm_name(s.get("site_address")) == norm_name(address)), None)
            self.log("warn", o.get("mcs_ordernumber"), tr('D365 单上没有设备地址，WorkPal 现场先记成「{{a}}」，请办公室在 D365 补上地址', a=address), kind="order")
            if same:
                return same["object_id"]
        return self.wp.create_site(gid, cid, address, o.get("mcs_equipmentcontact1") or "", o.get("mcs_equipmentcontacttel") or "",
                                   o.get("mcs_latitude"), o.get("mcs_longitude"))

    def _create_job(self, o: dict, eng: dict) -> dict:
        no = o.get("mcs_ordernumber") or ""
        # 防重复：WorkPal 里已经有这个订单号的单（上次建好了但没记下来），就直接用
        for j in self.wp.jobs("open"):
            if no and (j.get("client_reference") == no or no in (j.get("job_title") or "")):
                self.log("info", no, tr('WorkPal 里已有这单（{{ref}}），不重复建', ref=j.get("job_reference")), kind="order")
                self.wp.assign(j["object_id"], eng["wp_user"]["id"])
                return j
        gid, cid = self._client(o)
        sid = self._site(gid, cid, o)
        if not sid:
            raise RuntimeError(tr('WorkPal 里没能建现场地址'))
        otype = int(o.get("mcs_ordertype") or 0)
        type_id, prio_id = o.get("_job_type") or JOB_TYPE.get(otype, JOB_TYPE_DEFAULT)
        now = datetime.now(timezone.utc)
        appt = parse_iso(o.get("mcs_appointmenttime"))
        rcd = appt if appt and appt > now else now + timedelta(days=1)
        model, serial = o.get("mcs_equipmentmodel") or "", o.get("mcs_equipmentno") or ""
        desc = (o.get("mcs_orderdescription") or "").strip()
        title = " ".join(x for x in (no, model, serial, "-", desc.splitlines()[0][:60] if desc else "") if x).rstrip(" -")
        type_en = o.get("_type_en") or ORDER_TYPE_EN.get(otype) or o.get("mcs_ordertype" + FV) or ""
        lines = [f"D365 {no} · {type_en}",
                 f"Customer: {o.get('_mcs_customer_value' + FV) or ''}",
                 f"Machine: {model} {serial}".strip(),
                 f"Contact: {o.get('mcs_equipmentcontact1') or ''} {o.get('mcs_equipmentcontacttel') or ''}".strip(),
                 f"Address: {o.get('mcs_equipmentlocation') or ''}",
                 f"Appointment: {uk_local(appt):%d-%m-%Y %H:%M}" if appt else "",
                 "", desc]
        job = self.wp.create_job(group_id=gid, client_id=cid, site_id=sid, title=title,
                                 description="\n".join(x for x in lines if x is not None).strip(), reference=no,
                                 rcd=uk_local(rcd), start=uk_local(now), end=uk_local(now + timedelta(hours=2)),
                                 job_type_id=type_id, priority_id=prio_id)
        self.wp.assign(job["object_id"], eng["wp_user"]["id"])
        return job

    # ---------- WorkPal → D365 ----------
    def _pull(self, link: dict) -> int:
        rid, no = link["d365_id"], link["order_no"]
        ops = self._ops(link)
        o = ops.order(rid)
        cur = int(o.get("mcs_orderstatus") or 0)
        if cur == ops.CANCELLED:
            self._cancel(link, ops, ops.status_name(o))
            return 0
        if o.get("_mcs_engineer_value") and o["_mcs_engineer_value"] != link["personnel_id"]:
            self._unassign(link)
            eng = next((p for p in self._pilots if p["id"] == o["_mcs_engineer_value"]), None)
            if not (eng and eng.get("wp_user")):
                self._set_link(rid, state="handed_off")
                self.log("warn", no, tr('D365 改派给了不在试点里的工程师，已在 WorkPal 取消指派，这单不再同步'), kind="order")
                return 0
            self.wp.assign(link["wp_job_id"], eng["wp_user"]["id"])
            self._set_link(rid, engineer=eng["name"], personnel_id=eng["id"], user_id=eng["user_id"], wp_user_id=eng["wp_user"]["id"])
            link.update(engineer=eng["name"], personnel_id=eng["id"], user_id=eng["user_id"], wp_user_id=eng["wp_user"]["id"])
            self.log("ok", no, tr('D365 改派给 {{name}}，WorkPal 已跟着改派', name=eng["name"]), kind="order")
        steps = 0
        # 派单后自动接单：D365 写「接收」，时间 = 派工时间，操作人 = 工程师（WorkPal 里工程师之后再点 Received 就跳过）
        if cur < ops.ACCEPTED and self.db.settings().get("wp_auto_accept", True):
            when = parse_iso(o.get("mcs_dispatchdate")) or parse_iso(o.get("createdon")) or datetime.now(timezone.utc)
            try:
                self._step(link, ops.ACCEPTED, when, ops.accept)
            except NeedLogin:
                raise
            except Exception as e:  # noqa: BLE001 - 下次再试
                return self._fail(link, tr('自动接单写入 D365 失败：{{e}}', e=e))
            cur, steps = ops.ACCEPTED, 1
            self._set_link(rid, d365_status=cur, retries=0, error="")
        log = self.wp.action_log(link["wp_job_id"])
        actions = [a for a in log if int(a.get("id") or 0) > link["last_action_id"]]
        now = datetime.now(timezone.utc)
        for i, a in enumerate(actions):
            aid = int(a["id"])
            if a.get("meta_user") != link["wp_user_id"] and int(a.get("action_id") or 0) != A_FILE:
                # 办公室的人在 WorkPal 里的操作（建单、指派等）不用写 D365；照片 / 文件谁传的都同步
                self._set_link(rid, last_action_id=aid)
                continue
            if aid <= (link.get("status_done_to") or 0) and int(a.get("action_id") or 0) in STATUS_ACTIONS:
                # 手动关联前 D365 已经到了这个状态：不重写（不改 D365 已有的状态和时间）
                self._set_link(rid, last_action_id=aid)
                continue
            if int(a.get("action_id") or 0) == A_PAUSED:
                stop = timer_stop_pause(a, actions[i + 1:], now)
                if stop == "wait":
                    break  # 刚暂停：等一会儿看是不是紧接着点了完成，下一轮再处理
                if stop == "skip":
                    self._set_link(rid, last_action_id=aid)
                    link["last_action_id"] = aid
                    continue
            when = utc(a.get("timestamp")) or datetime.now(timezone.utc)
            try:
                done, cur = self._apply(link, o, cur, int(a.get("action_id") or 0), a, when)
            except NeedLogin:
                raise
            except Exception as e:  # noqa: BLE001 - 停在这一条，下次再试
                return steps + self._fail(link, tr('「{{what}}」写入 D365 失败：{{e}}', what=a.get("action") or "", e=e))
            steps += done
            self._set_link(rid, last_action_id=aid, retries=0, error="", state="open", d365_status=cur)
            link["last_action_id"] = aid
        detail = self.wp.job(link["wp_job_id"]) or {}
        try:
            steps += self._sync_tasks(link, detail, log)
        except NeedLogin:
            raise
        except Exception as e:  # noqa: BLE001 - 下次再试
            return steps + self._fail(link, tr('WorkPal Task 写入 D365 失败：{{e}}', e=e))
        # 配件：D365 的配件列到 WorkPal 工单 Parts，工程师填实际用量（Quantity）。检验单没有配件
        d_parts, borrows = self._sync_parts(link, detail) if ops.HAS_PARTS else (None, None)
        # WorkPal 里工程师点了完成 → D365 现场完工
        if cur < ops.ONSITE_DONE:
            job = detail.get("job") or {}
            done_at = utc(job.get("completion_timestamp"))
            if done_at:
                try:
                    steps += self._complete(link, cur, done_at)
                    cur = ops.ONSITE_DONE
                except NeedLogin:
                    raise
                except Exception as e:  # noqa: BLE001
                    return steps + self._fail(link, tr('现场完工写入 D365 失败：{{e}}', e=e))
                # 完工了：工程师在 WorkPal 填的实际用量 → D365 消耗数量
                if ops.HAS_PARTS:
                    self._write_consumption(link, detail, d_parts)
        if d_parts is not None:
            self._parts_note(link, d_parts, borrows)
        o2 = ops.order(rid) if steps else o
        cur = int(o2.get("mcs_orderstatus") or cur)
        steps += self._vehicle(link, o2)
        self._set_link(rid, d365_status=cur, d365_status_name=ops.status_name(o2),
                       state="done" if cur >= ops.ONSITE_DONE else "open", retries=0, error="")
        return steps

    def _travel_mode(self, link: dict, o: dict) -> int:
        """出发时写进 D365 的出行方式：工程师在 D365 有自己负责的车（或这单已经领了车）→ 自驾；没有 → 地面交通。"""
        if o.get("_mcs_servicevehicleid_value"):
            return F.TRAVEL_SELF_DRIVE
        uid = link["user_id"]
        if self._cached("van:" + uid, lambda: self.ops.vehicle_for(uid)):
            return F.TRAVEL_SELF_DRIVE
        self.log("info", link["order_no"], tr('{{name}} 在 D365 里没有自己负责的车，出行方式写成地面交通（Ground Transportation）', name=link["engineer"]), kind="van")
        return F.TRAVEL_GROUND

    def _fail(self, link: dict, msg: str) -> int:
        n = link["retries"] + 1
        state = "error" if n >= MAX_RETRIES else "open"
        self._set_link(link["d365_id"], retries=n, error=msg, state=state)
        if n == 1 or state == "error":
            self.log("error", link["order_no"], msg + (tr('（已重试 {{n}} 次，暂停这单，请处理后点「重试」）', n=n) if state == "error" else ""), kind="status")
        return 0

    def _step(self, link: dict, status: int, when: datetime, fn, *a, resume: bool = False):
        # 代表工程师写：用办公室账号写「接收」，中间件会把工程师改成办公室的人
        ops = self._ops(link)
        with ops.as_user(link["user_id"]):
            fn(link["d365_id"], *a)
        try:
            ops.backdate(link["d365_id"], status, when, link["user_id"], set_field=not resume)
        except Exception as e:  # noqa: BLE001 - 状态已经写进去了，只是时间 / 操作人没改成
            self.log("warn", link["order_no"], tr('状态已写入，但改实际时间 / 操作人失败：{{e}}', e=e), kind="status")
        what = tr('恢复维修') if resume else tr(ops.node_name(status))
        self.log("ok", link["order_no"], tr('{{name}} {{what}}（{{time}}）已写入 D365', name=link["engineer"], what=what,
                                            time=uk_local(when).strftime("%m-%d %H:%M")), kind="status")

    def _apply(self, link: dict, o: dict, cur: int, action: int, a: dict, when: datetime) -> tuple[int, int]:
        """一条 WorkPal 操作记录 → D365。返回（写了几步, 写完后的 D365 状态）。D365 已经在这一步之后的，跳过。"""
        rid, no = link["d365_id"], link["order_no"]
        ops = self._ops(link)
        lat, lng = coord(a.get("latitude")), coord(a.get("longitude"))
        n = 0
        if action == A_RECEIVED:
            if cur < ops.ACCEPTED:
                self._step(link, ops.ACCEPTED, when, ops.accept)
                return 1, ops.ACCEPTED
        elif action == A_FILE and (a.get("related_id") or "").startswith("DOC-"):
            return self._upload(link, a["related_id"]), cur
        elif action in (A_TRAVEL_START, A_TRAVEL_RESUME, A_TRAVEL_STOP, A_STARTED) and not ops.travel_needed(o):
            # 代理商模式的检验单 D365 不用出发、到达：接收后直接现场完工
            if cur < ops.ACCEPTED:
                self._step(link, ops.ACCEPTED, when, ops.accept)
                return 1, ops.ACCEPTED
        elif action in (A_TRAVEL_START, A_TRAVEL_RESUME):
            if cur < ops.ACCEPTED:
                self._step(link, ops.ACCEPTED, when, ops.accept)
                cur, n = ops.ACCEPTED, n + 1
            if cur == ops.ACCEPTED:
                self._step(link, ops.DEPARTED, when, ops.set_off, lat, lng, self._travel_mode(link, o))
                return n + 1, ops.DEPARTED
            if ops.PAUSE and cur == ops.PAUSE:
                self.log("info", no, tr('暂停维修后再次出发，D365 保持「暂停维修」，到达后恢复'), kind="status")
        elif action in (A_TRAVEL_STOP, A_STARTED):
            if ops.PAUSE and cur == ops.PAUSE:
                self._step(link, ops.ARRIVED, when, ops.resume, when, resume=True)
                return 1, ops.ARRIVED
            if cur < ops.DEPARTED:  # 工程师没点出发直接开始作业：D365 要先出发再到达，按同一时间补上
                if action == A_STARTED:
                    self.log("warn", no, tr('工程师没点出发就开始作业，D365 按同一时间补上出发和到达'), kind="status")
                if cur < ops.ACCEPTED:
                    self._step(link, ops.ACCEPTED, when, ops.accept)
                    n += 1
                self._step(link, ops.DEPARTED, when, ops.set_off, None, None, self._travel_mode(link, o))
                cur, n = ops.DEPARTED, n + 1
            if cur == ops.DEPARTED:
                self._step(link, ops.ARRIVED, when, ops.arrive, None, lat, lng)
                return n + 1, ops.ARRIVED
        elif action == A_FORM and REPORT_FORM.search(a.get("form_title") or a.get("action") or "") \
                and (a.get("related_id") or "").startswith("CHK-"):
            self._report(link, a["related_id"], cur >= ops.ONSITE_DONE)
        elif action == A_FORM and RISK_FORM.search(a.get("action") or ""):
            # 工程师在 WorkPal 做了 Dynamic Risk Assessment → D365「评估是否通过」勾上（只在真做了的时候勾）
            if not o.get("mcs_ispassed"):
                ops.pass_risk_assessment(rid)
                o["mcs_ispassed"] = True
                self.log("ok", no, tr('{{name}} 在 WorkPal 完成了 Dynamic Risk Assessment，D365「评估是否通过」已勾上', name=link["engineer"]), kind="status")
                return 1, cur
        elif action == A_PAUSED:
            if not ops.PAUSE:
                self.log("info", no, tr('检验单在 D365 里不能暂停，WorkPal 的暂停没写 D365'), kind="status")
            elif cur in (ops.ARRIVED, 95):
                reason = int(self.db.settings().get("wp_pause_reason") or 10)
                self._step(link, ops.PAUSE, when, ops.pause, reason, when)
                return 1, ops.PAUSE
        elif action in (A_NOTE, A_NOTE_EDIT) and (a.get("related_id") or "").startswith("NOT-"):
            note = self.wp.note(a["related_id"])
            text = (note.get("note") or "").strip()
            m = NOTE_TYPE.search(a.get("action") or "")
            title = (m.group(1).strip() if m else "") + (" (edited)" if action == A_NOTE_EDIT else "")
            hours = note_hours(text)
            if hours is not None:
                self._set_link(rid, hours=hours)
            if MILEAGE_NOTE.search(title) and note_number(text) is not None:
                self._mileage(rid, a["related_id"], note_number(text))
            if text:
                ops.add_progress(rid, f"[WorkPal] {title}: {text}" if title else f"[WorkPal] {text}", when, order_no=no)
                where = tr('检验单备注') if ops.KIND == "co" else tr('处理进度')
                self.log("ok", no, tr('{{name}} 的备注「{{title}}」已写入 D365 {{where}}', name=link["engineer"], title=title or text[:20], where=where), kind="note")
                return 1, cur
        return n, cur

    def _sync_tasks(self, link: dict, detail: dict, log: list[dict]) -> int:
        """工程师写在 WorkPal 工单 Tasks 里的维修内容 → D365 处理进度。按内容比对：添加、完成各有一条操作记录，只写一次；改过再写一条。
        办公室加的 Task 等工程师点了完成才写。"""
        rid, eng, n = link["d365_id"], link["wp_user_id"], 0
        ops = self._ops(link)
        for t in detail.get("tasks") or []:
            tid, text = t.get("object_id") or "", (t.get("task_description") or "").strip()
            if not tid or not text or t.get("delete_id") or eng not in (t.get("completed_by"), t.get("meta_user")):
                continue
            old = self.db.one("SELECT text FROM wp_tasks WHERE task_id=?", (tid,))
            if old and old["text"] == text:
                continue
            times = [a.get("timestamp") for a in log if a.get("related_id") == tid and a.get("meta_user") == eng]
            when = (utc(times[-1]) if times else None) or datetime.now(timezone.utc)
            title = "Task (edited)" if old else "Task"
            ops.add_progress(rid, f"[WorkPal] {title}: {text}", when, order_no=link["order_no"])
            self.db.x("INSERT OR REPLACE INTO wp_tasks(task_id, d365_id, text) VALUES(?,?,?)", (tid, rid, text))
            self.log("ok", link["order_no"], tr('{{name}} 的 Task「{{title}}」已写入 D365 {{where}}', name=link["engineer"], title=text[:40],
                                                where=tr('检验单备注') if ops.KIND == "co" else tr('处理进度')), kind="note")
            n += 1
        return n

    def _report(self, link: dict, chk_id: str, done: bool):
        """工程师提交了 SANY Service Report：小时数、出发 / 完工里程记下来，现场完工、还车时比备注优先用。"""
        rid, no = link["d365_id"], link["order_no"]
        f = self.wp.form(chk_id)
        vals = report_values(self.wp.form_fields(f["form_id"]), f["data"])
        if "hours" in vals:
            self._set_link(rid, form_hours=vals["hours"])
        before, after = vals.get("before"), vals.get("after")
        if before is not None and after is not None:
            self._vehicle_set(rid, form_before=before, form_after=after)
        dash = "-"
        self.log("ok", no, tr('{{name}} 提交了 SANY Service Report：工作小时 {{h}}，出发 / 完工里程 {{b}} / {{a}}', name=link["engineer"],
                              h=format(vals["hours"], "g") if "hours" in vals else dash,
                              b=format(before, "g") if before is not None else dash,
                              a=format(after, "g") if after is not None else dash), kind="status")
        if done:
            self.log("warn", no, tr('SANY Service Report 是现场完工之后才提交的，D365 的工作小时和还车里程已经按备注写过，'
                                    '如果不对请办公室在 D365 里改'), kind="status")

    def _upload(self, link: dict, doc_id: str) -> int:
        """WorkPal 上传的一张照片 / 一个文件 → D365 工单附件。传过的不再传。"""
        if self.db.one("SELECT 1 FROM wp_files WHERE doc_id=?", (doc_id,)):
            return 0
        doc = self.wp.document(doc_id)
        caption = (doc.get("title") or "").strip()
        hours = note_hours(caption)  # 照片说明写「Hours 4.9」也算当前工作小时（工程师常拍表盘时顺手写上）
        if hours is not None:
            self._set_link(link["d365_id"], hours=hours)
        ext = ((doc.get("content_type") or {}).get("extension") if isinstance(doc.get("content_type"), dict) else "") \
            or Path(doc.get("file_name") or "").suffix or ".jpg"
        photo = (doc.get("classification") or "Photo").lower() == "photo"
        ftype = file_type(caption, photo, link.get("kind") or "so")
        name = safe_name(f"WorkPal_{caption or ('photo' if photo else 'file')}_{doc_id[4:12]}{ext}")
        data = self.wp.download(doc_id)
        fid = self._ops(link).upload_file(link["d365_id"], name, data, ftype)
        self.db.x("INSERT OR REPLACE INTO wp_files(doc_id, d365_id, file_id, name) VALUES(?,?,?,?)", (doc_id, link["d365_id"], fid, name))
        self.log("ok", link["order_no"], tr('照片 / 文件「{{name}}」已上传到 D365 工单附件', name=caption or name), kind="photo")
        return 1

    # ---------- 服务车：出发时领车，完工时还车 ----------
    def _vehicle_row(self, rid: str) -> dict:
        self.db.x("INSERT OR IGNORE INTO wp_vehicle(d365_id) VALUES(?)", (rid,))
        return self.db.one("SELECT * FROM wp_vehicle WHERE d365_id=?", (rid,))

    def _vehicle_set(self, rid: str, **kw):
        self._vehicle_row(rid)
        self.db.x(f"UPDATE wp_vehicle SET {', '.join(f'{k}=?' for k in kw)} WHERE d365_id=?", (*kw.values(), rid))

    def _mileage(self, rid: str, note_id: str, value: float):
        """Van Mileage 备注的里程表读数；改过的备注按新数字。"""
        miles = json.loads(self._vehicle_row(rid)["miles"] or "{}")
        miles[note_id] = value
        self._vehicle_set(rid, miles=json.dumps(miles))

    def _vehicle(self, link: dict, o: dict) -> int:
        """D365 出发了 → 领车（用车申请 + 领用记录 + 车辆使用中）；现场完工了 → 还车（还车接口 + 退还记录 + 车辆空闲）。
        工程师自己在 App / D365 领过车的单不管。写失败下一轮接着写，失败 5 次停下，提示在 D365 手动处理。"""
        if not self.db.settings().get("wp_vehicle", True) or not self._ops(link).HAS_VEHICLE:
            return 0
        rid, no = link["d365_id"], link["order_no"]
        cur = int(o.get("mcs_orderstatus") or 0)
        if cur < F.DEPARTED or cur == F.CANCELLED:
            return 0
        v = self._vehicle_row(rid)
        if v["skip"] or v["returned_at"] or v["tries"] >= MAX_RETRIES:
            return 0
        n = 0
        try:
            if not v["apply_id"]:
                if o.get("_mcs_servicevehicleid_value") or self.ops.vehicle_applies(rid):
                    self._vehicle_set(rid, skip="app")
                    self.log("info", no, tr('这单已经在 App / D365 里领过车，不再自动领车、还车'), kind="van")
                    return 0
                if cur >= F.ONSITE_DONE and not o.get("mcs_setofftime"):
                    # 没出发就直接完工（如办公室异常完工）：没用过车，不补领车、还车
                    self._vehicle_set(rid, skip="no-departure")
                    self.log("info", no, tr('这单没有出发记录就完工了，不领车'), kind="van")
                    return 0
                if int(o.get("mcs_travelmode") or F.TRAVEL_SELF_DRIVE) != F.TRAVEL_SELF_DRIVE:
                    self._vehicle_set(rid, skip="not-driving")
                    self.log("info", no, tr('这单出行方式是{{mode}}，不领车', mode=o.get("mcs_travelmode" + FV) or tr('地面交通')), kind="van")
                    return 0
                veh = self.ops.vehicle_for(link["user_id"])
                if not veh:
                    self._vehicle_set(rid, skip="no-vehicle")
                    self.log("warn", no, tr('D365 里没有车辆负责人是 {{name}} 的服务车，没有自动领车。请办公室在 D365 给这单建用车申请，或把他设成他那台车的车辆负责人', name=link["engineer"]), kind="van")
                    return 0
                when = parse_iso(o.get("mcs_setofftime")) or datetime.now(timezone.utc)
                aid, aname = self.ops.create_vehicle_apply(rid, o, veh, link["user_id"], when)
                self._vehicle_set(rid, apply_id=aid, apply_name=aname, vehicle_id=veh["mcs_servicevehicleid"], vehicle_name=veh.get("mcs_name") or "")
                if veh.get("mcs_status") == F.VEHICLE_IN_USE:
                    self.log("warn", no, tr('车辆 {{car}} 在 D365 里还是「使用中」（上一单可能没还车），这单照样领车', car=veh.get("mcs_name") or ""), kind="van")
                v = self._vehicle_row(rid)
            if not v["picked"]:
                when = parse_iso(o.get("mcs_setofftime")) or datetime.now(timezone.utc)
                self.ops.pick_vehicle(rid, v["apply_id"], v["vehicle_id"], v["vehicle_name"], link["personnel_id"], when)
                self._vehicle_set(rid, picked=1, tries=0, error="")
                self.log("ok", no, tr('{{name}} 出发，已在 D365 领车 {{car}}（用车申请 {{apply}}）', name=link["engineer"],
                                      car=v["vehicle_name"], apply=v["apply_name"] or v["apply_id"][:8]), kind="van")
                n += 1
            if cur >= F.ONSITE_DONE:
                readings = list(json.loads(v["miles"] or "{}").values())
                form = v["form_before"] is not None and v["form_after"] is not None
                if form and v["form_after"] < v["form_before"]:
                    form = False
                    self._warn_once("warn", link, f"form-miles:{rid}", tr('SANY Service Report 里完工里程 {{a}} 比出发里程 {{b}} 还小，没用表单的里程，改按 Van Mileage 备注',
                                                                           a=format(v["form_after"], "g"), b=format(v["form_before"], "g")), kind="van")
                before, after = (v["form_before"], v["form_after"]) if form else trip_miles(readings)
                if not v["returned_api"]:
                    self.ops.return_vehicle_api(rid, before, after)
                    self._vehicle_set(rid, returned_api=1)
                when = parse_iso(o.get("mcs_onsitecompletiondate")) or datetime.now(timezone.utc)
                self.ops.finish_return(rid, v["apply_id"], v["vehicle_id"], v["vehicle_name"], link["personnel_id"], before, after, when)
                self._vehicle_set(rid, returned_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"), tries=0, error="")
                self.log("ok", no, tr('现场完工，已在 D365 还车 {{car}}（用车前 / 后里程 {{b}} / {{a}}）', car=v["vehicle_name"],
                                      b=format(before, "g"), a=format(after, "g")), kind="van")
                if form:
                    self.log("info", no, tr('还车里程用的是 SANY Service Report 里填的'), kind="van")
                elif not readings:
                    self.log("warn", no, tr('工程师没填 SANY Service Report，也没在 WorkPal 写 Van Mileage 备注，还车里程记 0，请办公室在 D365 用车申请 {{apply}} 里补',
                                            apply=v["apply_name"] or v["apply_id"][:8]), kind="van")
                elif len(readings) == 1:
                    self.log("warn", no, tr('工程师只写了一条 Van Mileage 备注（{{miles}}），分不清是出发还是完工的里程，还车里程记 0，'
                                            '请办公室在 D365 用车申请 {{apply}} 里补用车前 / 后里程', miles=format(readings[0], "g"),
                                            apply=v["apply_name"] or v["apply_id"][:8]), kind="van")
                n += 1
            return n
        except NeedLogin:
            raise
        except Exception as e:  # noqa: BLE001 - 下一轮接着写
            tries = v["tries"] + 1
            self._vehicle_set(rid, tries=tries, error=str(e)[:500])
            what = tr('还车') if v["picked"] and cur >= F.ONSITE_DONE else tr('领车')
            if tries == 1 or tries >= MAX_RETRIES:
                self.log("error", no, tr('自动{{what}}写入 D365 失败：{{e}}', what=what, e=e)
                         + (tr('（已试 {{n}} 次，不再自动处理，请在 D365 手动{{what}}）', n=tries, what=what) if tries >= MAX_RETRIES else ""), kind="van")
            return n

    # ---------- 配件 ----------
    def _warn_once(self, level: str, link: dict, key: str, msg: str, kind: str = ""):
        if key not in self._warned:
            self._warned.add(key)
            self.log(level, link["order_no"], msg, kind=kind)

    def _sync_parts(self, link: dict, detail: dict):
        """D365 这单的服务配件（办公室一加就列，不等发货）→ WorkPal 工单 Parts（Part Code、名称，Required = 确认数量 / 数量，
        Quantity = 0 等工程师填）。每个只列一次。WorkPal 上不是从 D365 列过去的配件行（工程师或办公室自己加的）不写 D365，提醒办公室处理。
        返回 D365 的（配件, 借料单），给进度备注用；查不到时返回 (None, None)。"""
        rid, job_id = link["d365_id"], link["wp_job_id"]
        try:
            d_parts, borrows = self.ops.parts_and_borrows(rid)
        except NeedLogin:
            raise
        except Exception as e:  # noqa: BLE001 - 下一轮再试
            self._warn_once("warn", link, f"parts:{rid}:{e}", tr('查 D365 配件失败：{{e}}', e=e), kind="parts")
            return None, None
        lines = {r["sp_id"]: r for r in self.db.q("SELECT * FROM wp_part_lines WHERE d365_id=?", (rid,))}
        wp_rows = self.wp.parts(job_id, detail)
        listed: list[str] = []
        for p in d_parts:
            if p["id"] in lines or p.get("writeoff_doc") or p.get("return_order"):
                continue
            qty = float(p.get("confirm_qty") or 0) or float(p.get("quantity") or 0) or float(p.get("shipped_qty") or 0) or 1
            try:
                # 手机 App 的配件页只显示 Quantity Used，看不到 Required，所以配的数量也写进名称
                prt = self.wp.add_part(job_id, p["part_no"], part_label(p["name"], qty), qty)
                if not prt:  # 返回里没有编号：重新读一遍，按物料号找还没对应上的那一行
                    taken = {r["prt_id"] for r in lines.values()}
                    prt = next((w["object_id"] for w in reversed(self.wp.parts(job_id))
                                if (w.get("part_code") or "") == p["part_no"] and w["object_id"] not in taken), "")
            except NeedLogin:
                raise
            except Exception as e:  # noqa: BLE001
                self._warn_once("warn", link, f"part-add:{p['id']}:{e}",
                                tr('配件 {{no}} 列到 WorkPal 失败：{{e}}', no=p["part_no"], e=e), kind="parts")
                continue
            self.db.x("INSERT OR REPLACE INTO wp_part_lines(sp_id, d365_id, prt_id, code, qty) VALUES(?,?,?,?,?)",
                      (p["id"], rid, prt, p["part_no"], qty))
            lines[p["id"]] = {"sp_id": p["id"], "prt_id": prt}
            listed.append(f"{p['part_no']} {' '.join((p['name'] or '').split())} × {format(qty, 'g')}")
        if listed:  # 一轮列了几个配件只记一条
            self.log("ok", link["order_no"], tr('{{n}} 个配件已列到 WorkPal，等工程师填用量：{{items}}', n=len(listed), items="；".join(listed)),
                     kind="parts")
        ours = {r["prt_id"] for r in lines.values()}
        for w in wp_rows:
            if w["object_id"] not in ours:
                label = " ".join(x for x in ((w.get("part_code") or "").strip(), (w.get("part_description") or "").strip()) if x)
                self._warn_once("warn", link, "part-extra:" + w["object_id"],
                                tr('WorkPal 工单上有配件「{{label}}」不是 D365 里的配件，没写进 D365，请办公室处理', label=label or w["object_id"]), kind="parts")
        return d_parts, borrows

    def _write_consumption(self, link: dict, detail: dict, d_parts: list[dict] | None = None):
        """工程师在 WorkPal 配件行填的 Quantity → D365 服务配件的消耗数量（不超过发货数量）。完工时写一次。
        配件是一加就列到 WorkPal 的，完工时还没发货（或已从 D365 删掉）的不写，提醒办公室。"""
        rid = link["d365_id"]
        used_by_prt = {w["object_id"]: w for w in self.wp.parts(link["wp_job_id"], detail)}
        if d_parts is None:
            d_parts = self.ops.parts_and_borrows(rid)[0]
        by_id = {p["id"]: p for p in d_parts}
        for r in self.db.q("SELECT * FROM wp_part_lines WHERE d365_id=? AND used IS NULL", (rid,)):
            w = used_by_prt.get(r["prt_id"]) or {}
            try:
                used = float(w.get("part_quantity") or 0)
            except ValueError:
                used = 0.0
            p = by_id.get(r["sp_id"])
            shipped = float((p or {}).get("shipped_qty") or 0)
            if not p or shipped <= 0:
                why = tr('D365 里已没有这个配件') if not p else tr('还没发货')
                self.log("warn", link["order_no"], tr('配件 {{code}} {{why}}，工程师填的用量 {{used}} 没写进 D365，请办公室核对',
                                                      code=r["code"], why=why, used=format(used, "g")), kind="parts")
                continue
            if used > shipped:
                self.log("warn", link["order_no"], tr('配件 {{code}} 填的用量 {{used}} 超过发货数量 {{qty}}，按 {{qty}} 记',
                                                      code=r["code"], used=format(used, "g"), qty=format(shipped, "g")), kind="parts")
                used = shipped
            try:
                self.ops.set_consumption(r["sp_id"], used)
            except NeedLogin:
                raise
            except Exception as e:  # noqa: BLE001 - 完工后这单不再同步，请人工补
                self.log("error", link["order_no"], tr('配件 {{code}} 的消耗数量没能写进 D365：{{e}}，请在工作台手动填', code=r["code"], e=e), kind="parts")
                continue
            self.db.x("UPDATE wp_part_lines SET used=? WHERE sp_id=?", (used, r["sp_id"]))
            if used == 0:
                self.log("warn", link["order_no"], tr('工程师没填配件 {{code}} 的实际用量，D365 消耗记为 0（全部待归还），请办公室核对', code=r["code"]), kind="parts")
            else:
                self.log("ok", link["order_no"], tr('配件 {{code}} 消耗 {{used}} 已写入 D365', code=r["code"], used=format(used, "g")), kind="parts")

    def _parts_note(self, link: dict, parts: list[dict], borrows: dict):
        """D365 这单的配件和借料进度 → WorkPal 工单备注（英文，工程师在手机上看）。和上次写的一样就不再写；
        变了要等 NOTE_SETTLE 不再变才写（办公室一个个加配件时只写一条汇总）。"""
        rid = link["d365_id"]
        try:
            text = parts_note_text(link["order_no"], parts, borrows)
            last = self.db.one("SELECT text FROM wp_part_notes WHERE d365_id=?", (rid,))
            if not text or (last and last["text"] == text):
                self._note_pending.pop(rid, None)
                return
            now = time.monotonic()
            seen = self._note_pending.get(rid)
            if not seen or seen[0] != text:
                self._note_pending[rid] = (text, now)
                return
            if now - seen[1] < NOTE_SETTLE:
                return
            self.wp.add_note(link["wp_job_id"], text)
            self._note_pending.pop(rid, None)
        except NeedLogin:
            raise
        except Exception as e:  # noqa: BLE001 - 只是通知，下一轮再试
            self._warn_once("warn", link, f"part-note:{rid}:{e}", tr('配件进度写到 WorkPal 备注失败：{{e}}', e=e), kind="parts")
            return
        self.db.x("INSERT OR REPLACE INTO wp_part_notes(d365_id, text, at) VALUES(?,?,datetime('now','localtime'))", (rid, text))
        self.log("info", link["order_no"], tr('配件 / 借料进度已写到 WorkPal 备注'), kind="parts")

    def _complete(self, link: dict, cur: int, when: datetime) -> int:
        ops = self._ops(link)
        n = 0
        o = ops.order(link["d365_id"])
        if ops.PAUSE and cur == ops.PAUSE:
            self._step(link, ops.ARRIVED, when, ops.resume, when, resume=True)
            cur, n = ops.ARRIVED, 1
        need = ops.ARRIVED if ops.travel_needed(o) else ops.ACCEPTED
        if cur < need:
            raise RuntimeError(tr('D365 还没到「{{need}}」（现在是 {{s}}），先要有出发和到达', need=tr(ops.node_name(need)), s=tr(ops.node_name(cur))))
        if ops.risk_required(o):
            raise RuntimeError(tr('工程师还没在 WorkPal 提交 Dynamic Risk Assessment，D365「评估是否通过」没勾，不能现场完工；请工程师补做后点「重试」'))
        row = self.db.one("SELECT hours, form_hours FROM wp_links WHERE d365_id=?", (link["d365_id"],))
        hours = row["form_hours"] if row["form_hours"] is not None else row["hours"]  # 表单填的优先，没有再用备注 / 照片说明
        with ops.as_user(link["user_id"]):
            note = ops.prepare_complete(link["d365_id"], hours)  # 检验单：没填的检查项写 PASSED
        if note:
            self.log("ok", link["order_no"], note, kind="status")
        self._step(link, ops.ONSITE_DONE, when, ops.complete, hours)
        try:
            miss = ops.missing_mileage(link["d365_id"], o)
        except Exception as e:  # 只是提醒，查不到不影响完工
            miss = []
            self.log("info", link["order_no"], tr('没查到 D365 附件：{{e}}', e=e), kind="photo")
        if miss:
            self.log("warn", link["order_no"], tr('D365 提交审批还要「{{names}}」照片，WorkPal 里没找到对应说明的照片；'
                                                  '请工程师补传（照片说明写 Mileage before departure / Mileage upon arrival），'
                                                  '或办公室在 D365 附件里把对应照片改成这一类', names=" / ".join(miss)), kind="photo")
        return n + 1

    # ---------- 界面操作 ----------
    def retry(self, d365_id: str):
        self._set_link(d365_id, state="open", retries=0, error="")
        self.db.x("UPDATE wp_vehicle SET tries=0 WHERE d365_id=?", (d365_id,))
        self.start()

    def stop_link(self, d365_id: str):
        self._set_link(d365_id, state="handed_off")

    def link_manual(self, order_no: str, job_ref: str = "", engineer: str = "") -> dict:
        """人工把 D365 的一张订单（试点之前派的、派给非试点工程师的都行）接进同步。
        - WorkPal 工单号不填：按 D365 订单在 WorkPal 新建一张，指派给 WorkPal 工程师；填了就关联那张（工程师自己开的单）。
        - D365 保持原单工程师：状态代表他写，不改派。
        - D365 已有的状态不改：WorkPal 里到 D365 当前状态为止的状态操作跳过，只写之后的新状态；备注、照片、表单照常补写。
        - 已停止同步的单（D365 改派给非试点工程师、或办公室点了停止）可以重新关联：比如 D365 转派给没有 WorkPal 账号的人，
          WorkPal 里还是原来的工程师做。关联回同一张 WorkPal 工单时接着上次同步到的操作往下写，不重复写备注。"""
        no = (order_no or "").strip()
        ref = (job_ref or "").strip().upper()
        if ref and not ref.startswith("J-"):
            ref = "J-" + ref.lstrip("J").lstrip("-")
        if not no:
            raise ValueError(tr('请填 D365 订单号'))
        o = self.ops.find(no) or self.co_ops.find(no)
        if not o:
            raise ValueError(tr('D365 里没找到订单 {{no}}', no=no))
        ops, rid = self._ops(o), o["mcs_serviceorderid"]
        no = o.get("mcs_ordernumber") or no
        prev = self.db.one("SELECT wp_job_ref, wp_job_id, last_action_id, state FROM wp_links WHERE d365_id=?", (rid,))
        if prev and prev["state"] != "handed_off":
            raise ValueError(tr('D365 订单 {{no}} 已经在同步列表里（WorkPal {{ref}}）', no=no, ref=prev["wp_job_ref"]))
        status = int(o.get("mcs_orderstatus") or 0)
        if status == ops.CANCELLED:
            raise ValueError(tr('D365 订单 {{no}} 已取消', no=no))
        if status >= ops.ONSITE_DONE:
            raise ValueError(tr('D365 订单 {{no}} 已经现场完工了，不用再同步', no=no))
        if not o.get("_mcs_engineer_value"):
            raise ValueError(tr('D365 订单 {{no}} 还没派工程师', no=no))
        d_eng = self.ops.personnel_by_id(o["_mcs_engineer_value"])  # D365 原单工程师：一直保持，状态代表他写
        if not d_eng.get("user_id"):
            raise ValueError(tr('D365 订单 {{no}} 的工程师 {{name}} 没有对应的系统用户，没法代表他写状态', no=no, name=d_eng.get("name") or ""))
        job = None
        if ref:
            job = next((j for disp, a in (("open", ()), ("closed", ("01-01-2020", "31-12-2035"))) for j in self.wp.jobs(disp, *a)
                        if (j.get("job_reference") or "").upper() == ref), None)
            if not job:
                raise ValueError(tr('WorkPal 里没找到工单 {{ref}}', ref=ref))
            old = self.db.one("SELECT order_no FROM wp_links WHERE wp_job_id=? AND d365_id<>?", (job["object_id"], rid))
            if old:
                raise ValueError(tr('WorkPal 工单 {{ref}} 已经关联了 D365 订单 {{no}}', ref=ref, no=old["order_no"]))
        users = self._cached("wp_users", self.wp.users)
        by_id = {u["id"]: u for u in users}
        on_job = [by_id[i] for i in assignee_ids(job) if i in by_id] if job else []
        if engineer.strip():
            wp_user = self._wp_user(engineer, users)
            if not wp_user:
                raise ValueError(tr('WorkPal 里没找到工程师 {{name}}', name=engineer.strip()))
        elif len(on_job) == 1:
            wp_user = on_job[0]
        elif on_job:
            raise ValueError(tr('WorkPal 工单 {{ref}} 指派了好几个人，请填 WorkPal 工程师（谁来做这单）', ref=ref))
        else:
            wp_user = self._wp_user(d_eng["name"], users)
            if not wp_user:
                raise ValueError(tr('请填 WorkPal 工程师（WorkPal 里谁来做这单）'))
        status_to = 0
        if job:
            if wp_user["id"] not in assignee_ids(job):
                self.wp.assign(job["object_id"], wp_user["id"])
            status_to = status_done_to(self.wp.action_log(job["object_id"]), wp_user["id"], status, ops)
        else:
            job = self._create_job(o, {"wp_user": wp_user})
            ref = job.get("job_reference") or ""
            if not ref:
                try:
                    ref = ((self.wp.job(job["object_id"]) or {}).get("job") or {}).get("job_reference") or ""
                except Exception:  # noqa: BLE001 - 只是显示用
                    pass
        last = prev["last_action_id"] if prev and prev["wp_job_id"] == job["object_id"] else 0  # 同一张单：接着上次的往下写
        if prev:
            self.db.x("DELETE FROM wp_links WHERE d365_id=?", (rid,))
        self.db.x("INSERT INTO wp_links(d365_id, order_no, customer, engineer, personnel_id, user_id, wp_job_id, wp_job_ref,"
                  " wp_user_id, d365_status, d365_status_name, kind, status_done_to, last_action_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (rid, no, str(o.get("_mcs_customer_value" + FV) or ""), wp_user["name"], d_eng["id"], d_eng["user_id"],
                   job["object_id"], ref, wp_user["id"], status, ops.status_name(o), ops.KIND, status_to, last))
        self.log("ok", no, tr('已手动关联 WorkPal 工单 {{ref}}（{{name}} 做），D365 保持原工程师 {{d365}}；D365 已有的状态不改，只写之后的新状态',
                              ref=ref or job["object_id"], name=wp_user["name"], d365=d_eng["name"]), kind="order")
        self.start()
        return {"order_no": no, "job_ref": ref, "engineer": wp_user["name"], "d365_engineer": d_eng["name"]}

    def _wp_user(self, name: str, users: list[dict]) -> dict | None:
        """按名字找 WorkPal 账号：试点名单里写了「D365名=WorkPal名」的先换成 WorkPal 名；名字两个词前后颠倒也算。"""
        pairs = engineer_names(self.db.settings().get("wp_engineers") or "")
        want = next((w for d, w in pairs if name_key(d) == name_key(name)), name).strip()
        by_name = {norm_name(u["name"]): u for u in users}
        return by_name.get(norm_name(want)) or by_name.get(norm_name(" ".join(reversed(want.split()))))

    # ---------- 详情（工作台点订单号 / 工单号弹出，只读） ----------
    def _link(self, d365_id: str) -> dict:
        rows = self.db.q("SELECT * FROM wp_links WHERE d365_id=?", (d365_id,))
        if not rows:
            raise ValueError(tr('同步列表里没有这一单'))
        return rows[0]

    def d365_detail(self, d365_id: str) -> dict:
        """D365 订单的主要信息（服务订单还有配件和借料进度）。"""
        link = self._link(d365_id)
        co = link.get("kind") == "co"
        o = (self.co_ops if co else self.ops).order(d365_id)

        def fv(k):
            v = o.get(k + FV)
            return str(v if v not in (None, "") else (o.get(k) if o.get(k) is not None else ""))
        out = {"kind": link.get("kind") or "so", "order_no": o.get("mcs_ordernumber") or link["order_no"],
               "type": fv("mcs_ordertype"), "status": fv("mcs_orderstatus"), "customer": fv("_mcs_customer_value"),
               "engineer": " ".join(fv("_mcs_engineer_value").replace("#", "").split()),
               "model": o.get("mcs_equipmentmodel") or "", "equipment_no": o.get("mcs_equipmentno") or "",
               "address": o.get("mcs_equipmentlocation") or "", "contact": o.get("mcs_equipmentcontact1") or "",
               "phone": o.get("mcs_equipmentcontacttel") or "", "description": o.get("mcs_orderdescription") or "",
               "created": uk_time(o.get("createdon")), "dispatched": uk_time(o.get("mcs_dispatchdate")),
               "appointment": uk_time(o.get("mcs_appointmenttime")), "set_off": uk_time(o.get("mcs_setofftime")),
               "completed": uk_time(o.get("mcs_onsitecompletiondate")),
               "hours": fv("mcs_systemrunningtime" if co else "mcs_currentoperatinghours"),
               "url": self.d365.record_url(d365_id, "mcs_consultationorder" if co else "mcs_serviceorder"), "parts": []}
        if co:
            out.update(travel_mode=fv("mcs_travelmode"), check_passed=fv("mcs_acceptancepassed"))
            return out
        try:
            parts, borrows = self.ops.parts_and_borrows(d365_id)
        except NeedLogin:
            raise
        except Exception as e:  # noqa: BLE001 - 配件读不到不影响看订单
            out["parts_error"] = str(e)[:200]
            return out
        for p in parts:
            b = borrows.get(p.get("material_id") or "") or {}
            out["parts"].append({"part_no": p.get("part_no") or "", "name": p.get("name") or "", "qty": p.get("quantity"),
                                 "shipped": p.get("shipped_qty"), "request": b.get("code") or "", "erp": b.get("sap_number") or "",
                                 "status": str(b.get("status") or "")})
        return out

    def wp_detail(self, d365_id: str) -> dict:
        """WorkPal 工单的主要信息、配件、操作记录（备注带内容）。"""
        link = self._link(d365_id)
        jid = link.get("wp_job_id")
        if not jid:
            raise ValueError(tr('这单还没有在 WorkPal 建单'))
        data = self.wp.job(jid) or {}
        job = data.get("job") or {}

        def when(k):
            v = str(job.get(k) or "")
            return "" if not v or v.startswith("0000") else v[:16]
        acts, status, notes = [], "", 0
        for a in self.wp.action_log(jid):
            aid = int(a.get("action_id") or 0)
            text = re.sub(r"file DOC-[0-9a-f-]+\.\w+", "a file", a.get("action") or "")
            row = {"at": (uk_local(utc(a["timestamp"])).strftime("%Y-%m-%d %H:%M") if utc(a.get("timestamp"))
                          else str(a.get("meta_timestamp") or "")[:16]), "text": text, "note": ""}
            if aid in (A_NOTE, A_NOTE_EDIT) and a.get("related_id") and notes < 30:
                notes += 1
                try:
                    row["note"] = (self.wp.note(a["related_id"]).get("note") or "").strip()
                except NeedLogin:
                    raise
                except Exception:  # noqa: BLE001 - 备注读不到就只显示操作
                    pass
            status = WP_PROGRESS.get(aid, status)
            acts.append(row)
        if when("completion_date"):
            status = "completed"
        return {"job_ref": job.get("job_reference") or link.get("wp_job_ref") or "", "title": job.get("job_title") or "",
                "status": status or "not_received", "job_type": job.get("job_type") or "", "priority": job.get("priority") or "",
                "client": job.get("client_name") or "", "site": job.get("site_name") or "",
                "address": site_address(job.get("site_address") or "", job.get("site_postcode") or ""),
                "contact": job.get("site_contact") or "", "phone": job.get("site_telephone") or "",
                "description": re.sub(r"\n\s*\n(\s*\n)+", "\n\n", (job.get("job_description") or "").strip()), "client_reference": job.get("client_reference") or "",
                "due": when("required_completion_date"), "started": when("start_date"), "completed": when("completion_date"),
                "photos": int(job.get("photos_total") or 0), "creator": job.get("creator_name") or "",
                "parts": [{"code": p.get("part_code") or "", "name": p.get("part_description") or "",
                           "required": p.get("part_quantity_required"), "used": p.get("part_quantity")}
                          for p in self.wp.parts(jid, data)],
                "actions": acts[::-1]}


# 操作记录 → 工单进度（工作台详情显示）
WP_PROGRESS = {A_RECEIVED: "received", A_TRAVEL_START: "travelling", A_TRAVEL_RESUME: "travelling", A_TRAVEL_STOP: "arrived",
               A_STARTED: "working", A_PAUSED: "paused", A_COMPLETED: "completed"}


def site_address(address: str, pc: str) -> str:
    """WorkPal 现场地址 + 邮编（地址里已经有邮编就不再加）。"""
    if pc and pc.replace(" ", "").lower() not in address.replace(" ", "").lower():
        return f"{address} {pc}".strip()
    return address


def uk_time(v) -> str:
    """D365 的 UTC 时间 → 英国当地时间「YYYY-MM-DD HH:MM」。"""
    if not v:
        return ""
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return str(v)
    return uk_local(dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).strftime("%Y-%m-%d %H:%M")
