"""WorkPal 同步：时间换算、参数编码、按 WorkPal 操作记录推进 D365。运行：python -m unittest discover tests"""
import contextlib
import tempfile
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path

from backend import fieldops as F
from backend import inspectionops as I
from backend.db import DB
from backend.workpal import _enc_params, norm_name, postcode, uk_local, utc
from backend.wpsync import WpSync, coord, engineer_names, file_type, name_key

ENG_WP, OFFICE_WP = "USR-eng", "USR-office"
T0 = 1_780_000_000  # 2026-05-28（英国夏令时）


class Helpers(unittest.TestCase):
    def test_uk_local_follows_summer_time(self):
        self.assertEqual(uk_local(datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc)), datetime(2026, 1, 15, 9, 0))
        self.assertEqual(uk_local(datetime(2026, 7, 1, 9, 0, tzinfo=timezone.utc)), datetime(2026, 7, 1, 10, 0))
        # 2026 年 3 月 29 日 01:00 UTC 开始、10 月 25 日 01:00 UTC 结束
        self.assertEqual(uk_local(datetime(2026, 3, 29, 0, 59, tzinfo=timezone.utc)).hour, 0)
        self.assertEqual(uk_local(datetime(2026, 3, 29, 1, 0, tzinfo=timezone.utc)).hour, 2)
        self.assertEqual(uk_local(datetime(2026, 10, 25, 0, 59, tzinfo=timezone.utc)).hour, 1)
        self.assertEqual(uk_local(datetime(2026, 10, 25, 1, 0, tzinfo=timezone.utc)).hour, 1)

    def test_enc_params_like_the_web_page(self):
        # 值先 encodeURIComponent，整串再 encodeURI：值里的 & / 空格不会把字段拆开
        self.assertEqual(_enc_params({"job_title": "A & B", "ou": "USR-1"}), "job_title=A%2520%2526%2520B///ou=USR-1")

    def test_names_and_postcodes(self):
        self.assertEqual(norm_name("Acme Plant Hire Ltd."), norm_name("ACME PLANT HIRE LIMITED"))
        self.assertEqual(postcode("Unit 4, Bow Road, Maidstone me15 6ab"), "ME15 6AB")
        self.assertEqual(utc("0"), None)


class FakeOps(F.FieldOps):
    def __init__(self):  # 不连 D365：状态码、node_name 等用 FieldOps 的
        self.status, self.calls, self.dates = 20, [], []

    def order(self, rid):
        return {"mcs_serviceorderid": rid, "mcs_orderstatus": self.status, "_mcs_engineer_value": "P1",
                "mcs_ordertype": getattr(self, "order_type", None), "mcs_ispassed": getattr(self, "passed", False),
                "mcs_dispatchdate": getattr(self, "dispatch", None), "_mcs_servicevehicleid_value": getattr(self, "order_vehicle", None), "mcs_travelmode": getattr(self, "travel", None),
                "mcs_setofftime": "2026-05-28T08:30:00Z" if self.status >= self.DEPARTED else None,
                "mcs_onsitecompletiondate": "2026-05-28T12:00:00Z" if self.status >= self.ONSITE_DONE else None}

    caller = ""
    callers: list = []

    @contextlib.contextmanager
    def as_user(self, user_id):
        old, self.caller = self.caller, user_id
        try:
            yield
        finally:
            self.caller = old

    def _go(self, name, status, *a):
        self.calls.append((name, *a))
        self.callers = [*self.callers, self.caller]
        self.status = status

    def accept(self, rid): self._go("accept", self.ACCEPTED)
    def pass_risk_assessment(self, rid):
        self.calls.append(("risk_pass",))
        self.passed = True
    def set_off(self, rid, lat=None, lng=None, mode=None):
        self.travel = mode
        self._go("set_off", self.DEPARTED, lat, lng)
    def arrive(self, rid, km=None, lat=None, lng=None): self._go("arrive", self.ARRIVED)
    def pause(self, rid, reason, when): self._go("pause", self.PAUSE, reason)
    def resume(self, rid, when): self._go("resume", self.ARRIVED)
    def complete(self, rid, hours=None): self._go("complete", self.ONSITE_DONE, hours)
    def add_progress(self, rid, text, when, order_no=""): self.calls.append(("progress", text))
    def upload_file(self, rid, name, data, ftype):
        self.calls.append(("upload", name, data, ftype))
        return "F-" + name

    d365_parts, borrows = [], {}

    def parts_and_borrows(self, rid): return self.d365_parts, self.borrows
    def set_consumption(self, sp_id, qty): self.calls.append(("consume", sp_id, qty))

    vehicle, applies, fail_pick = None, [], 0

    def vehicle_for(self, user_id): return self.vehicle
    def vehicle_applies(self, rid): return self.applies
    def create_vehicle_apply(self, rid, o, veh, user_id, when):
        self.calls.append(("apply", veh["mcs_servicevehicleid"], user_id, when))
        return "A1", "VUA001"
    def pick_vehicle(self, rid, aid, vid, vname, personnel_id, when):
        if self.fail_pick:
            self.fail_pick -= 1
            raise RuntimeError("boom")
        self.calls.append(("pick", aid, vid, vname, personnel_id))
    def return_vehicle_api(self, rid, before, after): self.calls.append(("return_api", before, after))
    def finish_return(self, rid, aid, vid, vname, personnel_id, before, after, when):
        self.calls.append(("finish_return", aid, vid, when))

    def backdate(self, rid, status, when, user_id, set_field=True):
        self.dates.append((status, when, user_id, set_field))

    status_name = staticmethod(F.FieldOps.status_name)


class FakeCoOps(FakeOps):
    """检验单：状态码、能不能暂停、代理商模式不出发到达，同 InspectionOps。"""
    KIND, ENTITY = "co", "mcs_consultationorder"
    ACCEPTED, DEPARTED, ARRIVED, PAUSE, ONSITE_DONE, CANCELLED = I.ACCEPTED, I.DEPARTED, I.ARRIVED, None, I.ONSITE_DONE, I.CANCELLED
    HAS_PARTS = HAS_VEHICLE = False
    node_name = staticmethod(I.InspectionOps.node_name)
    travel_needed = I.InspectionOps.travel_needed
    mode = 10
    missing = ()

    def missing_mileage(self, rid, o=None):
        return list(self.missing)

    def order(self, rid):
        return {**super().order(rid), "_kind": "co", "mcs_serviceordermode": self.mode}

    def prepare_complete(self, rid, hours=None):
        self._go("pass_items", self.status)
        return "3 个没填结果的检查项已写成 PASSED"


class FakeWp:
    def __init__(self, log, done_ts="0", parts=()):
        self.log, self.done_ts, self.part_rows, self.notes = log, done_ts, list(parts), []

    def action_log(self, job_id): return self.log
    def job(self, job_id): return {"job": {"completion_timestamp": self.done_ts}, "parts": self.part_rows, "tasks": self.tasks}
    tasks: list = []
    def parts(self, job_id, job=None): return [p for p in (job or self.job(job_id))["parts"] if not p.get("delete_id")]
    def add_note(self, job_id, text): self.notes.append(text)
    def add_part(self, job_id, code, description, required, used=0):
        pid = f"PRT-{len(self.part_rows) + 1}"
        self.part_rows.append({"object_id": pid, "part_code": code, "part_description": description,
                               "part_quantity_required": str(required), "part_quantity": str(used)})
        return pid
    texts: dict = {}

    def note(self, nid): return {"note": self.texts.get(nid, "Hours 1234.5")}
    def document(self, doc_id): return {"title": "Charger serial", "classification": "Photo", "content_type": {"extension": ".jpg"}}
    def download(self, doc_id): return b"JPEG" + doc_id.encode()
    def unassign(self, *a): self.removed = [*self.removed, ("unassign", *a)]
    def delete_job(self, job_id):
        if self.delete_error:
            raise RuntimeError(self.delete_error)
        self.removed = [*self.removed, ("delete", job_id)]
    removed: list = []
    delete_error = ""
    reports: dict = {}  # SANY Service Report：{CHK-…: 填的值}

    def form(self, chk): return {"form_id": "FRM-R", "title": "SANY Service Report", "data": self.reports.get(chk, {})}
    def form_fields(self, form_id): return REPORT_FIELDS


# WorkPal 表单生成器建的 SANY Service Report：字段名是生成的，按标题认
REPORT_FIELDS = {"number": {"type": "number", "label_text": "Machine hours (hour meter reading)"},
                 "number_1": {"type": "number", "label_text": "Van mileage when you set off"},
                 "number_2": {"type": "number", "label_text": "Van mileage when you finished"},
                 "checkbox_2": {"type": "checkbox", "label_text": "Hour meter photo taken"}}


