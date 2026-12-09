"""在 D365 里替工程师推进检验单（mcs_consultationorder：发货 / 到货 PDI、交机、开机、巡检）的状态，给 WorkPal 同步用。

接口同 fieldops.FieldOps（服务订单），WorkPal 同步按 link 的类型选用。做法照 D365 检验单表单的按钮
（mcs_/Scripts/Service/ConsultationOrder/ConsultationOrderForm.js）：
  接收      accept：调 mcs_ConsultationOrderAcceptApi(FormId, DispatchRecordId = 全 0)
  出发      SetOff：PATCH mcs_status = 40（+ 起点经纬度 mcs_startlatitude / mcs_startlongitude）
  到达      Arrived：PATCH mcs_status = 50（+ 经纬度 mcs_latitude / mcs_longitude）
  现场完工  completionOnSite：PATCH mcs_status = 70 + mcs_systemuser = 操作人。之前表单要求：
            英国的交机 / 开机 / 巡检单「评估是否通过」（mcs_ispassed）已勾；交机 / 开机单填了「是否需要现场培训」。
            另外按办公室的要求（2026-12-08），检查项（mcs_consultationordercheckitem）没填结果的默认写「通过」；
            当前运行小时（mcs_systemrunningtime，工程师在 WorkPal 写的 Hours 备注）一定要写——D365 表单现场完工不查，
            但提交审批（服务完工，checkCompletion）要求当前运行小时 / 行驶里程 / 方量至少一项，同服务订单的规则。
  暂停      检验单的暂停 / 恢复按钮 D365 已停用（suspendWorkEnable 直接返回 false），WorkPal 的暂停不写 D365。
代理商模式（mcs_serviceordermode = 20）的单 D365 不用出发、到达，接收后直接现场完工。
节点时间字段：mcs_acceptancetime / mcs_setofftime / mcs_arrivaltime / mcs_onsitecompletiontime；
状态变更记录同服务订单是 mcs_serviceorderstatuschangerecord，用 mcs_inspectionorder 和 mcs_inspectionorderstatus。
备注写成检验单的备注记录 mcs_inspectionordernoterecord（类型 100 其他）。
为了和服务订单共用同步流程，order() / orders_for() 把检验单整理成服务订单的字段名（见 normalize）。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from .i18n import tr
from .d365 import FV
from .fieldops import FieldOps, iso
from .workpal import uk_local

CO_SET = "mcs_consultationorders"
ACCEPTED, PAUSED_TRAVEL, DEPARTED, ARRIVED, SUSPEND, ONSITE_DONE, CANCELLED = 30, 35, 40, 50, 65, 70, 100
STATUS_NAMES = {10: "已创建", 20: "已派工", 21: "已转派", 29: "已拒单", 30: "已接收", 35: "暂停出发", 40: "已出发", 50: "已到达",
                65: "暂停维修", 70: "现场完工", 80: "提交审批", 81: "审批驳回", 90: "服务完工", 100: "已取消"}
TIME_FIELD = {ACCEPTED: "mcs_acceptancetime", DEPARTED: "mcs_setofftime", ARRIVED: "mcs_arrivaltime", ONSITE_DONE: "mcs_onsitecompletiontime"}
# 检验单类型（mcs_ordertype）
SHIPMENT_PDI, ARRIVAL_PDI, HANDOVER, STARTUP, RUST_PROOF, PATROL = 1, 2, 3, 4, 5, 6
TYPE_EN = {1: "Shipment PDI", 2: "Arrival PDI", 3: "EQUIP. Handover", 4: "Startup Order", 5: "Stock Inspection", 6: "Patrol Inspection"}
# 同步哪几类：防锈（库存检验）流程不同（不出发、到达），不同步
SYNC_TYPES = (SHIPMENT_PDI, ARRIVAL_PDI, HANDOVER, STARTUP, PATROL)
RISK_TYPES = (HANDOVER, STARTUP, PATROL)      # 英国要先做风险评估
TRAINING_TYPES = (HANDOVER, STARTUP)          # 要填「是否需要现场培训」
DEALER_MODE = 20
SELF_DRIVING = 30                             # 出行方式「自驾」（D365 默认）
MILEAGE_FILES = {"007": "Mileage photo before departure", "008": "Mileage photo upon arrival"}
CHECK_PASSED = 10                             # 检查项结果「PASSED」
CHECK_OK = (None, CHECK_PASSED, 90)           # 没填 / PASSED / N/A；别的（NO PASS 等）算没通过
PDI_TYPES = (SHIPMENT_PDI, ARRIVAL_PDI)       # 现场完工时勾「Check Passed」
NOTE_OTHER = 100
JOB_TYPE_PDI = ("8", "1")                     # WorkPal 工单类型 Machine PDI、优先级 Routine

SELECT = ("mcs_consultationorderid,mcs_name,mcs_status,mcs_ordertype,mcs_ispassed,mcs_serviceordermode,_mcs_engineer_value,_mcs_customer_value,"
          "_mcs_equipment_value,mcs_model,mcs_description,mcs_equipmentlocation,mcs_engineerdestination,mcs_customercontact,mcs_telephone,"
          "mcs_equipmentcontactphone,mcs_customerordertime,mcs_dispatchtime,mcs_setofftime,mcs_onsitecompletiontime,mcs_endlatitude,mcs_endlongitude,"
          "mcs_isneedonsitetrainingnew,mcs_existfault,_mcs_country_value,mcs_systemrunningtime,mcs_travelmode,mcs_acceptancepassed,createdon")


def normalize(c: dict) -> dict:
    """检验单 → 服务订单的字段名（同步流程按服务订单写的）。原字段也留着；_kind = co。"""
    o = dict(c)
    o.update({
        "_kind": "co",
        "mcs_serviceorderid": c.get("mcs_consultationorderid"),
        "mcs_ordernumber": c.get("mcs_name") or "",
        "mcs_orderstatus": c.get("mcs_status"),
        "mcs_orderstatus" + FV: tr(STATUS_NAMES.get(c.get("mcs_status"), str(c.get("mcs_status") or ""))),
        "_type_en": TYPE_EN.get(c.get("mcs_ordertype"), str(c.get("mcs_ordertype" + FV) or "")),
        "_job_type": JOB_TYPE_PDI,
        "mcs_equipmentmodel": c.get("mcs_model") or "",
        "mcs_equipmentno": str(c.get("_mcs_equipment_value" + FV) or ""),
        "mcs_orderdescription": c.get("mcs_description") or "",
        # 设备所在地；工程师目的地（mcs_engineerdestination）有时是导航随手填的，只在没有设备地址时用
        "mcs_equipmentlocation": (c.get("mcs_equipmentlocation") or c.get("mcs_engineerdestination") or "").strip(),
        "mcs_equipmentcontact1": c.get("mcs_customercontact") or "",
        "mcs_equipmentcontacttel": c.get("mcs_telephone") or c.get("mcs_equipmentcontactphone") or "",
        "mcs_appointmenttime": c.get("mcs_customerordertime"),
        "mcs_dispatchdate": c.get("mcs_dispatchtime"),
        "mcs_onsitecompletiondate": c.get("mcs_onsitecompletiontime"),
        "mcs_latitude": c.get("mcs_endlatitude"),
        "mcs_longitude": c.get("mcs_endlongitude"),
        "_mcs_servicevehicleid_value": None,
    })
    return o


class InspectionOps(FieldOps):
    KIND = "co"
    ENTITY = "mcs_consultationorder"
    ACCEPTED, DEPARTED, ARRIVED, PAUSE, ONSITE_DONE, CANCELLED = ACCEPTED, DEPARTED, ARRIVED, None, ONSITE_DONE, CANCELLED
    HAS_PARTS = HAS_VEHICLE = False

    def __init__(self, d365):
        super().__init__(d365)
        self._country: dict[str, str] = {}

    # ---------- 查 ----------
    def orders_for(self, personnel_ids: list[str], since: datetime) -> list[dict]:
        if not personnel_ids:
            return []
        who = " or ".join(f"_mcs_engineer_value eq {p}" for p in personnel_ids)
        types = " or ".join(f"mcs_ordertype eq {t}" for t in SYNC_TYPES)
        flt = f"({who}) and ({types}) and mcs_dispatchtime ge {iso(since)}"
        return [normalize(c) for c in self.d.get_all(f"{CO_SET}?$select={SELECT}&$filter={quote(flt)}&$orderby=mcs_dispatchtime asc")]

    def order(self, rid: str) -> dict:
        return normalize(self._get(f"{CO_SET}({rid})?$select={SELECT}"))

    def find(self, order_no: str) -> dict | None:
        """按单号找检验单（手动关联用），没有返回 None。"""
        flt = "mcs_name eq '{}'".format(order_no.replace("'", "''"))
        rows = self.d.get_all(f"{CO_SET}?$select={SELECT}&$filter={quote(flt)}")
        return normalize(rows[0]) if rows else None

    @staticmethod
    def node_name(status: int) -> str:
        return STATUS_NAMES.get(status, str(status))

    def travel_needed(self, o: dict) -> bool:
        return o.get("mcs_serviceordermode") != DEALER_MODE

    def country_code(self, o: dict) -> str:
        cid = o.get("_mcs_country_value") or ""
        if cid and cid not in self._country:
            self._country[cid] = (self._get(f"mcs_countries({cid})?$select=mcs_countrycode").get("mcs_countrycode") or "").upper()
        return self._country.get(cid, "")

    def risk_required(self, o: dict) -> bool:
        return o.get("mcs_ordertype") in RISK_TYPES and not o.get("mcs_ispassed") and self.country_code(o) == "GB"

    # ---------- 状态动作 ----------
    def accept(self, rid: str):
        res = self.d._action("mcs_ConsultationOrderAcceptApi", {"FormId": rid, "DispatchRecordId": "00000000-0000-0000-0000-000000000000"},
                             headers=self._hdr() or None)
        if isinstance(res, dict) and res.get("Result") is False:
            raise RuntimeError(res.get("Description") or tr('D365 没有接收这张检验单'))

    def set_off(self, rid: str, lat=None, lng=None, mode: int | None = None):
        body = {"mcs_status": DEPARTED}
        if mode:
            body["mcs_travelmode"] = mode  # 不写就是 D365 默认的自驾
        if lat is not None and lng is not None:
            body.update(mcs_startlatitude=lat, mcs_startlongitude=lng)
        self._patch(f"{CO_SET}({rid})", body)

    def arrive(self, rid: str, km: float | None = None, lat=None, lng=None):
        body = {"mcs_status": ARRIVED}
        if lat is not None and lng is not None:
            body.update(mcs_latitude=lat, mcs_longitude=lng)
        self._patch(f"{CO_SET}({rid})", body)

    def pause(self, rid: str, reason: int, when: datetime):
        raise RuntimeError(tr('检验单在 D365 里不能暂停'))

    def resume(self, rid: str, when: datetime):
        raise RuntimeError(tr('检验单在 D365 里不能暂停'))

    def pass_risk_assessment(self, rid: str):
        self._patch(f"{CO_SET}({rid})", {"mcs_ispassed": True})

    def check_items(self, rid: str) -> list[dict]:
        return self.d.get_all("mcs_consultationordercheckitems?$select=mcs_consultationordercheckitemid,mcs_checkresult,mcs_checkresult2"
                              "&$filter=" + quote(f"_mcs_consultationorder_value eq {rid} and statecode eq 0"))

    def pass_check_items(self, rid: str) -> int:
        """没填结果的检查项写「PASSED」（两个结果字段都看），返回改了几项。已填的（含 NO PASS、N/A）不动。"""
        n = 0
        for r in self.check_items(rid):
            body = {k: CHECK_PASSED for k in ("mcs_checkresult", "mcs_checkresult2") if r.get(k) is None}
            if body:
                self._patch(f"mcs_consultationordercheckitems({r['mcs_consultationordercheckitemid']})", body)
                n += 1
        return n

    def checks_passed(self, rid: str) -> bool:
        return all(r.get(k) in CHECK_OK for r in self.check_items(rid) for k in ("mcs_checkresult", "mcs_checkresult2"))

    def prepare_complete(self, rid: str, hours: float | None = None) -> str:
        o = self.order(rid)
        self._need_hours(o, hours)  # 先查齐再改检查项
        if o.get("mcs_ordertype") in TRAINING_TYPES and o.get("mcs_isneedonsitetrainingnew") is None:
            raise RuntimeError(tr('D365 要先填「是否需要现场培训」才能现场完工，请办公室在 D365 检验单上选好后点「重试」'))
        n = self.pass_check_items(rid)
        return tr('{{n}} 个没填结果的检查项已写成 PASSED', n=n) if n else ""

    def missing_mileage(self, rid: str, o: dict | None = None) -> list[str]:
        """自驾去现场的检验单，D365 提交审批要出发前、到达后两张里程照（检验单表单 setRequiredAttachments：
        自驾、不是出厂 PDI、不是经销商模式时加 7、8 两类必传附件）。返回缺的那几类的名字。"""
        o = o or self.order(rid)
        if (o.get("mcs_travelmode") or SELF_DRIVING) != SELF_DRIVING or o.get("mcs_ordertype") == SHIPMENT_PDI \
                or not self.travel_needed(o):
            return []
        have = {f.get("Type") for f in self.files(rid)}
        return [name for t, name in MILEAGE_FILES.items() if t not in have]

    def files(self, rid: str) -> list[dict]:
        """单上已有的附件（同附件页的 mcs_QueryUploadFile，一页一页取）。"""
        out, page = [], 1
        while True:
            res = self.d._action("mcs_QueryUploadFile", {"EntityID": rid, "EntityName": self.ENTITY, "Page": page})
            if isinstance(res.get("Result"), str):
                res = json.loads(res["Result"])
            rows = res.get("Results") or []
            out += rows
            if not rows or len(out) >= (res.get("TotalCount") or 0):
                return out
            page += 1

    @staticmethod
    def _need_hours(o: dict, hours: float | None):
        if hours is None and o.get("mcs_systemrunningtime") is None:
            raise RuntimeError(tr('现场完工要先填当前工作小时（D365 规定工作小时 / 行驶里程 / 方量至少填一项），'
                                  'WorkPal 里没找到，请工程师在 WorkPal 加一条备注写上 Hours: 小时数'))

    def complete(self, rid: str, hours: float | None = None):
        o = self.order(rid)
        self._need_hours(o, hours)
        body = {"mcs_status": ONSITE_DONE}
        if o.get("mcs_ordertype") in PDI_TYPES and self.checks_passed(rid):  # PDI 没有 NO PASS 的检查项就勾「Check Passed」
            body["mcs_acceptancepassed"] = True
        if hours is not None:  # 工程师读的表是最新的
            body["mcs_systemrunningtime"] = hours
        if self.caller:
            body["mcs_systemuser@odata.bind"] = f"/systemusers({self.caller})"
        self._patch(f"{CO_SET}({rid})", body)

    def add_progress(self, rid: str, text: str, when: datetime, order_no: str = ""):
        # 备注记录没有时间字段（只有创建时间），实际时间写在内容前面
        self._post("mcs_inspectionordernoterecords", {
            "mcs_name": order_no, "mcs_notetype": NOTE_OTHER, "mcs_remarks": f"[{uk_local(when):%d-%m-%Y %H:%M}] {text}"[:4000],
            "mcs_inspectionorder@odata.bind": f"/{CO_SET}({rid})"})

    # ---------- 事后补：实际时间 + 工程师 ----------
    def backdate(self, rid: str, status: int, when: datetime, user_id: str, set_field: bool = True):
        field = TIME_FIELD.get(status) if set_field else None
        if field:
            self._patch(f"{CO_SET}({rid})", {field: iso(when)})
        since = iso(datetime.now(timezone.utc) - timedelta(minutes=10))
        rows = self.d.get_all(f"mcs_serviceorderstatuschangerecords?$select=mcs_serviceorderstatuschangerecordid"
                              f"&$filter={quote(f'_mcs_inspectionorder_value eq {rid} and mcs_inspectionorderstatus eq {status} and createdon ge {since}')}"
                              f"&$orderby=createdon desc&$top=1")
        if rows:
            body = {"mcs_changetime": iso(when)}
            if user_id:
                body["mcs_operator@odata.bind"] = f"/systemusers({user_id})"
            self._patch(f"mcs_serviceorderstatuschangerecords({rows[0]['mcs_serviceorderstatuschangerecordid']})", body)
        return bool(rows)
