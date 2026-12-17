"""在 D365 里替工程师推进服务订单状态（接收、出发、到达、暂停维修、恢复、现场完工），给 WorkPal 同步用。

做法照 D365 服务订单表单上的按钮（mcs_/Scripts/Service/ServiceOrder/mcs_serviceorder.js 和它打开的地图页）：
  接收      AcceptOrder：PATCH mcs_orderstatus = 70（已接收），mcs_triggeredby = "UserAccept"
  出发      NavigationPreview.html 的 handleSetOff：PATCH mcs_orderstatus = 75（已出发）+ mcs_travelmode（30 自驾；没有自己的车 40 地面交通）、起点经纬度
  到达      Navigation.html 的 handleArrived：PATCH mcs_orderstatus = 90（已到达）+ mcs_arrivaltype = 20（手动到达）、
            mcs_servicemileage（公里）、经纬度（离设备 0.5 公里内时）
  暂停维修  PauseRepair：PATCH mcs_orderstatus = 96 + mcs_repairpausereason，另建 mcs_servicepauserecord（mcs_pausetype 20、mcs_pausetime）
  恢复维修  RecoveryRepair：PATCH mcs_orderstatus = 90，暂停记录写 mcs_continuetime
  现场完工  FieldServiceCompleteDo2：调 Service_FieldServiceCompleteApi(OrderId)；之前要求当前工作小时 / 行驶里程 / 方量至少填一项
  领车      同工程师 App（三一中间件建的用车申请 mcs_servicevehicleapply：直接使用、用途服务单、审批通过、使用中）
            + 工单表单「领车」按钮（ServiceOrder.FormAction.js：Pick Vehicle 领用记录、工单填服务车、车辆改使用中）
  还车      工单表单「还车」按钮：ServiceVehicleComplete.html 调 mcs_servicevehiclecompleteapi（用车前 / 后里程），
            再 handleVehicleReturn：Return Vehicle 退还记录、车辆改空闲
这些动作由 D365 按服务器时间记节点时间、状态变更记录（mcs_serviceorderstatuschangerecord）的操作人记成当前登录的人。
接收时三一中间件还会把工单的工程师和负责人改成「接收的人」（异步，十几秒后），所以状态动作要代表工程师写
（as_user：请求头 MSCRMCallerID = 工程师的系统用户，需要登录账号有「代表其他用户操作」权限；工单负责人是工程师，他有写权限）。
WorkPal 同步是事后补写，所以写完再把工单上的节点时间改成工程师在 WorkPal 里实际操作的时间，
把刚生成的状态变更记录的操作人（mcs_operator，systemuser）改成工程师、变更时间（mcs_changetime）改成实际时间。
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from .i18n import tr
from . import net
from .browser import NeedLogin
from .d365 import D365, ENTITY_SET, FV, NODE_NAMES

ACCEPTED, DEPARTED, ARRIVED, PAUSE_REPAIR, ONSITE_DONE = 70, 75, 90, 96, 100
# 英国的维修 30、保养 80、40 类单，现场完工前「评估是否通过」（mcs_ispassed，环境安全 / 风险评估）必须勾上，
# 不然 D365 表单提示 RiskAssessmentNotPassed 不让完工（mcs_serviceorder.js；服务代理商模式 20 不查）
RISK_ORDER_TYPES = {30, 80, 40}  # 这些状态 D365 不让再加配件（同 d365.FINAL_CODES）
CANCELLED = 15
TRAVEL_SELF_DRIVE, TRAVEL_GROUND = 30, 40  # 出行方式：自驾、地面交通（中文标签「公共交通」，英文 Ground Transportation）
ARRIVAL_MANUAL = 20
PAUSE_TYPE = 20
# 节点 → 工单上记这个节点时间的字段
TIME_FIELD = {ACCEPTED: "mcs_acceptancedate", DEPARTED: "mcs_setofftime", ARRIVED: "mcs_actualarrivaldate",
              PAUSE_REPAIR: "mcs_pausetime", ONSITE_DONE: "mcs_onsitecompletiondate"}
# 服务车：车辆状态 mcs_status、用车申请的使用方式 / 用途 / 审批状态 / 单据状态、领还记录类型
VEHICLE_FREE, VEHICLE_IN_USE, VEHICLE_REPAIR = 10, 20, 30
USE_DIRECT, PURPOSE_SERVICE_ORDER = 1, 5
APPLY_APPROVED, APPLY_IN_USE, APPLY_DONE = 3, 4, 6
RECORD_PICK, RECORD_RETURN = 10, 20
HOURS_FIELDS = ("mcs_currentoperatinghours", "mcs_currentdrivingmileage", "mcs_currentoperatingvolume")

ORDER_SELECT = ("mcs_serviceorderid,mcs_ordernumber,mcs_orderstatus,mcs_ordertype,mcs_ispassed,mcs_serviceordermode,_mcs_engineer_value,_mcs_customer_value,"
                "_mcs_servicevehicleid_value,mcs_travelmode,mcs_setofftime,mcs_onsitecompletiondate,"
                "mcs_equipmentno,mcs_equipmentmodel,mcs_orderdescription,mcs_equipmentlocation,mcs_equipmentcontact1,"
                "mcs_equipmentcontacttel,mcs_appointmenttime,mcs_dispatchdate,mcs_latitude,mcs_longitude,createdon,"
                + ",".join(HOURS_FIELDS))


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FieldOps:
    """服务订单（mcs_serviceorder）。检验单（PDI、交机等）见 inspectionops.InspectionOps，接口相同、状态码不同。"""
    KIND = "so"
    ENTITY = "mcs_serviceorder"
    # 节点状态码（数值按流程先后递增，同步按大小比较进度）；PAUSE = None 表示这种单不能暂停
    ACCEPTED, DEPARTED, ARRIVED, PAUSE, ONSITE_DONE, CANCELLED = ACCEPTED, DEPARTED, ARRIVED, PAUSE_REPAIR, ONSITE_DONE, CANCELLED
    HAS_PARTS = HAS_VEHICLE = True

    def __init__(self, d365: D365):
        self.d = d365
        self.caller = ""  # 非空时写操作代表这个系统用户（见 as_user）

    @contextmanager
    def as_user(self, user_id: str):
        """这段里的写操作代表工程师（D365 记修改人 = 工程师，中间件按他处理接收等动作）。"""
        old, self.caller = self.caller, user_id or ""
        try:
            yield
        finally:
            self.caller = old

    def _hdr(self, **h) -> dict:
        if self.caller:
            h["MSCRMCallerID"] = self.caller
        return h

    def _get(self, path: str) -> dict:
        return self.d.browser.fetch_json(self.d.base, self.d._api(path))

    def _patch(self, path: str, body: dict):
        self.d.browser.fetch_json(self.d.base, self.d._api(path), method="PATCH", body=body, headers=self._hdr(**{"If-Match": "*"}))

    def _post(self, path: str, body: dict) -> dict:
        return self.d.browser.fetch_json(self.d.base, self.d._api(path), method="POST", body=body,
                                         headers=self._hdr(Prefer="return=representation"))

    # ---------- 查 ----------
    def personnel(self, names: list[str]) -> list[dict]:
        """按名字找 D365 人员（mcs_personnel），带对应的系统用户：[{id, name, user_id}]。名字两个词前后颠倒也算。"""
        out = []
        for n in names:
            words = n.split()
            flt = " and ".join(f"contains(mcs_name,'{w.replace(chr(39), chr(39) * 2)}')" for w in words)
            rows = self.d.get_all(f"mcs_personnels?$select=mcs_name,mcs_personnelid,_mcs_systemuserid_value"
                                  f"&$filter={quote('statecode eq 0 and ' + flt)}")
            for r in rows:
                clean = " ".join(r.get("mcs_name", "").replace("#", " ").split())
                if sorted(clean.lower().split()) == sorted(x.lower() for x in words):
                    out.append({"id": r["mcs_personnelid"], "name": clean, "user_id": r.get("_mcs_systemuserid_value") or ""})
                    break
        return out

    def personnel_by_id(self, pid: str) -> dict:
        """一个 D365 人员：{id, name, user_id}（手动关联时取原单工程师）。"""
        r = self._get(f"mcs_personnels({pid})?$select=mcs_name,mcs_personnelid,_mcs_systemuserid_value")
        return {"id": r.get("mcs_personnelid") or pid, "name": " ".join((r.get("mcs_name") or "").replace("#", " ").split()),
                "user_id": r.get("_mcs_systemuserid_value") or ""}

    def orders_for(self, personnel_ids: list[str], since: datetime) -> list[dict]:
        """派给这些工程师、在 since 之后派工的服务订单（不分状态，已取消的也要，用来撤 WorkPal 的单）。"""
        if not personnel_ids:
            return []
        who = " or ".join(f"_mcs_engineer_value eq {p}" for p in personnel_ids)
        flt = f"({who}) and mcs_dispatchdate ge {iso(since)}"
        return self.d.get_all(f"{ENTITY_SET}?$select={ORDER_SELECT}&$filter={quote(flt)}&$orderby=mcs_dispatchdate asc")

    def order(self, rid: str) -> dict:
        return self._get(f"{ENTITY_SET}({rid})?$select={ORDER_SELECT}")

    def cancelled_ids(self, rids: list[str]) -> set[str]:
        """这些服务订单里，D365 现在是「已取消」的。"""
        return self._cancelled(rids, ENTITY_SET, "mcs_serviceorderid", "mcs_orderstatus")

    def _cancelled(self, rids: list[str], entity_set: str, key: str, field: str) -> set[str]:
        out: set[str] = set()
        for i in range(0, len(rids), 40):
            who = " or ".join(f"{key} eq {r}" for r in rids[i:i + 40])
            out |= {r[key] for r in self.d.get_all(f"{entity_set}?$select={key}&$filter={quote(f'{field} eq {self.CANCELLED} and ({who})')}")}
        return out

    def find(self, order_no: str) -> dict | None:
        """按订单号找服务订单（手动关联用），没有返回 None。"""
        flt = "mcs_ordernumber eq '{}'".format(order_no.replace("'", "''"))
        rows = self.d.get_all(f"{ENTITY_SET}?$select={ORDER_SELECT}&$filter={quote(flt)}")
        return rows[0] if rows else None

    def account(self, aid: str) -> dict:
        return self._get(f"accounts({aid})?$select=name,mcs_sapnumber,address1_composite,address1_postalcode")

    # ---------- 状态动作 ----------
    def accept(self, rid: str):
        self._patch(f"{ENTITY_SET}({rid})", {"mcs_orderstatus": ACCEPTED, "mcs_triggeredby": "UserAccept"})

    def set_off(self, rid: str, lat=None, lng=None, mode: int | None = None):
        body = {"mcs_orderstatus": DEPARTED, "mcs_travelmode": mode or TRAVEL_SELF_DRIVE}
        if lat is not None and lng is not None:
            body.update(mcs_startlatitude=lat, mcs_startlongitude=lng)
        self._patch(f"{ENTITY_SET}({rid})", body)

    def arrive(self, rid: str, km: float | None = None, lat=None, lng=None):
        body = {"mcs_orderstatus": ARRIVED, "mcs_arrivaltype": ARRIVAL_MANUAL}
        if km is not None:
            body["mcs_servicemileage"] = round(km, 2)
        if lat is not None and lng is not None:
            body.update(mcs_latitude=lat, mcs_longitude=lng)
        self._patch(f"{ENTITY_SET}({rid})", body)

    def pause(self, rid: str, reason: int, when: datetime):
        self._patch(f"{ENTITY_SET}({rid})", {"mcs_orderstatus": PAUSE_REPAIR, "mcs_repairpausereason": reason})
        self._post("mcs_servicepauserecords", {"mcs_repairpausereason": reason, "mcs_pausetype": PAUSE_TYPE,
                                               "mcs_pausetime": iso(when),
                                               "mcs_serviceorderid@odata.bind": f"/{ENTITY_SET}({rid})"})

    def resume(self, rid: str, when: datetime):
        self._patch(f"{ENTITY_SET}({rid})", {"mcs_orderstatus": ARRIVED})
        rows = self.d.get_all(f"mcs_servicepauserecords?$select=mcs_servicepauserecordid,mcs_continuetime"
                              f"&$filter={quote(f'_mcs_serviceorderid_value eq {rid}')}&$orderby=createdon desc&$top=1")
        if rows and not rows[0].get("mcs_continuetime"):
            self._patch(f"mcs_servicepauserecords({rows[0]['mcs_servicepauserecordid']})", {"mcs_continuetime": iso(when)})

    def pass_risk_assessment(self, rid: str):
        """勾上「评估是否通过」（工程师在 WorkPal 做完 Dynamic Risk Assessment 之后）。"""
        self._patch(f"{ENTITY_SET}({rid})", {"mcs_ispassed": True})

    @staticmethod
    def risk_required(o: dict) -> bool:
        return o.get("mcs_ordertype") in RISK_ORDER_TYPES and o.get("mcs_serviceordermode") != 20 and not o.get("mcs_ispassed")

    def complete(self, rid: str, hours: float | None = None):
        o = self.order(rid)
        if not any(o.get(k) for k in HOURS_FIELDS):
            if hours is None:
                raise RuntimeError(tr('现场完工要先填当前工作小时（D365 规定工作小时 / 行驶里程 / 方量至少填一项），'
                                      'WorkPal 里没找到，请工程师在 WorkPal 加一条备注写上 Hours: 小时数'))
            self._patch(f"{ENTITY_SET}({rid})", {"mcs_currentoperatinghours": hours})
        self.d._action("Service_FieldServiceCompleteApi", {"OrderId": rid}, headers=self._hdr() or None)

    @staticmethod
    def node_name(status: int) -> str:
        return NODE_NAMES.get(status, str(status))

    def travel_needed(self, o: dict) -> bool:
        """现场完工前要先有出发、到达。"""
        return True

    def missing_mileage(self, rid: str, o: dict | None = None) -> list[str]:
        return []  # 服务订单的里程照由工程师在 D365 App 里按要求传，这里不查

    def prepare_complete(self, rid: str, hours: float | None = None) -> str:
        """现场完工前要做的（检验单：检查项默认通过）。返回给日志的说明，没有就空。"""
        return ""

    def add_progress(self, rid: str, text: str, when: datetime, order_no: str = ""):
        row = self._post("mcs_serviceorderprocessingprogresses", {"mcs_processingprogress": text[:2000], "mcs_processingtime": iso(when),
                                                                  "mcs_serviceorder@odata.bind": f"/{ENTITY_SET}({rid})"})
        try:  # 新建时 D365 会把时间改成当前时间，建好后再改成实际时间
            self._patch(f"mcs_serviceorderprocessingprogresses({row['mcs_serviceorderprocessingprogressid']})", {"mcs_processingtime": iso(when)})
        except Exception:  # noqa: BLE001 - 内容已经写进去了；报错会重试、写成两条，时间不准就算了
            pass

    def upload_file(self, rid: str, name: str, data: bytes, ftype: str) -> str:
        """给工单加一个附件，同 D365 工单的附件页（mcs_/CommonCore/Scripts/fileUpload.js）：
        mcs_InitUploadFile 拿到文件号和上传地址 → PUT 文件 → mcs_CommitUploadFile。返回 D365 的文件号。"""
        res = self.d._action("mcs_InitUploadFile", {"EntityID": rid, "EntityName": self.ENTITY, "FileName": name, "Type": ftype})
        if isinstance(res.get("Result"), str):
            res = json.loads(res["Result"])
        fid, url = res.get("ID"), res.get("FileUrl")
        if not fid or not url:
            raise RuntimeError(tr('D365 没有给出上传地址：{{r}}', r=str(res)[:200]))
        # 一次 PUT 整个文件（Azure Blob 的 Put Blob；网页按 4 MB 分块对同一地址 PUT，照片都小于 4 MB 时和这一样）
        r = net.request("D365", "PUT", url, content=data, timeout=180, headers={
            "Content-Type": "application/octet-stream", "x-ms-version": "2019-12-12", "x-ms-blob-type": "BlockBlob",
            "x-ms-date": datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")})
        net.check("D365", r)
        self.d._action("mcs_CommitUploadFile", {"ID": fid, "EntityID": rid, "EntityName": self.ENTITY})
        return fid

    # ---------- 服务车：领车 / 还车 ----------
    def vehicle_for(self, user_id: str) -> dict | None:
        """工程师的服务车：只认 D365 里车辆负责人是他的那台。没有就返回 None（不自动领车，提醒办公室），
        不借用他以前申请过的车，免得领到别人的车（比如 Charlie 借过 Lee 的车）。"""
        if not user_id:
            return None
        sel = "mcs_servicevehicleid,mcs_name,mcs_status,_mcs_dealerid_value,_mcs_country_value,_mcs_region_value"
        rows = self.d.get_all(f"mcs_servicevehicles?$select={sel}&$orderby=modifiedon desc&$filter="
                              + quote(f"statecode eq 0 and _mcs_vehiclemanager_value eq {user_id}"))
        return rows[0] if rows else None

    def vehicle_applies(self, rid: str) -> list[dict]:
        """这单已有的用车申请（工程师在 App / 网页领过车的）。"""
        return self.d.get_all("mcs_servicevehicleapplies?$select=mcs_name,mcs_orderstatus&$filter="
                              + quote(f"_mcs_serviceorder_value eq {rid} and statecode eq 0"))

    def create_vehicle_apply(self, rid: str, o: dict, veh: dict, user_id: str, when: datetime) -> tuple[str, str]:
        """领车第一步：建用车申请（同 App：直接使用、服务单、审批通过、使用中，开始时间 = 出发时间）。返回（id, 单号）。"""
        vid = veh["mcs_servicevehicleid"]
        body = {"mcs_vehicleusagemode": USE_DIRECT, "mcs_vehiclepurpose": PURPOSE_SERVICE_ORDER,
                "mcs_approvalstatus": APPLY_APPROVED, "mcs_orderstatus": APPLY_IN_USE, "mcs_actualstarttime": iso(when),
                "mcs_serviceorder@odata.bind": f"/{ENTITY_SET}({rid})", "mcs_servicevehicleid@odata.bind": f"/mcs_servicevehicles({vid})"}
        if user_id:
            body["mcs_vehicleuser@odata.bind"] = f"/systemusers({user_id})"
        if o.get("_mcs_customer_value"):
            body["mcs_accountid@odata.bind"] = f"/accounts({o['_mcs_customer_value']})"
        for field, es in (("mcs_dealerid", "mcs_agents"), ("mcs_country", "mcs_countries"), ("mcs_region", "mcs_regions")):
            if veh.get(f"_{field}_value"):
                body[f"{field}@odata.bind"] = f"/{es}({veh[f'_{field}_value']})"
        try:  # 负责人也记成工程师（同 App）；没权限改负责人就算了
            ap = self._post("mcs_servicevehicleapplies", {**body, "ownerid@odata.bind": f"/systemusers({user_id})"} if user_id else body)
        except NeedLogin:
            raise
        except Exception:  # noqa: BLE001
            ap = self._post("mcs_servicevehicleapplies", body)
        return ap["mcs_servicevehicleapplyid"], ap.get("mcs_name") or ""

    def pick_vehicle(self, rid: str, aid: str, vid: str, vname: str, personnel_id: str, when: datetime):
        """领车第二步，同工单「领车」按钮：Pick Vehicle 领用记录，工单填上服务车，车辆改成使用中。"""
        self._usage_record(rid, aid, vid, RECORD_PICK, f"Pick Vehicle [{vname}]", personnel_id, when)
        self._patch(f"{ENTITY_SET}({rid})", {"mcs_servicevehicleid@odata.bind": f"/mcs_servicevehicles({vid})"})
        self._patch(f"mcs_servicevehicles({vid})", {"mcs_status": VEHICLE_IN_USE, "mcs_serviceorder@odata.bind": f"/{ENTITY_SET}({rid})"})

    def return_vehicle_api(self, rid: str, before: float, after: float):
        """还车第一步，同工单「还车」按钮的弹窗（ServiceVehicleComplete.html）：填用车前 / 后里程，调 mcs_servicevehiclecompleteapi。"""
        def num(x: float) -> str:
            return format(round(float(x or 0), 2), "g")
        self.d._action("mcs_servicevehiclecompleteapi", {"Data": json.dumps(
            {"EntityName": "mcs_serviceorder", "EntityId": rid, "Beforemileage": num(before), "Aftermileage": num(after)})})

    def finish_return(self, rid: str, aid: str, vid: str, vname: str, personnel_id: str, before: float, after: float, when: datetime):
        """还车第二步，补上 D365 没自动做的（同 handleVehicleReturn）：用车申请已完成、结束时间 = 完工时间，
        Return Vehicle 退还记录（已有就只改时间），车辆还是使用中的改回空闲。"""
        self._patch(f"mcs_servicevehicleapplies({aid})", {"mcs_orderstatus": APPLY_DONE, "mcs_actualendtime": iso(when),
                                                         "mcs_beforemileage": float(before or 0), "mcs_aftermileage": float(after or 0)})
        rec = self.d.get_all("mcs_serviceordervehicleusagerecords?$select=mcs_serviceordervehicleusagerecordid&$top=1&$filter="
                             + quote(f"_mcs_servicevehicleapply_value eq {aid} and mcs_recordtype eq {RECORD_RETURN}"))
        if rec:
            self._patch(f"mcs_serviceordervehicleusagerecords({rec[0]['mcs_serviceordervehicleusagerecordid']})",
                        {"mcs_recordingtime": iso(when)})
        else:
            self._usage_record(rid, aid, vid, RECORD_RETURN, f"Return Vehicle [{vname}]", personnel_id, when)
        veh = self._get(f"mcs_servicevehicles({vid})?$select=mcs_status")
        if veh.get("mcs_status") == VEHICLE_IN_USE:
            self._patch(f"mcs_servicevehicles({vid})", {"mcs_status": VEHICLE_FREE})

    def _usage_record(self, rid: str, aid: str, vid: str, kind: int, name: str, personnel_id: str, when: datetime):
        body = {"mcs_name": name, "mcs_recordtype": kind, "mcs_recordingtime": iso(when),
                "mcs_servicevehicle@odata.bind": f"/mcs_servicevehicles({vid})",
                "mcs_serviceorder@odata.bind": f"/{ENTITY_SET}({rid})",
                "mcs_servicevehicleapply@odata.bind": f"/mcs_servicevehicleapplies({aid})"}
        if personnel_id:
            body["mcs_engineer@odata.bind"] = f"/mcs_personnels({personnel_id})"
        self._post("mcs_serviceordervehicleusagerecords", body)

    # ---------- 配件 ----------
    def set_consumption(self, sp_id: str, qty: float):
        """服务配件的消耗数量（同工作台：0 ≤ 消耗 ≤ 确认数量，提交审批 / 服务完工后不能改）。"""
        return self.d.set_consumption(sp_id, qty)

    def parts_and_borrows(self, rid: str) -> tuple[list[dict], dict[str, dict]]:
        """这单的服务配件和借料单（id → 借料单）。"""
        return self.d.parts_for([rid]), {m["id"]: m for m in self.d.materials_for([rid])}

    # ---------- 事后补：实际时间 + 工程师 ----------
    def backdate(self, rid: str, status: int, when: datetime, user_id: str, set_field: bool = True):
        """把工单上这个节点的时间改成实际时间；最近生成的这一状态的变更记录，操作人改成工程师、变更时间改成实际时间。
        set_field=False 只改变更记录（恢复维修也是回到「已到达」，不能把第一次到达的时间改掉）。
        D365 的插件 / 中间件有时过几秒才生成记录，这里只找最近 10 分钟内的。"""
        field = TIME_FIELD.get(status) if set_field else None
        if field:
            self._patch(f"{ENTITY_SET}({rid})", {field: iso(when)})
        since = iso(datetime.now(timezone.utc) - timedelta(minutes=10))
        rows = self.d.get_all(f"mcs_serviceorderstatuschangerecords?$select=mcs_serviceorderstatuschangerecordid"
                              f"&$filter={quote(f'_mcs_serviceorder_value eq {rid} and mcs_orderstatus eq {status} and createdon ge {since}')}"
                              f"&$orderby=createdon desc&$top=1")
        if rows:
            body = {"mcs_changetime": iso(when)}
            if user_id:
                body["mcs_operator@odata.bind"] = f"/systemusers({user_id})"
            self._patch(f"mcs_serviceorderstatuschangerecords({rows[0]['mcs_serviceorderstatuschangerecordid']})", body)
        return bool(rows)

    @staticmethod
    def status_name(o: dict) -> str:
        return str(o.get("mcs_orderstatus" + FV) or o.get("mcs_orderstatus") or "")