def report(i, chk="CHK-1"):
    return act(i, 3, related_id=chk, form_title="SANY Service Report", action="Lee Ryan added a completed SANY Service Report on J-1")


def act(i, action_id, user=ENG_WP, **kw):
    return {"id": str(i), "action_id": str(action_id), "meta_user": user, "timestamp": str(T0 + i * 600), "action": "x", **kw}


class Pull(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(Path(self.tmp.name) / "t.db")
        self.sync = WpSync(self.db, d365=None, wp=None)
        self.sync.ops = self.ops = FakeOps()
        self.db.x("INSERT INTO wp_links(d365_id, order_no, engineer, personnel_id, user_id, wp_job_id, wp_user_id)"
                  " VALUES('R1', '2612000001', 'Lee Ryan', 'P1', 'SYS1', 'JOB-1', ?)", (ENG_WP,))
        self.db.save_settings({"wp_auto_accept": False, "wp_vehicle": False})  # 下面大多测工程师自己点接收；自动接单、领还车单独测

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def link(self):
        return self.db.one("SELECT * FROM wp_links WHERE d365_id='R1'")

    def test_full_visit_in_order(self):
        log = [act(1, 23, OFFICE_WP), act(2, 69), act(3, 74), act(4, 76), act(5, 255), act(6, 74), act(7, 76),
               act(8, 27, related_id="NOT-1", action="Lee Ryan added a General note."), act(9, 72)]
        self.sync.wp = FakeWp(log, done_ts=str(T0 + 6000))
        self.sync._pull(self.link())
        self.assertEqual([c[0] for c in self.ops.calls],
                         ["accept", "set_off", "arrive", "pause", "resume", "progress", "complete"])
        self.assertEqual(self.ops.calls[-1], ("complete", 1234.5))
        # 节点时间 = 工程师在 WorkPal 的操作时间；恢复维修不改工单上的到达时间；操作人 = 工程师
        self.assertEqual(self.ops.dates[0], (F.ACCEPTED, utc(T0 + 1200), "SYS1", True))
        self.assertEqual(self.ops.dates[4], (F.ARRIVED, utc(T0 + 4200), "SYS1", False))
        link = self.link()
        self.assertEqual((link["state"], link["last_action_id"], link["d365_status"]), ("done", 9, F.ONSITE_DONE))

    def test_pause_logged_by_complete_is_not_a_repair_pause(self):
        # App 点完成：先自动记一条「paused」停计时，几秒后才是「completed」。D365 不写暂停维修，直接现场完工
        log = [act(2, 74), act(3, 76), act(4, 72), act(5, 255), {**act(6, 4), "timestamp": str(T0 + 5 * 600 + 9)}]
        self.sync.wp = FakeWp(log, done_ts=str(T0 + 5 * 600 + 9))
        self.sync._pull(self.link())
        self.assertEqual([c[0] for c in self.ops.calls], ["accept", "set_off", "arrive", "complete"])
        self.assertEqual(self.link()["last_action_id"], 6)

    def test_real_pause_then_complete_much_later_is_still_written(self):
        log = [act(2, 74), act(3, 76), act(4, 255), act(5, 4)]  # 暂停 10 分钟后才完成：真的暂停维修
        self.sync.wp = FakeWp(log, done_ts=str(T0 + 3000))
        self.sync._pull(self.link())
        self.assertEqual([c[0] for c in self.ops.calls], ["accept", "set_off", "arrive", "pause", "resume", "complete"])

    def test_fresh_pause_waits_for_possible_complete(self):
        from unittest import mock
        import backend.wpsync as W
        now = utc(T0 + 4 * 600 + 30)  # 暂停才 30 秒，后面还没有别的操作
        real = W.datetime

        class Clock(real):
            @classmethod
            def now(cls, tz=None): return now
        log = [act(2, 74), act(3, 76), act(4, 255), act(5, 8, OFFICE_WP, related_id="DOC-1")]
        self.sync.wp = FakeWp(log)
        with mock.patch.object(W, "datetime", Clock):
            self.sync._pull(self.link())
            self.assertEqual([c[0] for c in self.ops.calls], ["accept", "set_off", "arrive"])
            self.assertEqual(self.link()["last_action_id"], 3)  # 停在暂停前，下一轮再看
            now = utc(T0 + 4 * 600 + 301)  # 过了 5 分钟还没完成：真的暂停
            self.sync._pull(self.link())
        self.assertEqual([c[0] for c in self.ops.calls], ["accept", "set_off", "arrive", "pause", "upload"])
        self.assertEqual(self.link()["last_action_id"], 5)

    def test_auto_accept_at_dispatch_time_as_engineer(self):
        self.db.save_settings({"wp_auto_accept": True})
        self.ops.dispatch = "2026-05-28T08:00:00Z"
        self.sync.wp = FakeWp([act(1, 23, OFFICE_WP)])
        self.sync._pull(self.link())
        self.assertEqual([c[0] for c in self.ops.calls], ["accept"])
        self.assertEqual(self.ops.callers, ["SYS1"])  # 代表工程师写，不然中间件把工程师改成办公室的人
        self.assertEqual(self.ops.caller, "")
        self.assertEqual(self.ops.dates[0], (F.ACCEPTED, datetime(2026, 5, 28, 8, 0, tzinfo=timezone.utc), "SYS1", True))
        # 工程师之后在 WorkPal 点 Received：D365 已经接收，不再写
        self.sync.wp = FakeWp([act(1, 23, OFFICE_WP), act(2, 69), act(3, 74)])
        self.sync._pull(self.link())
        self.assertEqual([c[0] for c in self.ops.calls], ["accept", "set_off"])

    def test_parts_listed_when_added_and_consumption_written_for_shipped_on_complete(self):
        self.ops.d365_parts = [
            {"id": "SP1", "part_no": "60118196", "name": "Proximity Switch", "quantity": 2, "confirm_qty": 2, "shipped_qty": 2, "material_id": ""},
            {"id": "SP2", "part_no": "60118614", "name": "Wire Harness", "quantity": 1, "confirm_qty": None, "shipped_qty": None, "material_id": ""},
            {"id": "SP3", "part_no": "B222100000494", "name": "Oil Filter", "quantity": 1, "confirm_qty": 1, "shipped_qty": 1, "material_id": ""}]
        wp = self.sync.wp = FakeWp([act(2, 74), act(3, 76)])
        wp.part_rows.append({"object_id": "PRT-X", "part_code": "VAN1", "part_description": "Grease", "part_quantity": "1"})
        self.sync._pull(self.link())
        self.assertEqual([(p["part_code"], p["part_quantity_required"], p["part_quantity"]) for p in wp.part_rows[1:]],
                         [("60118196", "2.0", "0"), ("60118614", "1.0", "0"), ("B222100000494", "1.0", "0")])  # 一加就列，不等发货
        self.assertIn("VAN1 Grease", " ".join(r["msg"] for r in self.sync.logs()))  # 不是 D365 的配件：提醒办公室
        self.assertEqual(wp.part_rows[1]["part_description"], "Proximity Switch · Qty 2")  # App 只显示用量，数量写进名称
        listed = [r for r in self.sync.logs() if r["kind"] == "parts" and "60118196" in r["msg"]]
        self.assertEqual(len(listed), 1)  # 一轮列的配件只记一条日志
        self.assertIn("B222100000494 Oil Filter × 1", listed[0]["msg"])
        self.sync._pull(self.link())
        self.assertEqual(len(wp.part_rows), 4)  # 不重复列
        wp.part_rows[1]["part_quantity"] = "5"  # 填多了：按发货数量记
        wp.part_rows[2]["part_quantity"] = "1"  # 还没发货：不写，提醒办公室
        wp.done_ts = str(T0 + 6000)             # 第三个没填：记 0 并提醒
        self.sync._pull(self.link())
        self.assertEqual([c for c in self.ops.calls if c[0] == "consume"], [("consume", "SP1", 2.0), ("consume", "SP3", 0.0)])
        msgs = " ".join(r["msg"] for r in self.sync.logs())
        self.assertIn("60118614", msgs)
        self.assertIn("B222100000494", self.sync.logs()[0]["msg"])

    def test_log_kind_and_guess_for_old_rows(self):
        from backend.wpsync import guess_kind
        self.sync.log("ok", "1", "x", kind="van")
        self.db.x("INSERT INTO wp_log(level, order_no, msg) VALUES('ok', '2', '配件 / 借料进度已写到 WorkPal 备注')")
        self.assertEqual([r["kind"] for r in self.sync.logs()[:2]], ["parts", "van"])
        self.assertEqual(guess_kind("Lee Ryan 已接收（12-08 12:48）已写入 D365"), "status")
        self.assertEqual(guess_kind("已在 WorkPal 建单 J-02803 并指派给 Lee Ryan"), "order")

    def test_parts_note_written_once_list_settles(self):
        from unittest import mock
        import backend.wpsync as W
        clock = [1000.0]
        self.ops.d365_parts = [{"id": "SP1", "part_no": "60118196", "name": "Proximity Switch", "quantity": 1, "material_id": ""}]
        self.sync.wp = FakeWp([])
        with mock.patch.object(W.time, "monotonic", lambda: clock[0]):
            self.sync._pull(self.link())
            clock[0] += 120  # 办公室接着加第二个配件：重新计时
            self.ops.d365_parts = [*self.ops.d365_parts, {"id": "SP2", "part_no": "60118614", "name": "Wire Harness", "quantity": 1, "material_id": ""}]
            self.sync._pull(self.link())
            clock[0] += 200
            self.sync._pull(self.link())
            self.assertEqual(self.sync.wp.notes, [])  # 还没稳定 5 分钟
            clock[0] += 120
            self.sync._pull(self.link())
            self.sync._pull(self.link())
            self.assertEqual(len(self.sync.wp.notes), 1)  # 只写一条汇总
            self.assertIn("60118196 Proximity Switch x1: logged, waiting for parts request", self.sync.wp.notes[0])
            self.assertIn("60118614 Wire Harness", self.sync.wp.notes[0])
            self.ops.d365_parts = [{**p, "material_id": "M1", "shipped_qty": None} for p in self.ops.d365_parts]
            self.ops.borrows = {"M1": {"code": "JL001", "status_code": 30, "sap_number": "4900012"}}
            self.sync._pull(self.link())
            clock[0] += W.NOTE_SETTLE
            self.sync._pull(self.link())
            self.assertEqual(len(self.sync.wp.notes), 2)
            self.assertIn("approved, sent to warehouse (request JL001, ERP 4900012)", self.sync.wp.notes[1])

    def test_note_type_edits_and_hours_from_text(self):
        from backend.wpsync import note_hours
        self.assertEqual(note_hours("Hours: 1234"), 1234)
        self.assertEqual(note_hours("Machine hours 2,500"), 2500)
        self.assertEqual(note_hours("Hrs 2500.5, all ok"), 2500.5)
        self.assertEqual(note_hours("工作小时：3456"), 3456)
        self.assertEqual(note_hours("Hour meter reading 812"), 812)
        self.assertIsNone(note_hours("Replaced 2 filters, 3 hours on site"))  # 「3 hours」是数字在前，不算
        self.sync.wp = FakeWp([act(2, 27, related_id="NOT-1", action="Lee Ryan added a Van Mileage note."),
                               act(3, 28, related_id="NOT-1", action="Lee Ryan edited a Van Mileage note.")])
        self.sync._pull(self.link())
        self.assertEqual([c for c in self.ops.calls if c[0] == "progress"],
                         [("progress", "[WorkPal] Van Mileage: Hours 1234.5"), ("progress", "[WorkPal] Van Mileage (edited): Hours 1234.5")])
        self.assertEqual(self.link()["hours"], 1234.5)

    def task(self, tid="TSK-1", text="Replaced ignition switch", by=ENG_WP, user=ENG_WP, **kw):
        return {"object_id": tid, "task_description": text, "completed_by": by, "meta_user": user, "delete_id": "", **kw}

    def test_task_goes_to_progress_once_before_completion(self):
        # Lee 的写法：签名前加一条 Task，添加、完成各一条操作记录，然后点完成
        whens = []
        self.ops.add_progress = lambda rid, text, when, order_no="": (self.ops.calls.append(("progress", text)), whens.append(when))
        log = [act(2, 74), act(3, 76), act(4, 72), act(5, 40, related_id="TSK-1"), act(6, 43, related_id="TSK-1")]
        wp = self.sync.wp = FakeWp(log)
        wp.tasks = [self.task()]
        self.sync._pull(self.link())
        self.sync._pull(self.link())
        wp.log, wp.done_ts = [*log, act(7, 4)], str(T0 + 4200)
        self.sync._pull(self.link())
        self.assertEqual([c for c in self.ops.calls if c[0] == "progress"], [("progress", "[WorkPal] Task: Replaced ignition switch")])
        self.assertEqual(whens, [utc(T0 + 3600)])
        self.assertEqual(self.ops.calls[-1][0], "complete")

    def test_progress_time_is_set_again_after_create(self):
        ops, calls = F.FieldOps(None), []
        ops._post = lambda path, body: calls.append(("post", path)) or {"mcs_serviceorderprocessingprogressid": "PP1"}
        ops._patch = lambda path, body: calls.append(("patch", path, body))
        ops.add_progress("R1", "x", utc(T0))
        self.assertEqual(calls[1], ("patch", "mcs_serviceorderprocessingprogresses(PP1)", {"mcs_processingtime": F.iso(utc(T0))}))

        def boom(*a): raise RuntimeError("boom")
        ops._patch = boom
        ops.add_progress("R1", "x", utc(T0))  # 时间没改成不报错，免得重试写成两条

    def test_edited_office_and_deleted_tasks(self):
        wp = self.sync.wp = FakeWp([act(2, 69)])
        wp.tasks = [self.task(), self.task("TSK-2", "Office to-do", by="", user=OFFICE_WP), self.task("TSK-3", "gone", delete_id="DEL-1"), self.task("TSK-4", " ")]
        self.sync._pull(self.link())
        wp.tasks = [self.task(text="Replaced switch and relay"), self.task("TSK-2", "Office to-do")]  # 改了内容；办公室的那条工程师点了完成
        self.sync._pull(self.link())
        self.assertEqual([c[1] for c in self.ops.calls if c[0] == "progress"],
                         ["[WorkPal] Task: Replaced ignition switch", "[WorkPal] Task (edited): Replaced switch and relay", "[WorkPal] Task: Office to-do"])

    def test_task_write_failure_is_retried_before_completion(self):
        good = self.ops.add_progress
        def boom(*a, **kw): raise RuntimeError("boom")
        self.ops.add_progress = boom
        wp = self.sync.wp = FakeWp([act(2, 74), act(3, 76), act(4, 4)], done_ts=str(T0 + 2400))
        wp.tasks = [self.task()]
        self.sync._pull(self.link())
        self.assertEqual((self.link()["state"], self.link()["retries"]), ("open", 1))
        self.assertNotIn("complete", [c[0] for c in self.ops.calls])
        self.ops.add_progress = good
        self.sync._pull(self.link())
        self.assertEqual([c[0] for c in self.ops.calls][-2:], ["progress", "complete"])
        self.assertEqual(self.link()["state"], "done")

    def test_cancelled_in_d365_deletes_untouched_workpal_job(self):
        self.ops.status = F.CANCELLED
        # 接收、办公室的备注和配件不算干过活
        wp = self.sync.wp = FakeWp([act(1, 55, OFFICE_WP), act(2, 23, OFFICE_WP), act(3, 69), act(4, 27, OFFICE_WP), act(5, 47, OFFICE_WP)])
        self.sync._pull(self.link())
        self.assertEqual(wp.removed, [("delete", "JOB-1")])
        self.assertEqual(self.link()["state"], "cancelled")
        self.assertEqual(self.ops.calls, [])

    def test_cancelled_job_with_engineer_work_is_kept_and_unassigned(self):
        self.ops.status = F.CANCELLED
        for work in (act(4, 74), act(4, 72), act(4, 3), act(4, 8, OFFICE_WP), act(4, 59), act(4, 27), act(4, 40, related_id="TSK-1")):
            self.sync._set_link("R1", state="open")
            wp = self.sync.wp = FakeWp([act(3, 69), work])
            self.sync._pull(self.link())
            self.assertEqual(wp.removed, [("unassign", "JOB-1", ENG_WP)], work)
            self.assertEqual(self.link()["state"], "cancelled")

    def test_delete_failure_falls_back_to_unassign(self):
        self.ops.status = F.CANCELLED
        wp = self.sync.wp = FakeWp([act(3, 69)])
        wp.delete_error = "boom"
        self.sync._pull(self.link())
        self.assertEqual(wp.removed, [("unassign", "JOB-1", ENG_WP)])
        self.assertIn("boom", self.sync.logs()[0]["msg"])

    def test_never_deletes_when_action_log_is_empty(self):
        self.ops.status = F.CANCELLED
        wp = self.sync.wp = FakeWp([])
        self.sync._pull(self.link())
        self.assertEqual(wp.removed, [("unassign", "JOB-1", ENG_WP)])

    def test_cancelled_after_completion_is_caught(self):
        self.sync.co_ops = FakeCoOps()
        wp = self.sync.wp = FakeWp([act(3, 69)])
        self.sync._set_link("R1", state="done")
        self.db.x("INSERT INTO wp_links(d365_id, order_no, wp_job_id, wp_user_id, state, updated_at)"
                  " VALUES('R2', '2', 'JOB-2', ?, 'done', datetime('now', 'localtime'))", (ENG_WP,))
        self.db.x("INSERT INTO wp_links(d365_id, order_no, wp_job_id, wp_user_id, state, kind, updated_at)"
                  " VALUES('C1', '3', 'JOB-3', ?, 'done', 'co', datetime('now', 'localtime'))", (ENG_WP,))
        asked = {}
        self.ops.cancelled_ids = lambda ids: asked.setdefault("so", sorted(ids)) and {"R1"}
        self.sync.co_ops.cancelled_ids = lambda ids: asked.setdefault("co", sorted(ids)) and set()
        self.sync._cancelled_later()
        self.assertEqual(asked, {"so": ["R1", "R2"], "co": ["C1"]})
        self.assertEqual(wp.removed, [("delete", "JOB-1")])
        self.assertEqual([r["state"] for r in self.db.q("SELECT state FROM wp_links ORDER BY d365_id")], ["done", "cancelled", "done"])

    def test_cancelled_ids_query(self):
        from urllib.parse import unquote
        urls = []
        ops = F.FieldOps(types.SimpleNamespace(get_all=lambda u: urls.append(unquote(u)) or [{"mcs_serviceorderid": "A"}]))
        self.assertEqual(ops.cancelled_ids(["A", "B"]), {"A"})
        self.assertIn("mcs_orderstatus eq 15 and (mcs_serviceorderid eq A or mcs_serviceorderid eq B)", urls[0])
        co = I.InspectionOps(types.SimpleNamespace(get_all=lambda u: urls.append(unquote(u)) or []))
        self.assertEqual(co.cancelled_ids(["C"]), set())
        self.assertIn("mcs_status eq 100 and (mcs_consultationorderid eq C)", urls[1])

    def test_delete_job_checks_it_is_really_gone(self):
        from backend.workpal import WorkPal
        wp = WorkPal(None, lambda: {}, None)
        calls = []
        wp._call = lambda m, url, **kw: calls.append((m, url)) or {}
        wp.job = lambda jid: {"job": {"object_id": jid, "delete_id": ""}}
        with self.assertRaises(RuntimeError):
            wp.delete_job("JOB-1")
        self.assertEqual(calls[0][0], "POST")
        self.assertIn("r=batch_delete&job_id=JOB-1&", calls[0][1])

        def gone(jid): raise RuntimeError("WorkPal 返回错误 404：Not Found")
        wp.job = gone
        wp.delete_job("JOB-1")

    def test_no_van_when_completed_without_departure(self):
        self.db.save_settings({"wp_vehicle": True})
        self.ops.vehicle = {"mcs_servicevehicleid": "V1", "mcs_name": "GJ71 RYR", "mcs_status": 10}
        order = {**self.ops.order("R1"), "mcs_orderstatus": 105, "mcs_setofftime": None}  # 办公室异常完工
        self.assertEqual(self.sync._vehicle(self.link(), order), 0)
        self.assertEqual(self.sync._vehicle(self.link(), order), 0)
        self.assertEqual(self.ops.calls, [])
        self.assertEqual(self.sync._vehicle_row("R1")["skip"], "no-departure")

    def test_van_taken_on_departure_and_returned_on_completion(self):
        from backend.wpsync import trip_miles
        self.assertEqual(trip_miles([45210, 45230, 45260]), (45210, 45260))
        self.assertEqual(trip_miles([38.5]), (0, 0))  # 只有一条：分不清出发还是完工，记 0 让办公室补
        self.assertEqual(trip_miles([]), (0, 0))
        self.db.save_settings({"wp_vehicle": True})
        self.ops.vehicle = {"mcs_servicevehicleid": "V1", "mcs_name": "GJ71 RYR", "mcs_status": 10}
        self.ops.fail_pick = 1
        mileage = lambda i, nid, verb="added": act(i, 27 if verb == "added" else 28, related_id=nid, action=f"Lee Ryan {verb} a Van Mileage note.")
        log = [act(2, 69), act(3, 74), mileage(4, "NOT-1")]
        wp = self.sync.wp = FakeWp(log)
        wp.texts = {"NOT-1": "Van mileage 45,200", "NOT-2": "45,260 at site"}
        self.sync._pull(self.link())  # 用车申请建好了，领用记录写失败：下一轮接着写，不重复建申请
        self.assertEqual([c for c in self.ops.calls if c[0] in ("apply", "pick")],
                         [("apply", "V1", "SYS1", datetime(2026, 5, 28, 8, 30, tzinfo=timezone.utc))])
        self.sync._pull(self.link())
        self.sync._pull(self.link())
        self.assertEqual([c[0] for c in self.ops.calls if c[0] in ("apply", "pick")], ["apply", "pick"])
        self.assertEqual(self.ops.calls[-1], ("pick", "A1", "V1", "GJ71 RYR", "P1"))
        wp.texts = {**wp.texts, "NOT-1": "Van mileage 45,210"}  # 改过的备注按新数字
        wp.log = log + [mileage(5, "NOT-1", "edited"), act(6, 76), mileage(7, "NOT-2")]
        wp.done_ts = str(T0 + 6000)
        self.sync._pull(self.link())
        vcalls = [c for c in self.ops.calls if c[0] in ("return_api", "finish_return")]
        self.assertEqual(vcalls, [("return_api", 45210, 45260),
                                  ("finish_return", "A1", "V1", datetime(2026, 5, 28, 12, 0, tzinfo=timezone.utc))])
        self.sync._pull(self.link())
        self.assertEqual(len([c for c in self.ops.calls if c[0] == "finish_return"]), 1)

    def test_service_report_form_wins_over_notes(self):
        from backend.wpsync import report_values
        self.assertEqual(report_values(REPORT_FIELDS, {"number": "2,512", "number_1": "45000", "number_2": "45080.5", "checkbox_2": "1"}),
                         {"hours": 2512, "before": 45000, "after": 45080.5})
        self.assertEqual(report_values(REPORT_FIELDS, {"number": "", "number_1": "45000"}), {"before": 45000})
        self.db.save_settings({"wp_vehicle": True})
        self.ops.vehicle = {"mcs_servicevehicleid": "V1", "mcs_name": "GL70 CYZ", "mcs_status": 10}
        mileage = lambda i, nid: act(i, 27, related_id=nid, action="Lee Ryan added a Van Mileage note.")
        wp = self.sync.wp = FakeWp([act(2, 74), mileage(3, "NOT-1"), act(4, 76), act(5, 27, related_id="NOT-3", action="Lee Ryan added a General note."),
                                    mileage(6, "NOT-2"), report(7)], done_ts=str(T0 + 6000))
        wp.texts = {"NOT-1": "45,100", "NOT-2": "45,190", "NOT-3": "Hours 1234.5"}
        wp.reports = {"CHK-1": {"number": "2512", "number_1": "45000", "number_2": "45080"}}
        self.sync._pull(self.link())
        self.assertIn(("complete", 2512), self.ops.calls)  # 表单的小时数优先，不用备注里的 1234.5
        self.assertIn(("return_api", 45000, 45080), self.ops.calls)  # 表单的里程优先，不用 Van Mileage 备注
        self.assertTrue(any("SANY Service Report" in l["msg"] for l in self.sync.logs()))

    def test_service_report_bad_mileage_falls_back_to_notes(self):
        self.db.save_settings({"wp_vehicle": True})
        self.ops.vehicle = {"mcs_servicevehicleid": "V1", "mcs_name": "GL70 CYZ", "mcs_status": 10}
        mileage = lambda i, nid: act(i, 27, related_id=nid, action="Lee Ryan added a Van Mileage note.")
        wp = self.sync.wp = FakeWp([act(2, 74), mileage(3, "NOT-1"), act(4, 76), mileage(5, "NOT-2"), report(6)], done_ts=str(T0 + 6000))
        wp.texts = {"NOT-1": "45,100", "NOT-2": "45,190"}
        wp.reports = {"CHK-1": {"number": "", "number_1": "45080", "number_2": "45000"}}  # 完工比出发小：填反了
        self.sync._pull(self.link())
        self.assertIn(("return_api", 45100, 45190), self.ops.calls)
        self.assertIn(("complete", None), self.ops.calls)  # 表单没填小时数、备注也没写：照旧不带小时数
        self.assertTrue(any("比出发里程" in l["msg"] for l in self.sync.logs()))

    def test_engineer_without_van_travels_by_ground_transport(self):
        self.db.save_settings({"wp_vehicle": True})
        self.ops.vehicle = None  # D365 里没有车辆负责人是他的车
        self.sync.wp = FakeWp([act(2, 69), act(3, 74)])
        self.sync._pull(self.link())
        self.assertEqual(self.ops.travel, F.TRAVEL_GROUND)
        self.assertFalse([c for c in self.ops.calls if c[0] in ("apply", "pick")])  # 不领车，也不报「没找到车」
        msgs = [l["msg"] for l in self.sync.logs()]
        self.assertTrue(any("地面交通" in m for m in msgs))
        self.assertFalse(any("请办公室在 D365 给这单建用车申请" in m for m in msgs))

    def test_engineer_with_van_self_drives(self):
        self.ops.vehicle = {"mcs_servicevehicleid": "V1", "mcs_name": "GJ71 RYR", "mcs_status": 10}
        self.sync.wp = FakeWp([act(2, 69), act(3, 74)])
        self.sync._pull(self.link())
        self.assertEqual(self.ops.travel, F.TRAVEL_SELF_DRIVE)

    def test_van_left_alone_when_already_taken_in_app(self):
        self.db.save_settings({"wp_vehicle": True})
        self.ops.vehicle = {"mcs_servicevehicleid": "V1", "mcs_name": "GJ71 RYR"}
        self.ops.order_vehicle = "V1"
        self.sync.wp = FakeWp([act(2, 74), act(3, 76)], done_ts=str(T0 + 6000))
        self.sync._pull(self.link())
        self.assertFalse([c for c in self.ops.calls if c[0] in ("apply", "pick", "return_api", "finish_return")])
        self.assertIn("App", self.sync.logs()[0]["msg"])

    def test_risk_assessment_ticked_only_when_engineer_did_it(self):
        self.ops.order_type = 30  # 维修单：完工前要「评估是否通过」
        log = [act(2, 74), act(3, 76), act(4, 27, related_id="NOT-1", action="Lee Ryan added a General note.")]
        self.sync.wp = FakeWp(log, done_ts=str(T0 + 6000))
        self.sync._pull(self.link())
        self.assertNotIn("complete", [c[0] for c in self.ops.calls])  # 没做 DRA：不完工、不替他勾
        self.assertNotIn(("risk_pass",), self.ops.calls)
        self.assertIn("Dynamic Risk Assessment", self.link()["error"])
        self.sync.wp = FakeWp(log + [act(5, 3, action="Lee Ryan added a completed Dynamic Risk Assessment. on J-1")], done_ts=str(T0 + 6000))
        self.sync._pull(self.link())
        self.assertEqual([c[0] for c in self.ops.calls][-2:], ["risk_pass", "complete"])

    def test_catches_up_only_new_actions(self):
        self.sync.wp = FakeWp([act(2, 69)])
        self.sync._pull(self.link())
        self.sync.wp = FakeWp([act(2, 69), act(3, 74)])
        self.sync._pull(self.link())
        self.assertEqual([c[0] for c in self.ops.calls], ["accept", "set_off"])

    def test_start_work_without_travel_fills_in_departure_and_arrival(self):
        self.sync.wp = FakeWp([act(2, 72)])
        self.sync._pull(self.link())
        self.assertEqual([c[0] for c in self.ops.calls], ["accept", "set_off", "arrive"])

    def test_failure_stops_and_retries_later(self):
        def boom(rid): raise RuntimeError("D365 says no")
        self.ops.accept = boom
        self.sync.wp = FakeWp([act(2, 69), act(3, 74)])
        self.sync._pull(self.link())
        link = self.link()
        self.assertEqual((link["last_action_id"], link["retries"], link["state"]), (0, 1, "open"))
        self.assertIn("D365 says no", link["error"])
        self.assertEqual(self.ops.calls, [])

    def test_photos_go_to_d365_attachments_once(self):
        log = [act(2, 69), act(3, 8, OFFICE_WP, related_id="DOC-abcdef12-0000"), act(4, 8, related_id="DOC-99999999-1111")]
        self.sync.wp = FakeWp(log)
        self.sync._pull(self.link())
        ups = [c for c in self.ops.calls if c[0] == "upload"]
        self.assertEqual(len(ups), 2)  # 办公室补传的照片也同步
        self.assertEqual(ups[0][1:], ("WorkPal_Charger_serial_abcdef12.jpg", b"JPEGDOC-abcdef12-0000", "001"))
        # 同一张照片再出现（比如重试时）不再传
        self.db.x("UPDATE wp_links SET last_action_id=0")
        self.sync._pull(self.link())
        self.assertEqual(len([c for c in self.ops.calls if c[0] == "upload"]), 2)

    def test_completion_needs_arrival(self):
        self.sync.wp = FakeWp([act(2, 69)], done_ts=str(T0 + 9000))
        self.sync._pull(self.link())
        self.assertNotIn("complete", [c[0] for c in self.ops.calls])
        self.assertEqual(self.link()["retries"], 1)

class InspectionPull(unittest.TestCase):
    """检验单（Charlie 的 PDI）：接收 → 出发 → 到达 → 检查项默认通过 → 现场完工，状态码是检验单的。"""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(Path(self.tmp.name) / "t.db")
        self.sync = WpSync(self.db, d365=None, wp=None)
        self.sync.ops = FakeOps()
        self.sync.co_ops = self.ops = FakeCoOps()
        self.db.x("INSERT INTO wp_links(d365_id, order_no, engineer, personnel_id, user_id, wp_job_id, wp_user_id, kind)"
                  " VALUES('C1', '5226120889', 'Winzar Charles', 'P1', 'SYS2', 'JOB-2', ?, 'co')", (ENG_WP,))
        self.db.save_settings({"wp_auto_accept": False, "wp_vehicle": True})

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def link(self):
        return self.db.one("SELECT * FROM wp_links WHERE d365_id='C1'")

    def test_pdi_visit(self):
        log = [act(2, 69), act(3, 74, latitude="51.346720", longitude="0.764192"), act(4, 255), act(5, 76),
               act(6, 27, related_id="NOT-1", action="Charlie Winzar added a General note.")]
        self.sync.wp = FakeWp(log, done_ts=str(T0 + 6000))
        self.sync._pull(self.link())
        self.assertEqual([c[0] for c in self.ops.calls], ["accept", "set_off", "arrive", "progress", "pass_items", "complete"])
        self.assertEqual(self.ops.calls[-1], ("complete", 1234.5))  # Hours 备注 → 当前运行小时
        self.assertEqual(set(self.ops.callers), {"SYS2"})  # 都代表工程师写
        self.assertEqual(self.ops.calls[1], ("set_off", 51.34672, 0.764192))  # WorkPal 给的是文字，D365 要数字
        self.assertEqual([d[0] for d in self.ops.dates], [I.ACCEPTED, I.DEPARTED, I.ARRIVED, I.ONSITE_DONE])
        link = self.link()
        self.assertEqual((link["state"], link["d365_status"]), ("done", I.ONSITE_DONE))
        msgs = [r["msg"] for r in self.sync.logs()]
        self.assertTrue(any("不能暂停" in m for m in msgs))
        self.assertTrue(any("PASSED" in m for m in msgs))
        self.assertTrue(any("现场完工" in m for m in msgs))
        self.assertFalse(self.sync.wp.notes)  # 检验单没有配件进度备注

    def test_hours_from_photo_caption(self):
        self.sync.wp = FakeWp([act(2, 69), act(3, 72), act(4, 8, related_id="DOC-12345678abc")], done_ts=str(T0 + 6000))
        self.sync.wp.document = lambda doc_id: {"title": "Hours 4.9", "classification": "Photo", "content_type": {"extension": ".jpg"}}
        self.sync._pull(self.link())
        self.assertEqual(self.ops.calls[-1], ("complete", 4.9))

    def test_missing_mileage_photos_warn_office(self):
        self.ops.missing = ("Mileage photo upon arrival",)
        self.sync.wp = FakeWp([act(2, 69), act(3, 74), act(4, 76)], done_ts=str(T0 + 6000))
        self.sync._pull(self.link())
        self.assertEqual(self.ops.calls[-1][0], "complete")  # 只提醒，照常完工
        warns = [r["msg"] for r in self.sync.logs() if r["level"] == "warn"]
        self.assertTrue(any("Mileage photo upon arrival" in m for m in warns), warns)

    def test_dealer_mode_completes_from_accepted(self):
        self.ops.mode = I.DEALER_MODE
        self.sync.wp = FakeWp([act(2, 74), act(3, 76)], done_ts=str(T0 + 6000))
        self.sync._pull(self.link())
        self.assertEqual([c[0] for c in self.ops.calls], ["accept", "pass_items", "complete"])

    def test_completion_needs_arrival(self):
        self.sync.wp = FakeWp([act(2, 69)], done_ts=str(T0 + 9000))
        self.sync._pull(self.link())
        self.assertNotIn("complete", [c[0] for c in self.ops.calls])
        self.assertIn("已到达", self.link()["error"])


class InspectionOpsTest(unittest.TestCase):
    def setUp(self):
        self.sent = sent = []
        self.items = items = [{"mcs_consultationordercheckitemid": "K1", "mcs_checkresult": None, "mcs_checkresult2": None},
                              {"mcs_consultationordercheckitemid": "K2", "mcs_checkresult": 80, "mcs_checkresult2": 80},
                              {"mcs_consultationordercheckitemid": "K3", "mcs_checkresult": 10, "mcs_checkresult2": None}]

        class Br:
            def fetch_json(self, base, url, method="GET", body=None, headers=None):
                sent.append((method, url, body, dict(headers or {})))
                return {"Result": '{"Result": true}'} if "AcceptApi" in url else {"mcs_isneedonsitetrainingnew": None, "mcs_ordertype": 2,
                                                                                  "mcs_systemrunningtime": None}

        class D:
            browser, base = Br(), "https://x"
            def _api(self, p): return p
            def get_all(self, p): return items
            _action = __import__("backend.d365", fromlist=["D365"]).D365._action

        self.ops = I.InspectionOps(D())

    def test_empty_check_items_set_passed_others_untouched(self):
        with self.assertRaises(RuntimeError):  # 没有运行小时：检查项也先不动
            self.ops.prepare_complete("C1")
        self.assertFalse([x for x in self.sent if x[0] == "PATCH"])
        self.assertIn("2", self.ops.prepare_complete("C1", 12.5))
        patches = [(u, b) for m, u, b, _ in self.sent if m == "PATCH"]
        self.assertEqual(patches, [("mcs_consultationordercheckitems(K1)", {"mcs_checkresult": 10, "mcs_checkresult2": 10}),
                                   ("mcs_consultationordercheckitems(K3)", {"mcs_checkresult2": 10})])

    def test_missing_mileage(self):
        files = [{"Type": "001"}, {"Type": "007"}]
        self.ops.files = lambda rid: files
        o = {"mcs_ordertype": 2, "mcs_travelmode": 30, "mcs_serviceordermode": 10}
        self.assertEqual(self.ops.missing_mileage("C1", o), ["Mileage photo upon arrival"])
        files.append({"Type": "008"})
        self.assertEqual(self.ops.missing_mileage("C1", o), [])
        files.clear()
        for other in ({"mcs_travelmode": 40}, {"mcs_ordertype": 1}, {"mcs_serviceordermode": 20}):  # 不自驾 / 出厂 PDI / 经销商模式
            self.assertEqual(self.ops.missing_mileage("C1", {**o, **other}), [], other)
        self.assertEqual(len(self.ops.missing_mileage("C1", o)), 2)

    def test_complete_and_accept_as_engineer(self):
        with self.ops.as_user("SYS2"):
            self.ops.accept("C1")
            with self.assertRaises(RuntimeError) as e:  # 没有 Hours 备注：不完工
                self.ops.complete("C1")
            self.assertIn("Hours", str(e.exception))
            self.ops.complete("C1", 12.5)
        writes = [x for x in self.sent if x[0] != "GET"]
        (m1, u1, b1, h1), (m2, u2, b2, h2) = writes
        self.assertEqual((u1, b1["FormId"], h1["MSCRMCallerID"]), ("mcs_ConsultationOrderAcceptApi", "C1", "SYS2"))
        self.assertEqual((m2, u2), ("PATCH", "mcs_consultationorders(C1)"))
        self.assertEqual(b2, {"mcs_status": 70, "mcs_systemrunningtime": 12.5, "mcs_systemuser@odata.bind": "/systemusers(SYS2)"})  # K2 NO PASS：不勾

    def test_pdi_all_passed_ticks_check_passed(self):
        self.items[1]["mcs_checkresult"] = self.items[1]["mcs_checkresult2"] = 90  # N/A 也算通过
        self.ops.complete("C1", 12.5)
        self.assertIs([b for m, u, b, h in self.sent if m == "PATCH"][-1].get("mcs_acceptancepassed"), True)

    def test_normalize_to_service_order_fields(self):
        o = I.normalize({"mcs_consultationorderid": "C1", "mcs_name": "5226120889", "mcs_status": 20, "mcs_ordertype": 2,
                         "mcs_model": "SY50", "_mcs_equipment_value" + F.FV: "SYK11005", "mcs_engineerdestination": "128 Huang Xing Da Dao",
                         "mcs_equipmentlocation": " 1 Mantle Cl ", "mcs_dispatchtime": "2026-12-04T11:31:00Z"})
        self.assertEqual((o["mcs_serviceorderid"], o["mcs_ordernumber"], o["mcs_orderstatus"], o["_type_en"]), ("C1", "5226120889", 20, "Arrival PDI"))
        self.assertEqual((o["mcs_equipmentmodel"], o["mcs_equipmentno"], o["mcs_equipmentlocation"], o["mcs_dispatchdate"]),
                         ("SY50", "SYK11005", "1 Mantle Cl", "2026-12-04T11:31:00Z"))
        self.assertEqual(o["_job_type"], I.JOB_TYPE_PDI)


class PilotStart(unittest.TestCase):
    """只同步工程师加进试点以后派的单。"""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(Path(self.tmp.name) / "t.db")
        self.sync = WpSync(self.db, d365=None, wp=None)
        self.sync.ops = FakeOps()

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_existing_pilots_keep_enable_time_new_ones_start_now(self):
        self.db.save_settings({"wp_since": "2026-12-07T18:53:20Z"})
        first = self.sync._pilot_starts(self.db.settings(), [("Lee Ryan", "Lee Ryan")])
        self.assertEqual(first[name_key("Lee Ryan")], datetime(2026, 12, 7, 18, 53, 20, tzinfo=timezone.utc))
        later = self.sync._pilot_starts(self.db.settings(), [("Lee Ryan", "Lee Ryan"), ("Charles Winzar", "Charlie Winzar")])
        self.assertEqual(later[name_key("Lee Ryan")], first[name_key("Lee Ryan")])
        self.assertGreater(later[name_key("Winzar Charles")], datetime(2026, 12, 8, tzinfo=timezone.utc))
        # 删掉再加回来：从再加的时候算
        self.sync._pilot_starts(self.db.settings(), [("Lee Ryan", "Lee Ryan")])
        self.assertNotIn(name_key("Charles Winzar"), self.db.settings()["wp_pilot_since"])

    def test_orders_dispatched_before_joining_are_skipped(self):
        eng = {"id": "P2", "name": "Winzar Charles", "since": datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc), "wp_user": {"id": "USR-c"}}
        o = {"mcs_serviceorderid": "C9", "mcs_ordernumber": "5326121047", "mcs_orderstatus": 20, "_mcs_engineer_value": "P2",
             "mcs_dispatchdate": "2026-12-08T08:39:26Z"}
        self.assertEqual(self.sync._push(o, [eng]), 0)  # 没碰 WorkPal（wp 是 None，碰了会出错）


class ManualLink(unittest.TestCase):
    """人工把 D365 的一张订单接进同步：关联工程师在 WorkPal 开的单，或在 WorkPal 新建；D365 保持原工程师，已有状态不改。"""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(Path(self.tmp.name) / "t.db")
        self.sync = WpSync(self.db, d365=None, wp=None)
        self.sync.start = lambda: True
        self.ops = self.sync.ops = FakeOps()
        self.sync.co_ops = FakeCoOps()
        # D365 原单派给 Fred（不是试点工程师），WorkPal 里是 Charlie 在做
        self.orders = {"2612000777": {"mcs_serviceorderid": "R7", "mcs_ordernumber": "2612000777", "mcs_orderstatus": 20,
                                      "_mcs_engineer_value": "P1", "mcs_dispatchdate": "2026-11-01T08:00:00Z"}}
        self.ops.find = lambda no: self.orders.get(no)
        self.ops.personnel_by_id = lambda pid: {"id": pid, "name": "Fred Bloggs", "user_id": "SYS1"}
        self.sync.co_ops.find = lambda no: None
        self.db.save_settings({"wp_engineers": "Charles Winzar=Charlie Winzar"})
        self.assigned = assigned = []
        self.created = created = []
        self.log = []
        test = self

        class Wp(FakeWp):
            def users(self): return [{"id": ENG_WP, "name": "Charlie Winzar"}, {"id": "USR-fred", "name": "Fred Bloggs"}]
            def jobs(self, disp, *a):
                return {"open": [{"object_id": "JOB-9", "job_reference": "J-02811", "assignees": [{"uri": "/users/" + ENG_WP}]}],
                        "closed": [{"object_id": "JOB-8", "job_reference": "J-02700", "assignees": "[]"}]}[disp]
            def assign(self, job_id, user_id): assigned.append((job_id, user_id))
            def action_log(self, job_id): return test.log
        self.Wp = Wp
        self.sync.wp = Wp([])
        self.sync._create_job = lambda o, eng: created.append(eng["wp_user"]["id"]) or {"object_id": "JOB-new", "job_reference": "J-03000"}

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def link(self):
        return self.db.one("SELECT * FROM wp_links WHERE d365_id='R7'")

    def test_link_job_keeps_d365_engineer_and_only_writes_new_states(self):
        self.ops.status = self.orders["2612000777"]["mcs_orderstatus"] = F.ARRIVED  # D365 里已经到达
        self.log = [act(1, 69), act(2, 74), act(3, 76), act(4, 27, related_id="NOT-1", action="added a General note."), act(5, 255)]
        r = self.sync.link_manual(" 2612000777 ", "j-02811")
        self.assertEqual((r["job_ref"], r["engineer"], r["d365_engineer"]), ("J-02811", "Charlie Winzar", "Fred Bloggs"))
        self.assertEqual(self.assigned, [])  # 工单上已经是 Charlie
        link = self.link()
        # D365 保持原工程师 Fred（代表他写），WorkPal 跟 Charlie 的操作；到达那条以前的状态不再写
        self.assertEqual((link["personnel_id"], link["user_id"], link["wp_user_id"], link["status_done_to"]), ("P1", "SYS1", ENG_WP, 3))
        self.sync._pull(link)
        self.assertEqual([c[0] for c in self.ops.calls], ["progress", "pause"])  # 只写了到达之后的：备注、暂停
        self.assertTrue(all(u == "SYS1" for u in self.ops.callers))
        self.assertEqual(self.link()["personnel_id"], "P1")  # 没被当成改派

    def test_relink_after_reassigned_to_engineer_without_workpal(self):
        # 原来同步着（Charlie 做），D365 转派给没有 WorkPal 账号的 Fred → 自动停止同步；重新关联：D365 归 Fred，WorkPal 还是 Charlie 做
        self.ops.status = self.orders["2612000777"]["mcs_orderstatus"] = F.ACCEPTED
        self.db.x("INSERT INTO wp_links(d365_id, order_no, engineer, personnel_id, user_id, wp_job_id, wp_job_ref, wp_user_id, last_action_id, state)"
                  " VALUES('R7', '2612000777', 'Charlie Winzar', 'P-charlie', 'SYS-charlie', 'JOB-9', 'J-02811', ?, 4, 'handed_off')", (ENG_WP,))
        self.log = [act(1, 69), act(2, 27, related_id="NOT-1", action="added a General note."), act(3, 23, OFFICE_WP),
                    act(4, 24, OFFICE_WP), act(5, 74)]
        r = self.sync.link_manual("2612000777", "J-02811", "Charlie Winzar")
        self.assertEqual((r["engineer"], r["d365_engineer"]), ("Charlie Winzar", "Fred Bloggs"))
        link = self.link()
        self.assertEqual((link["personnel_id"], link["user_id"], link["wp_user_id"], link["state"], link["last_action_id"]),
                         ("P1", "SYS1", ENG_WP, "open", 4))  # 接着上次的往下写
        self.sync._pull(link)
        self.assertEqual([c[0] for c in self.ops.calls], ["set_off"])  # 之前的备注不重写
        self.assertEqual(self.ops.callers, ["SYS1"])  # 代表 D365 现在的工程师 Fred 写

    def test_relink_refused_while_still_syncing(self):
        self.db.x("INSERT INTO wp_links(d365_id, order_no, wp_job_ref, state) VALUES('R7', '2612000777', 'J-02811', 'open')")
        with self.assertRaises(ValueError):
            self.sync.link_manual("2612000777", "J-02811")

    def test_paused_in_d365_old_arrival_does_not_resume(self):
        self.ops.status = self.orders["2612000777"]["mcs_orderstatus"] = F.PAUSE_REPAIR
        self.log = [act(1, 69), act(2, 74), act(3, 76), act(4, 255), act(5, 74), act(6, 76)]  # 到达、暂停、又出发、又到达
        self.sync.link_manual("2612000777", "J-02811")
        self.assertEqual(self.link()["status_done_to"], 4)
        self.sync._pull(self.link())
        self.assertEqual([c[0] for c in self.ops.calls], ["resume"])  # 只有暂停之后那次到达才恢复维修

    def test_no_job_ref_creates_workpal_job(self):
        r = self.sync.link_manual("2612000777", "", "Charlie Winzar")
        self.assertEqual(self.created, [ENG_WP])
        link = self.link()
        self.assertEqual((r["job_ref"], link["wp_job_id"], link["personnel_id"], link["status_done_to"]), ("J-03000", "JOB-new", "P1", 0))

    def test_no_job_ref_and_no_engineer_uses_d365_engineers_account(self):
        self.sync.link_manual("2612000777", "")
        self.assertEqual(self.created, ["USR-fred"])

    def test_engineer_named_gets_assigned_to_closed_job(self):
        self.sync.link_manual("2612000777", "02700", "Charles Winzar")  # 试点名单里 Charles Winzar = WorkPal Charlie Winzar
        self.assertEqual(self.assigned, [("JOB-8", ENG_WP)])
        self.assertEqual(self.link()["wp_job_ref"], "J-02700")

    def test_refused(self):
        with self.assertRaisesRegex(ValueError, "没找到订单"):
            self.sync.link_manual("2612099999", "J-02811")
        with self.assertRaisesRegex(ValueError, "没找到工单"):
            self.sync.link_manual("2612000777", "J-09999")
        with self.assertRaisesRegex(ValueError, "没找到工程师"):
            self.sync.link_manual("2612000777", "J-02811", "Nobody Here")
        self.orders["2612000777"]["_mcs_engineer_value"] = None
        with self.assertRaisesRegex(ValueError, "还没派工程师"):
            self.sync.link_manual("2612000777", "J-02811")
        self.orders["2612000777"].update(_mcs_engineer_value="P1", mcs_orderstatus=F.ONSITE_DONE)
        with self.assertRaisesRegex(ValueError, "现场完工"):
            self.sync.link_manual("2612000777", "J-02811")
        self.orders["2612000777"]["mcs_orderstatus"] = 20
        self.sync.link_manual("2612000777", "J-02811")
        with self.assertRaisesRegex(ValueError, "已经在同步列表"):
            self.sync.link_manual("2612000777", "J-02700")
        self.orders["2612000888"] = {**self.orders["2612000777"], "mcs_serviceorderid": "R8", "mcs_ordernumber": "2612000888"}
        with self.assertRaisesRegex(ValueError, "已经关联了 D365 订单 2612000777"):
            self.sync.link_manual("2612000888", "J-02811")


class VehicleFor(unittest.TestCase):
    """自动领车只用工程师自己负责的车，不借用他以前申请过的（可能是别人的车）。"""
    def ops(self, rows):
        o = F.FieldOps.__new__(F.FieldOps)
        o.queries = []
        o.d = types.SimpleNamespace(get_all=lambda path: o.queries.append(path) or rows)
        return o

    def test_only_vehicles_he_manages(self):
        o = self.ops([{"mcs_servicevehicleid": "V1", "mcs_name": "GJ71 RYR"}])
        self.assertEqual(o.vehicle_for("SYS1")["mcs_name"], "GJ71 RYR")
        self.assertEqual(len(o.queries), 1)
        self.assertIn("_mcs_vehiclemanager_value", o.queries[0])

    def test_no_own_vehicle_no_fallback(self):
        o = self.ops([])
        self.assertIsNone(o.vehicle_for("SYS2"))
        self.assertEqual(len(o.queries), 1)  # 没再去查他以前的用车申请
        self.assertIsNone(o.vehicle_for(""))


class SiteChoice(unittest.TestCase):
    """D365 单上没有地址时选哪个 WorkPal 现场。"""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(Path(self.tmp.name) / "t.db")
        self.sync = WpSync(self.db, d365=None, wp=None)
        self.made = made = []

        class Wp:
            def __init__(self, sites): self._sites = sites
            def sites(self, gid, cid): return self._sites
            def create_site(self, gid, cid, address, *a):
                made.append(address)
                return "SIT-new"
        self.Wp = Wp
        self.o = {"mcs_ordernumber": "5226120888", "mcs_equipmentlocation": "", "_mcs_customer_value" + F.FV: "SANY HEAVY MACHINERY (UK) LTD"}

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_single_site_is_used(self):
        self.sync.wp = self.Wp([{"object_id": "SIT-1", "site_address": "Fletcher Bank"}])
        self.assertEqual(self.sync._site("G", "C", self.o), "SIT-1")

    def test_several_sites_not_guessed(self):
        sites = [{"object_id": "SIT-1", "site_address": "Fletcher Bank"}, {"object_id": "SIT-2", "site_address": "Coatbridge yard, ML5 4RP"}]
        self.sync.wp = self.Wp(sites)
        self.assertEqual(self.sync._site("G", "C", self.o), "SIT-new")
        self.assertEqual(self.made, ["SANY HEAVY MACHINERY (UK) LTD"])
        self.assertIn("没有设备地址", self.sync.logs()[0]["msg"])
        self.sync.wp = self.Wp([*sites, {"object_id": "SIT-3", "site_address": "SANY HEAVY MACHINERY (UK) LTD"}])
        self.assertEqual(self.sync._site("G", "C", self.o), "SIT-3")  # 下次用这个，不再新建


class NamesAndFiles(unittest.TestCase):
    def test_engineer_name_mapping(self):
        self.assertEqual(engineer_names("Lee Ryan, Charles Winzar=Charlie Winzar；"),
                         [("Lee Ryan", "Lee Ryan"), ("Charles Winzar", "Charlie Winzar")])
        self.assertEqual(name_key("Winzar  Charles "), name_key("charles winzar"))

    def test_coordinates_sent_as_numbers(self):
        self.assertEqual((coord("51.346720"), coord("0.764192"), coord(""), coord(None), coord("x")), (51.34672, 0.764192, None, None, None))

    def test_inspection_file_types(self):
        self.assertEqual(file_type("Standard accessories", kind="co"), "012")
        self.assertEqual(file_type("Service ticket", kind="co"), "118")
        self.assertEqual(file_type("Service ticket"), "011")
        # 维修单有故障时 D365 必传故障近照和故障远照
        self.assertEqual([file_type(c) for c in ("Fault close", "Fault close-up", "Leak", "Fault wide", "Fault area", "Wide shot of damage", "Whole machine")],
                         ["004", "004", "004", "005", "005", "005", "002"])
        self.assertEqual(file_type("Serial plate", kind="co"), "001")
        # 自驾的检验单 D365 要出发前、到达后两张里程照
        self.assertEqual([file_type(c, kind="co") for c in ("Mileage start", "Odometer before leaving", "Mileage arrive", "Mileage end", "mileage")],
                         ["007", "007", "008", "008", "008"])


class FieldOpsCallerTest(unittest.TestCase):
    def test_writes_inside_as_user_carry_caller_header(self):
        sent = []

        class Br:
            def fetch_json(self, base, url, method="GET", body=None, headers=None):
                sent.append((method, dict(headers or {})))
                return {}

        class D:
            browser, base = Br(), "https://x"
            def _api(self, p): return p

        ops = F.FieldOps(D())
        ops.accept("R1")
        with ops.as_user("SYS1"):
            ops.accept("R1")
        ops.accept("R1")
        self.assertEqual([h.get("MSCRMCallerID") for _, h in sent], [None, "SYS1", None])


class Detail(unittest.TestCase):
    """工作台点订单号 / 工单号弹出的详情：只读。"""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(Path(self.tmp.name) / "t.db")
        self.sync = WpSync(self.db, d365=types.SimpleNamespace(record_url=lambda rid, e: f"url/{e}/{rid}"), wp=None)
        self.sync.ops = self.ops = FakeOps()
        self.db.x("INSERT INTO wp_links(d365_id, order_no, wp_job_id, wp_job_ref) VALUES('R1', '2612000001', 'JOB-1', 'J-00001')")

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_d365_detail_uk_times_and_parts(self):
        self.ops.d365_parts = [{"part_no": "60118196", "name": "Switch", "quantity": 2, "shipped_qty": 2, "material_id": "M1"}]
        self.ops.borrows = {"M1": {"code": "RM-1", "status": "已审批", "sap_number": "8001"}}
        self.ops.status = self.ops.DEPARTED
        d = self.sync.d365_detail("R1")
        self.assertEqual(d["set_off"], "2026-05-28 09:30")  # UTC 08:30 → 英国夏令时 09:30
        self.assertEqual(d["url"], "url/mcs_serviceorder/R1")
        self.assertEqual(d["parts"][0], {"part_no": "60118196", "name": "Switch", "qty": 2, "shipped": 2,
                                         "request": "RM-1", "erp": "8001", "status": "已审批"})
        with self.assertRaises(ValueError):
            self.sync.d365_detail("R9")

    def test_wp_detail_progress_notes_newest_first(self):
        wp = FakeWp([act(1, 23, OFFICE_WP, action="Fred assigned Lee"), act(2, 69, action="Lee received J-00001"),
                     act(3, 8, action="Lee uploaded file DOC-ab12-cd.jpg to Job J-00001 with caption: Front"),
                     act(4, 27, related_id="NOT-1", action="Lee added a General note."), act(5, 74, action="Lee started travel")])
        wp.texts = {"NOT-1": "Hose leaking"}
        wp.job = lambda jid: {"job": {"job_reference": "J-00001", "required_completion_date": "2026-05-30 08:00:00",
                                      "completion_date": "0000-00-00 00:00:00", "photos_total": "1"}, "parts": []}
        self.sync.wp = wp
        j = self.sync.wp_detail("R1")
        self.assertEqual((j["status"], j["due"], j["completed"], j["photos"]), ("travelling", "2026-05-30 08:00", "", 1))
        self.assertEqual(j["actions"][0]["text"], "Lee started travel")
        self.assertEqual(j["actions"][1]["note"], "Hose leaking")
        self.assertEqual(j["actions"][2]["text"], "Lee uploaded a file to Job J-00001 with caption: Front")


if __name__ == "__main__":
    unittest.main()



class ClientWithoutAccountAccess(unittest.TestCase):
    """登录账号读不到别的业务部门的客户（403）：按订单上的客户名和设备位置找 / 建 WorkPal 客户。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(Path(self.tmp.name) / "t.db")
        self.sync = WpSync(self.db, d365=None, wp=None)
        ops = FakeOps()

        def account(aid):
            raise RuntimeError("D365 返回错误 403：user with id U does not have ReadAccess right(s) for record with id A of entity 客户.")
        ops.account = account
        self.sync.ops = ops
        self.created = []
        sync = self

        class Wp:
            clients = []
            def all_clients(self): return self.clients
            def contract_groups(self): return [{"object_id": "CGR-1", "contract_group_name": "Direct Customer"}]
            def create_client(self, gid, name, address, sap=""):
                sync.created.append((gid, name, address, sap))
                return "CLI-NEW"
        self.wp = self.sync.wp = Wp()
        self.order = {"mcs_ordernumber": "2612013453", "_mcs_customer_value": "ACC-1",
                      "_mcs_customer_value@OData.Community.Display.V1.FormattedValue": "JAMES JAMIESON ARDLETHEN DEVELOPMENTS LIMITED",
                      "mcs_equipmentlocation": "Ardlethen, Ellon, AB41 8PB"}

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_matches_existing_client_by_order_customer_name(self):
        self.wp.clients = [{"object_id": "CLI-9", "group_id": "CGR-2", "client_name": "James Jamieson Ardlethen Developments Ltd", "client_id": ""}]
        self.assertEqual(self.sync._client(self.order), ("CGR-2", "CLI-9"))
        self.assertEqual(self.created, [])
        self.assertTrue(self.db.one("SELECT 1 n FROM wp_log WHERE level='warn' AND order_no='2612013453'"))

    def test_creates_client_from_order_when_not_found(self):
        self.assertEqual(self.sync._client(self.order), ("CGR-1", "CLI-NEW"))
        self.assertEqual(self.created, [("CGR-1", "JAMES JAMIESON ARDLETHEN DEVELOPMENTS LIMITED", "Ardlethen, Ellon, AB41 8PB", "")])
        # 记住了，下一单同一客户不再读 D365
        self.assertEqual(self.sync._client(self.order), ("CGR-1", "CLI-NEW"))
        self.assertEqual(len(self.created), 1)

    def test_other_errors_still_fail(self):
        def account(aid):
            raise RuntimeError("D365 返回错误 500：boom")
        self.sync.ops.account = account
        with self.assertRaises(RuntimeError):
            self.sync._client(self.order)
