"""D365 服务订单（实体 mcs_serviceorder）查询与字段映射。

字段来自 sany.crm4.dynamics.com 的实体元数据：
  mcs_ordernumber 订单号 · mcs_referencenumber 外部系统工单号（Udesk 的 SVC-xxxxx）
  mcs_ordersource 订单来源（60 = Udesk）· mcs_orderstatus 订单状态 · _mcs_engineer_value 工程师
"""
from __future__ import annotations

import base64
import json
import re
import time
from datetime import datetime, timezone
from urllib.parse import quote

from . import net
from .i18n import join, tr
from .browser import Browser, NeedLogin

FV = "@OData.Community.Display.V1.FormattedValue"
ENTITY_SET = "mcs_serviceorders"
SIS_SOURCE_FILTER = "mcs_source eq 'sis'"

SELECT = [
    "mcs_serviceorderid", "mcs_ordernumber", "mcs_referencenumber", "mcs_ordersource",
    "mcs_orderstatus", "mcs_ordertype", "createdon", "modifiedon", "mcs_customerordertime",
    "_mcs_customer_value", "mcs_equipmentno", "mcs_equipmentmodel", "mcs_orderdescription",
    "_mcs_engineer_value", "mcs_appointmenttime", "mcs_dispatchdate", "mcs_setofftime",
    "mcs_actualarrivaldate", "mcs_onsitecompletiondate", "mcs_estimatedarrivaldate",
    "mcs_equipmentlocation", "mcs_equipmentcontact1", "mcs_equipmentcontacttel",
    "_mcs_networkid_value", "mcs_warrantystatus", "mcs_faultlevel",
]

# 查工单：机台号 / 服务订单号 / Udesk 工单号
SEARCH_FIELDS = ("mcs_equipmentno", "mcs_ordernumber", "mcs_referencenumber")
SEARCH_MIN_PARTIAL = 4  # 少于这么多字符不按包含查
SEARCH_LIMIT = 200

# mcs_orderstatus 选项值 → 本地「订单清单」状态
STATUS_LOCAL = {10: "待处理", 15: "已取消"}
STATUS_LOCAL.update({v: "已完成" for v in (100, 105, 110, 130, 140)})
FINAL_CODES = {15, 100, 105, 110, 130, 140}


def local_status(code) -> str:
    if code is None:
        return ""
    return STATUS_LOCAL.get(int(code), "处理中")


def to_local(ts: str | None) -> str:
    """D365 返回 UTC 时间（...Z），转成本机时区 'YYYY-MM-DD HH:MM'。"""
    if not ts:
        return ""
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return ts


# 工单状态（mcs_orderstatus）→ 节点名称（界面按语言翻译）
NODE_NAMES = {10: "已创建", 15: "已取消", 20: "已派工", 70: "已接收", 73: "暂停出发", 75: "已出发", 80: "到达仓库",
              85: "离开仓库", 90: "已到达", 95: "开始维修", 96: "暂停维修", 100: "现场完工", 105: "提交审批",
              110: "服务完工", 130: "远程完工", 140: "异常完工", 150: "逾期暂停服务", 160: "逾期让步申请"}
TRAVEL_START, ARRIVED, REPAIR_START = 75, 90, 95
# 借料单变更
MATERIAL_APPROVED = 30           # 借料单「已批准」才能变更
CHANGE_SUBMITTED = 20            # 变更订单状态：10 创建、20 提交、30 已完成、40 已取消、50 已作废
CHANGE_DELETE = 2                # 变更明细「变更类型」：1 调减、2 删除
# 新建变更单时从借料单抄的字段（同借料单「变更」按钮带到新表单的字段）
CHANGE_COPY_FIELDS = ["mcs_type", "mcs_reasonforapplication", "mcs_approvaltime", "mcs_orderreason", "mcs_shipmentstatus",
                      "mcs_materialdocnumber", "mcs_deliverymanagerno", "mcs_supplycategory", "mcs_whethertoinventorysufficient",
                      "mcs_outboundmethod", "mcs_extenddeliverydtatus", "mcs_daysdelayed", "mcs_freeordercreatedsuccessfully",
                      "mcs_estimatedreturntime", "mcs_whethertogenerateatransferorder", "mcs_supplymethod", "mcs_returnmaterialstatus",
                      "mcs_changereason", "mcs_sapnumber", "mcs_issendedscm", "mcs_iscreatedguaranteeorder", "mcs_issendnotice"]
CHANGE_COPY_LOOKUPS = {"mcs_seller": "accounts", "mcs_customer": "accounts", "mcs_factory": "mcs_factories",
                       "mcs_warehouse": "mcs_warehouses", "mcs_region": "mcs_regions", "mcs_serviceorderid": "mcs_serviceorders",
                       "mcs_fullmaintenanceorderid": "mcs_fullmaintenanceorders", "mcs_claimbu": "mcs_bus", "mcs_buid": "mcs_bus",
                       "mcs_costcenter": "mcs_factorycostcenters", "mcs_countryid": "mcs_countries", "mcs_partorder": "mcs_spmorders",
                       "mcs_accessteam": "teams"}
TRAVEL_STOP = {73, 90}                   # 路途到这些节点为止
WORK_STOP = {15, 73, 75, 96, 100, 130, 140}  # 现场工作到这些节点为止（暂停维修、再出发、现场完工等）


def _parse_ts(ts: str | None):
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")) if ts else None
    except ValueError:
        return None


def node_hours(events: list[tuple[int, datetime | None]]) -> dict:
    """按节点算小时数（保留两位，同 App 到达时自动加的路途费）：
    路途 = 每次 已出发 → 已到达（或暂停出发）之和；现场 = 每次 已到达 → 暂停维修 / 现场完工 / 再次出发 之和。
    还没结束的一段（如已到达还没完工）不算，open 标出来。"""
    travel = work = 0.0
    t0 = w0 = None
    trips = 0
    for code, t in events:
        if t is None:
            continue
        if code == TRAVEL_START and t0 is None:
            t0 = t
        if code in WORK_STOP and w0 is not None:
            work += (t - w0).total_seconds()
            w0 = None
        if code in TRAVEL_STOP and t0 is not None:
            travel += (t - t0).total_seconds()
            t0 = None
            trips += code == ARRIVED
        if code in (ARRIVED, REPAIR_START) and w0 is None:
            w0 = t
    return {"travel_hours": round(travel / 3600, 2), "work_hours": round(work / 3600, 2), "trips": trips,
            "open": "travel" if t0 else ("work" if w0 else "")}


def _q(v: str) -> str:
    return v.replace("'", "''")



# 电子工单（服务订单表单「服务完工」标签页里的 docviewer.html，ActionName = ServiceOrderTemplate）：
#   POST /api/data/v9.1/ms_GenerateFileTemplateData {EntityID, EntityName, ActionName}
#     → File：{"FileName", "Url" 模板 Word（mcs_servicetemplates 的 mcs_wordattachment）}，Data：要填进模板的字段 + ImageData 现场照片
#   照片三张一行；模板用 docxtemplater 填，照片用它的图片模块。脚本库直接用 D365 网页自己的（同一版本），生成的文件和网页上下载的一样
WORD_JS = """
async ([id]) => {
  const LIB = '/WebResources/mcs_/CommonCore/Scripts/';
  const load = src => new Promise((ok, bad) => { const s = document.createElement('script'); s.src = src; s.onload = ok;
    s.onerror = () => bad(new Error('加载 D365 脚本失败：' + src)); document.head.appendChild(s); });
  try {
    if (!window.PizZip || !window.docxtemplater || !window.ImageModule)
      for (const f of ['docxtemplater.js', 'pizzip.js', 'imagemodule.js']) await load(LIB + f);
    const r = await fetch('/api/data/v9.1/ms_GenerateFileTemplateData', {method: 'POST', credentials: 'include',
      headers: {'Content-Type': 'application/json; charset=utf-8', Accept: 'application/json', 'OData-Version': '4.0', 'OData-MaxVersion': '4.0'},
      body: JSON.stringify({EntityID: id, EntityName: 'mcs_serviceorder', ActionName: 'ServiceOrderTemplate'})});
    if (r.status === 401) return {status: 401};
    const j = await r.json().catch(() => ({}));
    if (!r.ok) return {error: 'D365 生成电子工单失败', detail: String((j.error && j.error.message) || r.status)};
    if (!j.File) return {error: 'D365 里这单没有电子工单模板（服务完工标签页的「文件模板」）'};
    const file = JSON.parse(j.File), data = JSON.parse(j.Data || '{}');
    const MIME = {jpg: 'image/jpg', jpeg: 'image/jpg', png: 'image/png', gif: 'image/gif', bmp: 'image/bmp'};
    const dataUrl = blob => new Promise(ok => { const fr = new FileReader(); fr.onloadend = () => ok(fr.result); fr.readAsDataURL(blob); });
    const img = data.ImageData ? JSON.parse(data.ImageData) : null, list = (img && img.Results) || [];
    for (const it of list) it.ImageBase64 = await dataUrl(await (await fetch(it.ImageUrl)).blob());
    const rows = [];
    for (let i = 0; i < list.length; i += 3) {
      const line = {};
      for (let k = 0; k < 3; k++) {
        const it = list[i + k], ext = it ? String(it.Name || '').split('.').pop().toLowerCase() : '';
        line['imgName_' + k] = it ? it.Name : '';
        line['imgBase64_' + k] = it ? it.ImageBase64.replace(/^data:.*?;base64,/, 'data:' + (MIME[ext] || 'image/png') + ';base64,') : '';
        line['imgCreateTime_' + k] = it ? new Date(Date.parse(it.CreateTime + 'Z')).toLocaleString() : '';
      }
      rows.push(line);
    }
    data.ImageData = rows;
    const tpl = await fetch(file.Url, {credentials: 'include'});
    if (!tpl.ok) return {error: '下载电子工单模板失败', detail: 'HTTP ' + tpl.status};
    const doc = new window.docxtemplater();
    doc.loadZip(new PizZip(await tpl.arrayBuffer()));
    doc.linebreaks = true;
    const toBuf = d => {
      const m = /^data:image\\/(png|jpg|gif|bmp|svg|svg\\+xml);base64,/;
      if (!m.test(d)) return false;
      const bs = atob(d.replace(m, '')), u = new Uint8Array(bs.length);
      for (let i = 0; i < bs.length; i++) u[i] = bs.charCodeAt(i);
      return u.buffer;
    };
    doc.attachModule(new ImageModule({getImage: tag => toBuf(tag), getSize: () => [100, 100]}));
    doc.render(data);
    const out = doc.getZip().generate({type: 'blob', mimeType: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'});
    return {name: String(file.FileName || id + '.docx').toLowerCase(), b64: (await dataUrl(out)).split(',')[1]};
  } catch (e) {
    return {error: '生成电子工单出错', detail: String(e && e.message || e)};
  }
}
"""

class D365:
    def __init__(self, browser: Browser, get_settings):
        self.browser = browser
        self.get_settings = get_settings

    @property
    def base(self) -> str:
        url = (self.get_settings().get("d365_url") or "").strip().rstrip("/")
        if not url:
            raise RuntimeError(tr('请先在「设置」里填写 D365 网址'))
        return url

    def _api(self, path: str) -> str:
        return f"{self.base}/api/data/{self.get_settings().get('d365_api_version', 'v9.2')}/{path}"

    def get_all(self, path: str, limit: int = 5000) -> list[dict]:
        url, rows = self._api(path), []
        while url and len(rows) < limit:
            data = self.browser.fetch_json(self.base, url)
            rows.extend(data.get("value", []))
            url = data.get("@odata.nextLink")
        return rows

    def whoami(self) -> dict:
        return self.browser.fetch_json(self.base, self._api("WhoAmI"))

    def login(self):
        appid = self.get_settings().get("d365_appid") or ""
        self.browser.interactive_login(self.base, f"{self.base}/main.aspx" + (f"?appid={appid}" if appid else ""))

    def service_order_word(self, rid: str) -> tuple[str, bytes]:
        """服务订单「服务完工」标签页的「电子工单」Word：和 D365 页面上点「下载 Word」生成的一样。返回 (文件名, 内容)。"""
        r = self.browser.eval_d365(self.base, WORD_JS, [rid.strip("{}").lower()], timeout=240)
        if r.get("error"):  # 脚本里的错误是固定的中文原文（可翻译）+ 细节
            raise RuntimeError(tr(r["error"]) + (f": {r['detail']}" if r.get("detail") else ""))
        return r["name"], base64.b64decode(r["b64"])

    def record_url(self, rid: str, entity: str = "mcs_serviceorder") -> str:
        appid = self.get_settings().get("d365_appid") or ""
        q = f"appid={appid}&" if appid else ""
        return f"{self.base}/main.aspx?{q}pagetype=entityrecord&etn={entity}&id={rid}"

    # ---------- 配件（只读）：服务配件 + 领料/借料/归还单 ----------
    def _by_orders(self, entity_set: str, select: list[str], lookup: str, order_ids: list[str]) -> list[dict]:
        out = []
        for i in range(0, len(order_ids), 15):
            flt = " or ".join(f"{lookup} eq {x}" for x in order_ids[i:i + 15])
            out += self.get_all(f"{entity_set}?$select={','.join(select)}&$filter={quote(flt)}")
        return out

    def parts_for(self, order_ids: list[str]) -> list[dict]:
        return [normalize_part(r) for r in self._by_orders("mcs_serviceparts", PART_SELECT, "_mcs_serviceorder_value", order_ids)]

    def set_consumption(self, part_id: str, qty: float) -> dict:
        """改服务配件的消耗数量。D365 的插件会据此重算剩余数量和金额（剩余 = 确认数量 − 消耗数量）。
        规则同 D365 表单：0 ≤ 消耗 ≤ 确认数量；另外已核销 / 已在归还单上 / 工单已取消或已完工审批的不能改。"""
        sel = ("mcs_partfullname,mcs_confirmquantity,mcs_consumptionquantity,mcs_remainingquantity,"
               "_mcs_partswriteoffdocid_value,_mcs_retunorderid_value,_mcs_serviceorder_value")
        p = self.browser.fetch_json(self.base, self._api(f"mcs_serviceparts({part_id})?$select={sel}"))
        name = p.get("mcs_partfullname") or "配件"
        confirm = float(p.get("mcs_confirmquantity") or 0)
        if qty < 0 or qty > confirm:
            raise RuntimeError(tr('{{name}} 的消耗数量只能在 0 到确认数量 {{confirm}} 之间', name=name, confirm=format(confirm, 'g')))
        if p.get("_mcs_partswriteoffdocid_value"):
            raise RuntimeError(tr('{{name}} 已核销（{{get}}），不能再改消耗', name=name, get=p.get('_mcs_partswriteoffdocid_value' + FV) or '核销单'))
        if p.get("_mcs_retunorderid_value"):
            raise RuntimeError(tr('{{name}} 已在归还单 {{get}} 上，不能再改消耗', name=name, get=p.get('_mcs_retunorderid_value' + FV) or ''))
        so_id = p.get("_mcs_serviceorder_value")
        so = self.browser.fetch_json(self.base, self._api(f"{ENTITY_SET}({so_id})?$select=mcs_orderstatus,mcs_ordernumber"))
        if so.get("mcs_orderstatus") in CONSUMPTION_LOCKED:
            raise RuntimeError(tr('工单 {{get}} 当前状态为「{{get2}}」，不能再改配件消耗', get=so.get('mcs_ordernumber'), get2=so.get('mcs_orderstatus' + FV)))
        old = float(p.get("mcs_consumptionquantity") or 0)
        self.browser.fetch_json(self.base, self._api(f"mcs_serviceparts({part_id})"), method="PATCH",
                                body={"mcs_consumptionquantity": qty}, headers={"If-Match": "*"})
        return {"order_d365_id": so_id, "name": name, "old": old, "new": qty, "confirm": confirm}

    # ---------- 加配件 / 申请借料 / 提交审批 ----------
    # 规则照 D365：工单表单 mcs_serviceorder.js 的「申请备件」（ApplyForParts + ApplyForPartsEnableRule +
    # WriteOffInspection），借料单表单 mcs_repairmaterialorder.js 的「提交审批」（SubmitApproval）
    def search_parts(self, keyword: str) -> list[dict]:
        """按物料号（开头匹配）或英文名称（包含）查 D365 物料主数据 mcs_part。"""
        kw = _q(keyword.strip())
        if len(kw) < 2:
            return []
        by_no = any(c.isdigit() for c in kw) and " " not in kw
        flt = f"startswith(mcs_name,'{kw}')" if by_no else f"contains(mcs_partname,'{kw}')"
        rows = self.browser.fetch_json(self.base, self._api(
            f"mcs_parts?$select=mcs_partid,mcs_name,mcs_partname,mcs_deleteflag"
            f"&$filter={quote(flt + ' and statecode eq 0')}&$top=30&$orderby=mcs_name")).get("value", [])
        return [{"id": r["mcs_partid"], "no": r.get("mcs_name") or "", "name": r.get("mcs_partname") or ""}
                for r in rows if not r.get("mcs_deleteflag")]

    def find_parts(self, nos: list[str]) -> dict[str, dict]:
        """批量按完整物料号查物料主数据：{物料号（大写）: {id, no, name}}，D365 里没有（或已删除）的不返回。"""
        out: dict[str, dict] = {}
        nos = list(dict.fromkeys(n.strip() for n in nos if n and n.strip()))
        for i in range(0, len(nos), 25):  # 一次查 25 个，免得网址太长
            flt = " or ".join(f"mcs_name eq '{_q(n)}'" for n in nos[i:i + 25])
            rows = self.browser.fetch_json(self.base, self._api(
                f"mcs_parts?$select=mcs_partid,mcs_name,mcs_partname,mcs_deleteflag&$filter={quote(f'({flt}) and statecode eq 0')}")).get("value", [])
            for r in rows:
                if not r.get("mcs_deleteflag") and r.get("mcs_name"):
                    out[r["mcs_name"].upper()] = {"id": r["mcs_partid"], "no": r["mcs_name"], "name": r.get("mcs_partname") or ""}
        return out

    def part_names(self, nos: list[str]) -> dict[str, str]:
        """批量按完整物料号查名称（批量查库存/图片用）：{物料号（大写）: 名称}，D365 里没有的不返回。"""
        return {k: v["name"] for k, v in self.find_parts(nos).items()}

    def part_prices(self, part_no: str) -> dict:
        """配件销售价格，同 D365「Price Inquiry」页面（QueryPartPrice.html → mcs_QueryPartPriceListApi，只读）：
        销售组织默认英国 2O00、币种 GBP，价格类型 All Price（页面分三次查 type 1 价格类型价、2 渠道价、3 客户组价）。
        物料号要完整，不支持模糊查。"""
        no = (part_no or "").strip().upper()
        if not no:
            return {"part_no": "", "rows": []}
        st = self.get_settings()
        org = st.get("d365_price_salesorg") or PRICE_SALES_ORG
        cur = st.get("d365_price_currency") or PRICE_CURRENCY
        if not getattr(self, "_uid", None):
            self._uid = self.whoami().get("UserId") or ""
        today, rows = datetime.now().strftime("%Y-%m-%d"), []
        for kind in PRICE_KINDS:
            q = {"PartCode": no, "country": "", "salesorg": org, "currency": cur, "page": 1, "type": kind,
                 "lastguid": "", "userid": self._uid.upper(), "customercode": ""}
            res = self._action("mcs_QueryPartPriceListApi", {"data": json.dumps(q)})
            if res.get("Result") is False:
                raise RuntimeError(res.get("Description") or tr('D365 查价格失败'))
            for r in res.get("Data") or []:
                if (r.get("partcode") or "").upper() != no:
                    continue
                start, end = (r.get("startdate") or "")[:10], (r.get("enddate") or "")[:10]
                group = str(r.get("customergroup") or "")
                rows.append({"kind": kind, "price": r.get("price"), "currency": cur, "unit": r.get("unit") or "",
                             "per": r.get("pricequantity") or 1, "group": "" if group in ("", "-1") else group,
                             "common": group == "-1", "channel": r.get("channel") or "",
                             "tag": r.get("Tagpricetype") or "", "org": r.get("saleorg") or "",
                             "start": start, "end": "" if end.startswith("9999") else end,
                             "valid": (not start or start <= today) and (not end or end >= today),
                             "name": r.get("partdec") or "", "name_cn": r.get("partdeccn") or ""})
        rows.sort(key=lambda x: (not x["valid"], -x["kind"], not x["common"], x["price"] or 0))
        return {"part_no": no, "rows": rows, "currency": cur, "checked": time.strftime("%H:%M")}

    def _order_live(self, rid: str) -> dict:
        sel = ("mcs_ordernumber,mcs_orderstatus,mcs_ordertype,mcs_existfault,mcs_serviceordermode,mcs_offlineoperation,"
               "_mcs_dealerid_value,mcs_fullmaintenance,_mcs_fullmaintenancecontractid_value,_mcs_country_value,"
               "_mcs_region_value,mcs_receiver,mcs_receiverphone,mcs_receiveraddress,mcs_faultlevel,mcs_faultpriority,"
               "mcs_faultconfirmationtime")
        return self.browser.fetch_json(self.base, self._api(f"{ENTITY_SET}({rid})?$select={sel}"))

    def add_parts(self, rid: str, items: list[dict]) -> dict:
        """给工单新增服务配件（同 D365 快速创建表单：配件、数量、所属工单），items = [{part: {id, no, name}, qty}]。
        行号、确认数量、价格等由 D365 插件生成。逐条新增，某条失败不影响其它条，返回 {added, failed}。"""
        if not items:
            raise RuntimeError(tr('还没选配件'))
        for it in items:
            if not it.get("qty") or it["qty"] <= 0:
                raise RuntimeError(tr('{{it}} 的数量要大于 0', it=it['part'].get('no')))
        o = self._order_live(rid)
        if o.get("mcs_orderstatus") in FINAL_CODES:
            raise RuntimeError(tr('工单 {{get}} 当前状态为「{{get2}}」，不能再加配件', get=o.get('mcs_ordernumber'), get2=o.get('mcs_orderstatus' + FV)))
        added, failed = [], []
        for it in items:
            part = it["part"]
            body = {"mcs_serviceorder@odata.bind": f"/{ENTITY_SET}({rid})", "mcs_part@odata.bind": f"/mcs_parts({part['id']})",
                    "mcs_quantity": it["qty"], "mcs_dealerstock": False}
            if part.get("name"):
                body["mcs_partfullname"] = part["name"]
            try:
                r = self.browser.fetch_json(self.base, self._api("mcs_serviceparts?$select=mcs_servicepartid,mcs_name"),
                                            method="POST", body=body, headers={"Prefer": "return=representation"})
            except NeedLogin:
                raise
            except Exception as e:  # noqa: BLE001 - 记下来，接着加其它的
                failed.append({**part, "qty": it["qty"], "error": str(e)})
                continue
            added.append({**part, "qty": it["qty"], "line": r.get("mcs_name") or ""})
        return {"added": added, "failed": failed}

    # ---------- 附件：同工单「附件」页 ----------
    def upload_files(self, rid: str, entity: str = "mcs_serviceorder") -> list[dict]:
        """单上的附件，原样返回 D365 的行（同附件页的 mcs_QueryUploadFile，一页一页取）：
        {ID, Name, Type 附件类型代码, UserName 上传人, CreateTime（UTC，不带 Z）, FileUrl, FileSize}。
        FileUrl 是 Azure Blob 的只读临时地址（几个小时后过期），每次打开详情重新取。"""
        out, page = [], 1
        while True:
            res = self._action("mcs_QueryUploadFile", {"EntityID": rid, "EntityName": entity, "Page": page})
            if isinstance(res.get("Result"), str):
                res = json.loads(res["Result"])
            rows = res.get("Results") or []
            out += rows
            if not rows or len(out) >= (res.get("TotalCount") or 0) or page >= 50:
                return out
            page += 1

    def upload_file(self, rid: str, name: str, data: bytes, ftype: str, entity: str = "mcs_serviceorder") -> str:
        """给单子加一个附件，同 D365 工单的附件页（mcs_/CommonCore/Scripts/fileUpload.js）：
        mcs_InitUploadFile 拿到文件号和上传地址 → PUT 文件 → mcs_CommitUploadFile。返回 D365 的文件号。"""
        res = self._action("mcs_InitUploadFile", {"EntityID": rid, "EntityName": entity, "FileName": name, "Type": ftype})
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
        self._action("mcs_CommitUploadFile", {"ID": fid, "EntityID": rid, "EntityName": entity})
        return fid

    def add_photo(self, rid: str, name: str, data: bytes, code: str) -> str:
        """工单详情里拖进来的一张照片 → D365 附件。能不能传、能选哪些类型同改分类（file_rules）；
        文件名用类型的标准英文名（电子工单上印的名字），没有标准名的类型用原文件名。返回 D365 的文件号。"""
        ext = next((e for sig, e in IMAGE_SIGNATURES if data.startswith(sig)), "")
        if not ext:
            raise RuntimeError(tr('「{{name}}」不是能上传的照片（支持 JPG、PNG）', name=name))
        if len(data) > MAX_PHOTO_BYTES:
            raise RuntimeError(tr('「{{name}}」太大了，单张照片不能超过 {{n}} MB', name=name, n=MAX_PHOTO_BYTES >> 20))
        self._check_file_rules(rid, code)
        stem = re.sub(r'[\\/:*?"<>|\s]+', "_", name.rsplit(".", 1)[0]).strip("_")[:100]
        return self.upload_file(rid, f"{FILE_TYPE_EN.get(code) or stem or 'photo'}.{ext}", data, code)

    def order_files(self, rid: str) -> list[dict]:
        """工单详情用的附件清单：照片（按扩展名判断）和其他文件，按上传时间先后（time 是本机时间）。"""
        out = []
        for f in sorted(self.upload_files(rid), key=lambda f: f.get("CreateTime") or ""):
            name = f.get("Name") or ""
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            utc = f.get("CreateTime") or ""
            out.append({"id": f.get("ID") or "", "name": name, "type": f.get("Type") or "", "user": f.get("UserName") or "",
                        "time": to_local(utc if not utc or utc.endswith("Z") else utc + "Z"),  # D365 给的是 UTC，不带 Z
                        "size": f.get("FileSize") or "", "url": f.get("FileUrl") or "", "image": ext in IMAGE_EXTS})
        return out

    def file_rules(self, rid: str) -> dict:
        """这单的附件能不能改类型、能改成哪些：{editable, types, no, status}。同 D365 附件页：服务完工后整页只读；
        可选类型按工单来（维修单多故障近 / 远照，自驾的多出发前 / 到达后里程照），选别的类型附件页上会看不到这张照片。"""
        o = self.browser.fetch_json(self.base, self._api(
            f"{ENTITY_SET}({rid})?$select=mcs_ordernumber,mcs_orderstatus,mcs_ordertype,mcs_travelmode"))
        st = o.get("mcs_orderstatus") or 0
        types = set(FILE_TYPES_ALWAYS)
        if o.get("mcs_ordertype") == ORDER_TYPE_REPAIR:
            types |= {"004", "005"}
        if o.get("mcs_travelmode") == TRAVEL_SELF_DRIVING:
            types |= {"007", "008"}
        return {"editable": st != 15 and st <= 100, "types": sorted(types), "no": o.get("mcs_ordernumber") or "",
                "status": o.get("mcs_orderstatus" + FV) or str(st)}

    def _check_file_rules(self, rid: str, code: str):
        rules = self.file_rules(rid)
        if not rules["editable"]:
            raise RuntimeError(tr('工单 {{no}} 当前状态为「{{s}}」，D365 不允许再改附件', no=rules["no"], s=rules["status"]))
        if code not in rules["types"]:
            raise RuntimeError(tr('这张工单在 D365 里不能选这个附件类型'))

    def set_file_type(self, rid: str, ids: list[str], code: str) -> int:
        """把几张照片改成另一种附件类型，同 D365 附件页的「文件类型」下拉（mcs_UpdateUploadFileType）：
        IDs 是文件号的 JSON 数组，FileName 是类型的标准英文名 + 原扩展名（D365 改类型时会一起改文件名，电子工单上印的就是它）。
        不知道标准英文名的类型保留原文件名。改完重新读一遍核对，返回改了几张。"""
        self._check_file_rules(rid, code)
        have = {f["ID"]: f for f in self.upload_files(rid) if f.get("ID")}
        if not ids or any(i not in have for i in ids):
            raise RuntimeError(tr('选中的照片在 D365 里已经没有了，请刷新后重新选'))
        todo = [i for i in dict.fromkeys(ids) if have[i].get("Type") != code]
        for i in todo:  # 扩展名可能不同，逐张改
            name = have[i].get("Name") or ""
            if code in FILE_TYPE_EN:
                name = FILE_TYPE_EN[code] + ("." + name.rsplit(".", 1)[-1] if "." in name else "")
            self._action("mcs_UpdateUploadFileType", {"IDs": json.dumps([i]), "EntityID": rid, "EntityName": "mcs_serviceorder",
                                                      "Type": code, "FileName": name})
        if todo:
            now = {f.get("ID"): f.get("Type") for f in self.upload_files(rid)}
            bad = [i for i in todo if now.get(i) != code]
            if bad:
                raise RuntimeError(tr('D365 没有改成功：{{n}} 张照片还是原来的分类', n=len(bad)))
        return len(todo)

    # ---------- 服务项目 → 其他费用（mcs_serviceotherfee：工时费、路途时间费、里程费、运输费等） ----------
    # 同 D365 工单「服务项目」标签页的「其他费用」子表：选费用类型、填数量，行号、单价、金额由 D365 插件
    # （ServiceOtherFeePreCreateOrUpdatePlugin）按价格表算。能加的状态同子表「新建」按钮（hidebuttonforservice.js 的
    # NewButtonEnableRule）：已派工之后、现场完工及以前
    def other_fees(self, rid: str) -> list[dict]:
        rows = self.get_all("mcs_serviceotherfees?$select=mcs_name,mcs_othername,mcs_othername_1033,mcs_othername_2052,"
                            "mcs_quantity,mcs_price,mcs_amount,mcs_ischarge,mcs_description,_mcs_otherfee_value"
                            "&$expand=mcs_otherfee($select=mcs_feename,mcs_feename_1033)"
                            f"&$filter={quote(f'_mcs_serviceorder_value eq {rid} and statecode eq 0')}&$orderby=mcs_name")
        # mcs_name 是 D365 自动编的行号（009010、009020…），费用名称在「其他费用名称」mcs_othername（中 / 英各一份）。
        # 工程师 App 三份都写费用类型的英文名（如 Travel fee）；名称空着或是中文的（软件 v1.33 以前加的、D365 中文界面里加的）标出来，可以一键改成英文名
        out = []
        for r in rows:
            t = r.get("mcs_otherfee") or {}
            std = t.get("mcs_feename_1033") or t.get("mcs_feename") or ""
            names = [r.get("mcs_othername"), r.get("mcs_othername_1033"), r.get("mcs_othername_2052")]
            out.append({"id": r["mcs_serviceotherfeeid"], "type": str(_fv(r, "_mcs_otherfee_value") or ""),
                 "name_en": r.get("mcs_othername_1033") or r.get("mcs_othername") or std,
                 "name_zh": r.get("mcs_othername_2052") or r.get("mcs_othername") or std,
                 "std_name": std, "name_wrong": bool(std) and any(n != std for n in names), "cur_name": r.get("mcs_othername") or "",
                 "qty": r.get("mcs_quantity") or 0, "price": r.get("mcs_price") or 0, "price_text": str(_fv(r, "mcs_price") or ""),
                 "amount": r.get("mcs_amount") or 0, "amount_text": str(_fv(r, "mcs_amount") or ""),
                 "is_charge": bool(r.get("mcs_ischarge")), "description": r.get("mcs_description") or ""})
        return out

    def fix_other_fee_names(self, rid: str) -> list[str]:
        """把这单名称空着 / 不是英文的其他费用改成费用类型的英文名（三份名称都写，同工程师 App）。能改的状态同改数量。"""
        self._fees_editable(rid)
        fixed = []
        for f in self.other_fees(rid):
            if f["name_wrong"]:
                n = f["std_name"][:100]
                self.browser.fetch_json(self.base, self._api(f"mcs_serviceotherfees({f['id']})"), method="PATCH",
                                        body={"mcs_othername": n, "mcs_othername_1033": n, "mcs_othername_2052": n},
                                        headers={"If-Match": "*"})
                fixed.append(f"{f['type']} {n}")
        return fixed

    def order_nodes(self, rid: str) -> dict:
        """工单各节点时间：D365 的状态变更记录（mcs_serviceorderstatuschangerecord，工程师 App / D365 每改一次状态记一条），
        外加客户下单时间。按节点算路途（出发 → 到达）和现场（到达 → 暂停维修 / 现场完工）小时数，多次上门的累加。"""
        o = self.browser.fetch_json(self.base, self._api(f"{ENTITY_SET}({rid})?$select=mcs_customerordertime,createdon"))
        rows = self.get_all("mcs_serviceorderstatuschangerecords?$select=createdon,mcs_orderstatus,_mcs_operator_value"
                            f"&$filter={quote(f'_mcs_serviceorder_value eq {rid}')}&$orderby=createdon asc")
        nodes, events = [], []
        start = o.get("mcs_customerordertime") or o.get("createdon")
        if start:
            nodes.append({"code": 0, "name": "客户下单", "time": to_local(start), "operator": ""})
        for r in rows:
            code, ts = r.get("mcs_orderstatus") or 0, r.get("createdon")
            t = _parse_ts(ts)
            # App 偶尔同一状态连点几次：一两分钟内重复的只留第一条
            if events and events[-1][0] == code and t and events[-1][1] and (t - events[-1][1]).total_seconds() < 180:
                continue
            events.append((code, t))
            nodes.append({"code": code, "name": NODE_NAMES.get(code) or str(_fv(r, "mcs_orderstatus") or code),
                          "time": to_local(ts), "operator": str(_fv(r, "_mcs_operator_value") or "")})
        return {"nodes": nodes, **node_hours(events)}

    def fee_types(self, rid: str) -> list[dict]:
        """这张工单能选的费用类型：同 D365 表单的筛选（serviceotherfee.js 的 FilterOtherFeeLookup）——不限国家的，
        或本国且价格表不限产品组 / 是本工单产品组的。按同币种工单上最近用得多少排序，常用的标 common。"""
        o = self.browser.fetch_json(self.base, self._api(
            f"{ENTITY_SET}({rid})?$select=_mcs_country_value,_mcs_productgroupid_value,_transactioncurrencyid_value"))
        country, pg = o.get("_mcs_country_value"), o.get("_mcs_productgroupid_value")
        pg_cond = f"<condition entityname='price' attribute='mcs_productgroup' operator='eq' value='{pg}'/>" if pg else ""
        own = (f"<filter type='and'><condition attribute='mcs_countryid' operator='eq' value='{country}'/>"
               f"<filter type='or'><condition entityname='price' attribute='mcs_productgroup' operator='null'/>{pg_cond}</filter></filter>"
               if country else "")
        fx = ("<fetch distinct='true'><entity name='mcs_otherfee'><attribute name='mcs_otherfeeid'/><attribute name='mcs_name'/>"
              "<attribute name='mcs_feename'/><attribute name='mcs_feename_1033'/>"
              "<link-entity name='mcs_otherfeeprice' from='mcs_otherfeeid' to='mcs_otherfeeid' link-type='outer' alias='price'>"
              "<filter><condition attribute='statecode' operator='eq' value='0'/></filter></link-entity>"
              "<filter type='and'><condition attribute='statecode' operator='eq' value='0'/>"
              f"<filter type='or'><condition attribute='mcs_countryid' operator='null'/>{own}</filter></filter></entity></fetch>")
        rows = self.get_all(f"mcs_otherfees?fetchXml={quote(fx)}")
        used: dict[str, int] = {}
        cur = o.get("_transactioncurrencyid_value")
        if cur:
            for r in self.browser.fetch_json(self.base, self._api(
                    "mcs_serviceotherfees?$select=_mcs_otherfee_value"
                    f"&$filter={quote(f'_transactioncurrencyid_value eq {cur}')}&$orderby=createdon desc&$top=500")).get("value", []):
                k = r.get("_mcs_otherfee_value")
                if k:
                    used[k] = used.get(k, 0) + 1
        common = {k for k, _ in sorted(used.items(), key=lambda kv: -kv[1])[:8]}
        out = [{"id": r["mcs_otherfeeid"], "code": r.get("mcs_name") or "", "name_en": r.get("mcs_feename_1033") or r.get("mcs_feename") or "",
                "name_zh": r.get("mcs_feename") or r.get("mcs_feename_1033") or "", "common": r["mcs_otherfeeid"] in common,
                "uses": used.get(r["mcs_otherfeeid"], 0)} for r in rows]
        out.sort(key=lambda f: (not f["common"], -f["uses"], f["code"]))
        return out

    def add_other_fees(self, rid: str, items: list[dict]) -> dict:
        """新增其他费用：items = [{fee: {id, code, name}, qty, price（可选）, description}]。逐条新增，某条失败不影响其它条。
        填了单价的：先按价格表建好，再把单价改成填的（同在 D365 里建好后手工改单价；新建时 D365 插件会按价格表重算单价）。"""
        if not items:
            raise RuntimeError(tr('还没选费用'))
        for it in items:
            if not it.get("qty") or it["qty"] <= 0:
                raise RuntimeError(tr('{{name}} 的数量要大于 0', name=it["fee"].get("code") or ""))
        o = self._order_live(rid)
        st = o.get("mcs_orderstatus") or 0
        if not 20 < st <= 100:
            raise RuntimeError(tr('工单 {{no}} 当前状态为「{{s}}」，D365 只允许在派工之后、现场完工及以前加其他费用',
                                  no=o.get("mcs_ordernumber"), s=o.get("mcs_orderstatus" + FV)))
        added, failed = [], []
        for it in items:
            fee = it["fee"]
            # 名称同工程师 App：「其他费用名称」中 / 英三份都写费用类型的英文名；mcs_name 是行号，D365 会自己编
            name = (fee.get("name_en") or fee.get("code") or "")[:100]
            body = {"mcs_serviceorder@odata.bind": f"/{ENTITY_SET}({rid})", "mcs_otherfee@odata.bind": f"/mcs_otherfees({fee['id']})",
                    "mcs_quantity": it["qty"], "mcs_name": name,
                    "mcs_othername": name, "mcs_othername_1033": name, "mcs_othername_2052": name}
            if (it.get("description") or "").strip():
                body["mcs_description"] = it["description"].strip()[:100]
            try:
                r = self.browser.fetch_json(self.base, self._api("mcs_serviceotherfees?$select=mcs_serviceotherfeeid,mcs_name,mcs_amount"),
                                            method="POST", body=body, headers={"Prefer": "return=representation"})
                if it.get("price") is not None:
                    self.browser.fetch_json(self.base, self._api(f"mcs_serviceotherfees({r['mcs_serviceotherfeeid']})"),
                                            method="PATCH", body={"mcs_price": float(it["price"])}, headers={"If-Match": "*"})
            except NeedLogin:
                raise
            except Exception as e:  # noqa: BLE001 - 记下来，接着加其它的
                failed.append({**fee, "qty": it["qty"], "error": str(e)})
                continue
            added.append({**fee, "qty": it["qty"], "amount": str(_fv(r, "mcs_amount") or "")})
        return {"added": added, "failed": failed}

    # ---------- 故障诊断 → 故障代码（mcs_serviceorderfaultcode），故障部位从 SIS 整机结构里选 ----------
    # 同工程师 App 的做法（D365 里来源为 sis 的记录）：故障部位 1–4 写 SIS 结构树上一条路径的编号和英文名，
    # 再加故障模式、故障归属、处理方式、补充描述；建好后同 D365 表单（ServiceOrderFaultCodeForm.js 的 onhandlingmethod）
    # 调 Service_ServiceOrderFaultCodeApi 按处理方式匹配维修代码。能加的条件同子表新建按钮：「是否存在故障」不是否，
    # 已派工之后、现场完工及以前
    FAULT_LEVELS = 4

    def fault_codes(self, rid: str) -> list[dict]:
        rows = self.get_all("mcs_serviceorderfaultcodes?$select=mcs_name,mcs_source,mcs_handlingmethod,mcs_faultattribution,"
                            "_mcs_faultphenomenon_value,_mcs_repaircodeid_value,mcs_description,createdon,"
                            + ",".join(f"mcs_locationcode{i},mcs_locationname{i}" + (f",mcs_locationname{i}_1033" if i < 5 else "")
                                       for i in range(1, 6))  # 第 5 级没有英文名字段
                            + f"&$filter={quote(f'_mcs_serviceorder_value eq {rid} and statecode eq 0')}&$orderby=createdon")
        out = []
        for r in rows:
            path = [{"code": r.get(f"mcs_locationcode{i}") or "", "name": r.get(f"mcs_locationname{i}_1033") or r.get(f"mcs_locationname{i}") or ""}
                    for i in range(1, 6) if r.get(f"mcs_locationcode{i}") or r.get(f"mcs_locationname{i}")]
            out.append({"id": r["mcs_serviceorderfaultcodeid"], "no": r.get("mcs_name") or "", "source": r.get("mcs_source") or "",
                        "path": path, "mode": str(_fv(r, "_mcs_faultphenomenon_value") or ""),
                        "attribution": str(_fv(r, "mcs_faultattribution") or ""), "handling": str(_fv(r, "mcs_handlingmethod") or ""),
                        "repair_code": str(_fv(r, "_mcs_repaircodeid_value") or ""), "description": r.get("mcs_description") or "",
                        "created": to_local(r.get("createdon"))})
        return out

    def _picklist(self, entity: str, attr: str) -> list[dict]:
        r = self.browser.fetch_json(self.base, self._api(
            f"EntityDefinitions(LogicalName='{entity}')/Attributes(LogicalName='{attr}')"
            "/Microsoft.Dynamics.CRM.PicklistAttributeMetadata?$select=LogicalName&$expand=OptionSet($select=Options)"))
        out = []
        for o in (r.get("OptionSet") or {}).get("Options") or []:
            labels = {l["LanguageCode"]: l["Label"] for l in (o.get("Label") or {}).get("LocalizedLabels") or []}
            out.append({"value": o["Value"], "zh": labels.get(2052) or labels.get(1033) or "", "en": labels.get(1033) or labels.get(2052) or ""})
        return out

    def fault_options(self, rid: str) -> dict:
        """新增故障代码要用的：故障模式（本产品组的和不限产品组的，SIS 来源的记录里常用的排前面）、故障归属、处理方式，
        以及这单现在能不能加（blocker）和机器序列号（查 SIS 用）。"""
        o = self.browser.fetch_json(self.base, self._api(
            f"{ENTITY_SET}({rid})?$select=mcs_ordernumber,mcs_orderstatus,mcs_existfault,_mcs_productgroupid_value,_mcs_equipment_value"))
        st, pg = o.get("mcs_orderstatus") or 0, o.get("_mcs_productgroupid_value")
        blocker = ""
        if o.get("mcs_existfault") is False:
            blocker = tr('工单「是否存在故障」为否，D365 不允许加故障代码')
        elif not 20 < st <= 100:
            blocker = tr('工单 {{no}} 当前状态为「{{s}}」，D365 只允许在派工之后、现场完工及以前加故障代码',
                         no=o.get("mcs_ordernumber"), s=o.get("mcs_orderstatus" + FV))
        flt = "statecode eq 0" + (f" and (_mcs_productgroupid_value eq {pg} or _mcs_productgroupid_value eq null)" if pg else "")
        modes = self.get_all(f"mcs_faultphenomenons?$select=mcs_name,mcs_name_en&$filter={quote(flt)}")
        used: dict[str, int] = {}
        for r in self.browser.fetch_json(self.base, self._api(
                "mcs_serviceorderfaultcodes?$select=_mcs_faultphenomenon_value"
                f"&$filter={quote(SIS_SOURCE_FILTER)}&$orderby=createdon desc&$top=300")).get("value", []):
            k = r.get("_mcs_faultphenomenon_value")
            if k:
                used[k] = used.get(k, 0) + 1
        common = {k for k, _ in sorted(used.items(), key=lambda kv: -kv[1])[:8]}
        out_modes = [{"id": m["mcs_faultphenomenonid"], "code": m.get("mcs_name") or "", "name": (m.get("mcs_name_en") or "").strip(),
                      "common": m["mcs_faultphenomenonid"] in common, "uses": used.get(m["mcs_faultphenomenonid"], 0)} for m in modes]
        out_modes.sort(key=lambda m: (not m["common"], -m["uses"], m["code"]))
        return {"blocker": blocker, "equipment": str(_fv(o, "_mcs_equipment_value") or ""), "product_group": pg or "",
                "modes": out_modes, "attributions": self._picklist("mcs_serviceorderfaultcode", "mcs_faultattribution"),
                "handlings": self._picklist("mcs_serviceorderfaultcode", "mcs_handlingmethod")}

    # 处理方式 → 维修代码匹配用的工时字段（同 D365 表单 onhandlingmethod 里的 joinName）
    JOIN_NAMES = {1: "mcs_repaircleanworkcode", 2: "mcs_cleanworkcode", 3: "mcs_disassemblyworkcode",
                  4: "mcs_repairworkcode", 5: "mcs_adjustworkcode"}

    def add_fault_code(self, rid: str, f: dict) -> dict:
        """新增一条故障代码：f = {path: [{code, name_en, name_zh}]（SIS 整机结构从上到下，最多 4 级）, mode, attribution,
        handling, description}。建好后调 Service_ServiceOrderFaultCodeApi 匹配维修代码（匹配失败不影响故障代码本身）。"""
        path = [n for n in (f.get("path") or []) if n.get("code")][:self.FAULT_LEVELS]
        if len(path) < 2:
            raise RuntimeError(tr('请在 SIS 整机结构里至少选到第 2 级（系统）'))
        for key, label in (("mode", "故障模式"), ("attribution", "故障归属"), ("handling", "处理方式")):
            if not f.get(key):
                raise RuntimeError(tr('请选择{{x}}', x=tr(label)))
        opts = self.fault_options(rid)
        if opts["blocker"]:
            raise RuntimeError(opts["blocker"])
        body = {"mcs_serviceorder@odata.bind": f"/{ENTITY_SET}({rid})", "mcs_source": "sis", "mcs_whetherfromsis": True,
                "mcs_faultphenomenon@odata.bind": f"/mcs_faultphenomenons({f['mode']})",
                "mcs_faultattribution": int(f["attribution"]), "mcs_handlingmethod": int(f["handling"])}
        for i, n in enumerate(path, 1):
            name = n.get("name_en") or n.get("name_zh") or ""
            body[f"mcs_locationcode{i}"] = n["code"]
            body[f"mcs_locationname{i}"] = name[:100]
            body[f"mcs_locationname{i}_1033"] = (n.get("name_en") or name)[:100]
        if (f.get("description") or "").strip():
            body["mcs_description"] = f["description"].strip()[:2000]
        r = self.browser.fetch_json(self.base, self._api("mcs_serviceorderfaultcodes?$select=mcs_serviceorderfaultcodeid,mcs_name"),
                                    method="POST", body=body, headers={"Prefer": "return=representation"})
        fid = r["mcs_serviceorderfaultcodeid"]
        # 维修代码：同 D365 表单，按最深一级部位（和它的上一级）、产品组、处理方式匹配
        data = {"enId": fid, "eId": rid, "eEntity": "mcs_serviceorder", "joinName": self.JOIN_NAMES.get(int(f["handling"]), ""),
                "mcs_productid": path[-1]["code"], "mcs_parentmaterialcode": path[-2]["code"] if len(path) > 1 else "",
                "productgroupId": opts["product_group"], "mcs_parentIndex": len(path) - 1, "mcs_handlingmethod": int(f["handling"])}
        repair_ok = True
        try:
            self._action("Service_ServiceOrderFaultCodeApi", {"Data": json.dumps(data, ensure_ascii=False)})
        except NeedLogin:
            raise
        except Exception:  # noqa: BLE001 - 维修代码没匹配上不影响故障代码；D365 里可以再改
            repair_ok = False
        return {"id": fid, "no": r.get("mcs_name") or "", "repair_code_matched": repair_ok}

    def update_other_fee(self, rid: str, fee_id: str, qty: float | None = None, price: float | None = None,
                         is_charge: bool | None = None) -> None:
        """改其他费用的数量 / 单价，金额由 D365 插件重算。能改的状态同 D365 表单（serviceotherfee.js）：
        工单没取消、服务完工之前（含现场完工），之后整张表单只读。是否收费表单上也能改，D365 插件
        （ServiceOtherFeePostIsChargeUpdatePlugin）随后处理。"""
        if qty is None and price is None and is_charge is None:
            return
        if qty is not None and qty <= 0:
            raise RuntimeError(tr('数量要大于 0'))
        if price is not None and price < 0:
            raise RuntimeError(tr('单价不能小于 0'))
        self._fees_editable(rid)
        body = {}
        if qty is not None:
            body["mcs_quantity"] = float(qty)
        if price is not None:
            body["mcs_price"] = float(price)
        if is_charge is not None:
            body["mcs_ischarge"] = bool(is_charge)
        self.browser.fetch_json(self.base, self._api(f"mcs_serviceotherfees({fee_id})"), method="PATCH", body=body, headers={"If-Match": "*"})

    def _fees_editable(self, rid: str):
        o = self._order_live(rid)
        st = o.get("mcs_orderstatus") or 0
        if st == 15 or st > 100:
            raise RuntimeError(tr('工单 {{no}} 当前状态为「{{s}}」，D365 不允许再改其他费用', no=o.get("mcs_ordernumber"), s=o.get("mcs_orderstatus" + FV)))

    def delete_part(self, part_id: str) -> str:
        """删掉还没申请（不在借料单上）、没核销、没消耗的服务配件。"""
        sel = ("mcs_partfullname,mcs_consumptionquantity,_mcs_repairmaterialorderid_value,"
               "_mcs_partswriteoffdocid_value,_mcs_retunorderid_value")
        p = self.browser.fetch_json(self.base, self._api(f"mcs_serviceparts({part_id})?$select={sel}"))
        name = p.get("mcs_partfullname") or "配件"
        if p.get("_mcs_repairmaterialorderid_value"):
            raise RuntimeError(tr('{{name}} 已经在借料单 {{get}} 上，不能删除', name=name, get=p.get('_mcs_repairmaterialorderid_value' + FV) or ''))
        if p.get("_mcs_partswriteoffdocid_value") or p.get("_mcs_retunorderid_value") or (p.get("mcs_consumptionquantity") or 0) > 0:
            raise RuntimeError(tr('{{name}} 已有消耗、核销或归还记录，不能删除', name=name))
        self.browser.fetch_json(self.base, self._api(f"mcs_serviceparts({part_id})"), method="DELETE")
        return name

    def set_existfault(self, rid: str, level=None, priority=None, confirm_time: str = "") -> None:
        """把工单「是否存在故障」改为是（申请备件的前提），可顺带填故障级别、故障优先级、故障确认时间。"""
        o = self._order_live(rid)
        if o.get("mcs_orderstatus") in FINAL_CODES:
            raise RuntimeError(tr('工单 {{get}} 当前状态为「{{get2}}」，不能再改', get=o.get('mcs_ordernumber'), get2=o.get('mcs_orderstatus' + FV)))
        body: dict = {"mcs_existfault": True}
        for key, val in (("mcs_faultlevel", level), ("mcs_faultpriority", priority)):
            if val not in (None, ""):
                if int(val) not in [x["value"] for x in self._options(key, ENTITY_SET[:-1])]:
                    raise RuntimeError(tr('故障级别 / 优先级不在 D365 的可选范围内'))
                body[key] = int(val)
        if confirm_time:
            t = datetime.strptime(confirm_time.replace("T", " ")[:16], "%Y-%m-%d %H:%M")
            body["mcs_faultconfirmationtime"] = t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.browser.fetch_json(self.base, self._api(f"{ENTITY_SET}({rid})"), method="PATCH", body=body,
                                headers={"If-Match": "*"})

    def set_receiver(self, rid: str, receiver: str, phone: str, address: str):
        """申请备件前要填的收货人 / 电话 / 地址（写在工单上）。"""
        self.browser.fetch_json(self.base, self._api(f"{ENTITY_SET}({rid})"), method="PATCH", headers={"If-Match": "*"},
                                body={"mcs_receiver": receiver, "mcs_receiverphone": phone, "mcs_receiveraddress": address})

    def _apply_rule(self, o: dict) -> str:
        """同 ApplyForPartsEnableRule（非印度）：返回不能申请的原因，空 = 可以。"""
        st, typ, mode = o.get("mcs_orderstatus"), o.get("mcs_ordertype"), o.get("mcs_serviceordermode")
        stf = o.get("mcs_orderstatus" + FV) or st
        if typ and typ != 80 and not o.get("mcs_existfault"):
            return tr('工单「是否存在故障」为否，D365 不允许申请备件')
        if o.get("_mcs_fullmaintenancecontractid_value") and o.get("mcs_fullmaintenance"):
            c = self.browser.fetch_json(self.base, self._api(
                f"mcs_fullmaintenancecontracts({o['_mcs_fullmaintenancecontractid_value']})?$select=mcs_contractentity"))
            if c.get("mcs_contractentity") == 2:
                return tr('全保合同工单不在这里申请备件')
        if typ == 40 and o.get("_mcs_dealerid_value"):
            return "" if st is not None and 70 <= st < 100 else tr('工单状态为「{{stf}}」，只有已接收到现场完工之前可以申请备件', stf=stf)
        if mode != 20 and o.get("mcs_offlineoperation") and st == 100:
            return ""
        if typ in (30, 40, 110) and st == 96:
            return tr('工单处于「暂停维修」，D365 不允许申请备件')
        if mode == 20:
            return tr('服务代理商模式的工单不能在这里申请备件')
        return "" if st is not None and 70 <= st < 100 else tr('工单状态为「{{stf}}」，只有已接收到现场完工之前可以申请备件', stf=stf)

    def _writeoff_block(self, o: dict) -> str:
        """同 WriteOffInspection：当前用户在本大区有超期未核销的借料、且催办次数已到上限时给出提醒。"""
        me = self.whoami().get("UserId")
        pers = self.browser.fetch_json(self.base, self._api(
            f"mcs_personnels?$select=mcs_domainaccount&$filter={quote(f'statecode eq 0 and _mcs_systemuserid_value eq {me}')}"
        )).get("value", [])
        dom = (pers[0].get("mcs_domainaccount") if pers else "") or ""
        region = o.get("_mcs_region_value")
        if o.get("_mcs_country_value"):
            c = self.browser.fetch_json(self.base, self._api(
                f"mcs_countries({o['_mcs_country_value']})?$select=mcs_isenable,_mcs_region_value"))
            if c.get("mcs_isenable"):
                region = c.get("_mcs_region_value")
        if not region:
            return ""
        cfg = self.browser.fetch_json(self.base, self._api(
            "mcs_writeoffconfigurationtables?$select=mcs_unwrittendays,mcs_remindersnumber,mcs_accountwhitelist"
            f"&$filter={quote(f'statecode eq 0 and _mcs_region_value eq {region}')}&$top=1")).get("value", [])
        if not cfg:
            return ""
        cfg = cfg[0]
        if dom and dom in (cfg.get("mcs_accountwhitelist") or "").split(","):
            return ""
        flt = f"statecode eq 0 and _mcs_region_value eq {region} and mcs_name eq '{_q(dom)}' and mcs_writeoffstatus eq 1"
        det = self.browser.fetch_json(self.base, self._api(
            f"mcs_unwrittenborrowingdetailses?$select=mcs_unwrittendays,mcs_remindersnumber&$filter={quote(flt)}"
            "&$orderby=mcs_unwrittendays desc&$top=1")).get("value", [])
        if det and (det[0].get("mcs_unwrittendays") or 0) > (cfg.get("mcs_unwrittendays") or 0) \
                and (det[0].get("mcs_remindersnumber") or 0) >= (cfg.get("mcs_remindersnumber") or 0):
            return (tr('提醒：你在本大区有借料超期未核销（最长 {{det}} 天），按总部规定要尽快核销；不影响这次申请，若 D365 拒绝会显示原因', det=det[0].get('mcs_unwrittendays')))
        return ""

    def apply_check(self, rid: str) -> dict:
        """申请借料前的检查：不能申请的原因、收货信息、这次会申请的配件（还没在借料单上的）。"""
        o = self._order_live(rid)
        parts = [normalize_part(r) for r in self._by_orders("mcs_serviceparts", PART_SELECT, "_mcs_serviceorder_value", [rid])]
        pending = [p for p in parts if not p["material_id"]]
        blockers = [x for x in (self._apply_rule(o),) if x]
        if not pending:
            blockers.append(tr('没有待申请的配件：请先添加配件（已在借料单上的不会重复申请）'))
        # 超期未核销：D365 表单脚本里有这条检查，但实际在 D365 网页上并不会拦（用户确认能申请），所以只提醒
        warnings = []
        if not blockers:
            try:
                w = self._writeoff_block(o)
            except Exception:  # noqa: BLE001 - 只是提醒，查不到不影响申请
                w = ""
            if w:
                warnings.append(w)
        fault = None
        if o.get("mcs_ordertype") and o.get("mcs_ordertype") != 80 and not o.get("mcs_existfault") \
                and o.get("mcs_orderstatus") not in FINAL_CODES:
            # 「是否存在故障」为否会被拦：给出改为存在故障需要的信息（故障级别 / 优先级 / 确认时间，英国工单常填，选填）
            fault = {"level": o.get("mcs_faultlevel"), "priority": o.get("mcs_faultpriority"),
                     "confirm_time": to_local(o.get("mcs_faultconfirmationtime")),
                     "levels": self._options("mcs_faultlevel", ENTITY_SET[:-1]),
                     "priorities": self._options("mcs_faultpriority", ENTITY_SET[:-1])}
        return {"order_no": o.get("mcs_ordernumber"), "blockers": blockers, "warnings": warnings, "pending": pending,
                "fault": fault,
                "receiver": o.get("mcs_receiver") or "", "phone": o.get("mcs_receiverphone") or "",
                "address": o.get("mcs_receiveraddress") or ""}

    def apply_parts(self, rid: str, part_ids: list[str] | None = None) -> dict:
        """申请备件（Service_ApplyForPartsApi），生成借料单。part_ids：只申请这几个待申请的配件（不给 = 全部）。
        D365 的申请备件只接收工单号，会把所有待申请的配件都放进新借料单，所以申请后把没选的从这张单上移出
        （借料单「已创建」时上面只有配件的关联，没有其它明细，D365 也没有插件拦这个字段）。
        返回 {material_id, released: 移出的配件, release_failed: 没能移出的配件（及原因）}。"""
        chk = self.apply_check(rid)
        if chk["blockers"]:
            raise RuntimeError("；".join(chk["blockers"]))
        missing = [n for n, k in (("收货人", "receiver"), ("收货电话", "phone"), ("收货地址", "address")) if not chk[k].strip()]
        if missing:
            raise RuntimeError(tr('请先填写{{x}}', x=join(tr(m) for m in missing)))
        pending = {p["id"]: p for p in chk["pending"]}
        keep = set(pending) if part_ids is None else set(part_ids) & set(pending)
        if not keep:
            raise RuntimeError(tr('请至少勾选一个要申请的配件'))
        data = self.browser.fetch_json(self.base, self._api("Service_ApplyForPartsApi"), method="POST", body={"OrderId": rid})
        res = data.get("Result")
        if isinstance(res, str) and res.strip().startswith("{"):
            j = json.loads(res)
            if j.get("IsSuccess") is False:
                raise RuntimeError(j.get("Message") or "申请备件失败")
            res = j.get("Data") or j.get("Id") or ""
        out = {"material_id": str(res or ""), "released": [], "release_failed": []}
        drop = [i for i in pending if i not in keep]
        if not drop:
            return out
        now = {p["id"]: p for p in self._order_parts(rid)}
        # 新借料单以勾选的配件实际挂上的那张为准（D365 返回的 id 万一为空也能找到）
        mid = out["material_id"] or next((now[i]["material_id"] for i in keep if now.get(i, {}).get("material_id")), "")
        out["material_id"] = mid
        for i in drop:
            p = now.get(i)
            if not p or not p["material_id"] or p["material_id"] != mid:
                continue  # 没进这张新单（如 D365 没把它放进去），不用动
            try:
                self._unlink_material(i)
                out["released"].append(_part_label(p))
            except NeedLogin:
                raise
            except Exception as e:  # noqa: BLE001 - 记下来，界面提示到 D365 里处理
                out["release_failed"].append(f"{_part_label(p)}（{e}）")
        # 读回确认：真的回到了待申请
        after = {p["id"]: p for p in self._order_parts(rid)}
        for i in drop:
            p = after.get(i)
            if p and p["material_id"] == mid and _part_label(p) in out["released"]:
                out["released"].remove(_part_label(p))
                out["release_failed"].append(f"{_part_label(p)}（D365 里仍在借料单上）")
        return out

    def _order_parts(self, rid: str) -> list[dict]:
        return [normalize_part(r) for r in self._by_orders("mcs_serviceparts", PART_SELECT, "_mcs_serviceorder_value", [rid])]

    def _unlink_material(self, part_id: str) -> None:
        """把服务配件从借料单上移出（清空配件的「借料单」关联，同 D365 子表里的「移除」）。"""
        if not hasattr(self, "_material_nav"):
            # Web API 解除关联要用导航属性名，从元数据取；取不到就用字段名
            flt = quote("ReferencingAttribute eq 'mcs_repairmaterialorderid'")
            try:
                r = self.browser.fetch_json(self.base, self._api(
                    "EntityDefinitions(LogicalName='mcs_servicepart')/ManyToOneRelationships"
                    f"?$select=ReferencingAttribute,ReferencingEntityNavigationPropertyName&$filter={flt}"))
                self._material_nav = ((r.get("value") or [{}])[0].get("ReferencingEntityNavigationPropertyName")
                                      or "mcs_repairmaterialorderid")
            except NeedLogin:
                raise
            except Exception:  # noqa: BLE001
                self._material_nav = "mcs_repairmaterialorderid"
        self.browser.fetch_json(self.base, self._api(f"mcs_serviceparts({part_id})/{self._material_nav}/$ref"), method="DELETE")

    def release_part(self, part_id: str) -> str:
        """把一个配件从还没提交（已创建 / 已拒绝）或已取消的借料单上移出，配件回到待申请。返回配件名称。
        D365 取消借料单时不会放开上面的配件，它们仍挂在已取消的单上，申请备件也不会再带上，所以要先移出"""
        sel = "mcs_partfullname,mcs_consumptionquantity,_mcs_repairmaterialorderid_value,_mcs_partswriteoffdocid_value"
        p = self.browser.fetch_json(self.base, self._api(f"mcs_serviceparts({part_id})?$select={sel}"))
        name = p.get("mcs_partfullname") or "配件"
        mid = p.get("_mcs_repairmaterialorderid_value")
        if not mid:
            raise RuntimeError(tr('{{name}} 不在借料单上', name=name))
        m = self._material_live(mid)
        if m.get("mcs_orderstatus") not in (*MAT_EDITABLE, MAT_CANCELLED):
            raise RuntimeError(tr('借料单 {{get}} 当前是「{{get2}}」，已提交审批的借料单不能移出配件', get=m.get('mcs_code'), get2=m.get('mcs_orderstatus' + FV) or m.get('mcs_orderstatus')))
        if p.get("_mcs_partswriteoffdocid_value") or (p.get("mcs_consumptionquantity") or 0) > 0:
            raise RuntimeError(tr('{{name}} 已有消耗或核销记录，不能移出', name=name))
        self._unlink_material(part_id)
        if self.browser.fetch_json(self.base, self._api(f"mcs_serviceparts({part_id})?$select=_mcs_repairmaterialorderid_value")) \
                .get("_mcs_repairmaterialorderid_value"):
            raise RuntimeError(tr('{{name}} 在 D365 里仍在借料单上，请到 D365 借料单里处理', name=name))
        return name

    def _material_live(self, mid: str) -> dict:
        sel = ("mcs_code,mcs_type,mcs_orderstatus,_mcs_seller_value,_mcs_customer_value,_mcs_serviceorderid_value,"
               "mcs_orderreason,mcs_outboundmethod,_mcs_warehouse_value")
        return self.browser.fetch_json(self.base, self._api(f"mcs_repairmaterialorders({mid})?$select={sel}"))

    def material_check(self, mid: str) -> dict:
        """同 SubmitApproval：先检查能不能提交，再取 D365 的配件替换提醒（只提醒、不拦）。"""
        m = self._material_live(mid)
        code, typ, st = m.get("mcs_code"), m.get("mcs_type"), m.get("mcs_orderstatus")
        blockers = []
        if st not in (10, 40):
            blockers.append(tr('{{code}} 当前状态为「{{get}}」，只有已创建或已拒绝的单可以提交审批', code=code, get=m.get('mcs_orderstatus' + FV)))
        if typ == MAT_RETURN:
            blockers.append(tr('归还单请在 D365 里提交'))
        # 借料单表单上的必填项（D365 表单会拦着不让保存，接口不拦，所以这里先查）
        empty = [label for key, label in (("mcs_type", "订单类型"), ("mcs_orderreason", "订单原因"),
                                         ("mcs_outboundmethod", "出库方式"), ("_mcs_warehouse_value", "仓库"))
                 if m.get(key) in (None, "")]
        if empty:
            blockers.append(tr('借料单还没填{{x}}，请先在借料单信息里填好保存', x=join(tr(e) for e in empty)))
        so = m.get("_mcs_serviceorderid_value")
        in_site = True
        if so:
            t = self.browser.fetch_json(self.base, self._api(f"{ENTITY_SET}({so})?$select=mcs_ordertype")).get("mcs_ordertype")
            in_site = t in (10, 50, 70, 100, 40)
        if not in_site and typ in (20, 40):
            if m.get("_mcs_seller_value") and m.get("_mcs_seller_value") == m.get("_mcs_customer_value"):
                blockers.append(tr('借料单的销售方和客户相同，D365 不允许提交'))
            if m.get("_mcs_customer_value"):
                a = self.browser.fetch_json(self.base, self._api(f"accounts({m['_mcs_customer_value']})?$select=mcs_accountstage"))
                if a.get("mcs_accountstage") == 1:
                    blockers.append(tr('客户还是潜在客户，D365 不允许提交审批'))
        n = len(self.browser.fetch_json(self.base, self._api(
            f"mcs_serviceparts?$select=mcs_servicepartid&$filter={quote(f'_mcs_repairmaterialorderid_value eq {mid}')}")).get("value", []))
        if not n:
            blockers.append(tr('借料单上没有配件'))
        warnings = []
        if not blockers:
            res = self._action("Service_CheckPartsReplacementInfoApi", {"OrderId": mid})
            if isinstance(res, dict) and res.get("Result") and res.get("Description"):
                try:
                    warnings = [str(x) for x in json.loads(res["Description"]) or []]
                except (TypeError, ValueError):
                    warnings = [str(res["Description"])]
        return {"code": code, "blockers": blockers, "warnings": warnings, "parts": n}

    # 借料单信息（同借料单表单「常规」：已创建 / 已拒绝时可改）。英国借料单发货工厂、卖方、出库方式、供应方式都是固定的，
    # 实际要选的是仓库；同一工单上已有其它借料单时表单会锁住卖方/工厂/仓库（mcs_repairmaterialorder.js）
    MAT_EDIT_SELECT = ("mcs_code,mcs_type,mcs_orderstatus,_mcs_seller_value,_mcs_factory_value,_mcs_warehouse_value,"
                       "_mcs_customer_value,_mcs_serviceorderid_value,mcs_orderreason,mcs_reasonforapplication,"
                       "mcs_acceptpartialshipment,mcs_outboundmethod,mcs_supplymethod,_mcs_costcenter_value,"
                       "mcs_sapnumber,mcs_synchronizationstatus,mcs_erpmessage,mcs_approvaltime")

    def _options(self, attr: str, entity: str = "mcs_repairmaterialorder") -> list[dict]:
        cache = self.__dict__.setdefault("_opt_cache", {})
        key = f"{entity}.{attr}"
        if key not in cache:
            r = self.browser.fetch_json(self.base, self._api(
                f"EntityDefinitions(LogicalName='{entity}')/Attributes(LogicalName='{attr}')/"
                "Microsoft.Dynamics.CRM.PicklistAttributeMetadata?$select=LogicalName"
                "&$expand=OptionSet($select=Options),GlobalOptionSet($select=Options)"))
            opts = (r.get("OptionSet") or r.get("GlobalOptionSet") or {}).get("Options") or []
            cache[key] = [{"value": o["Value"], "label": ((o.get("Label") or {}).get("UserLocalizedLabel") or {}).get("Label", "")}
                          for o in opts]
        return cache[key]

    def material_form(self, mid: str) -> dict:
        m = self.browser.fetch_json(self.base, self._api(f"mcs_repairmaterialorders({mid})?$select={self.MAT_EDIT_SELECT}"))
        st = m.get("mcs_orderstatus")
        editable = st in MAT_EDITABLE and m.get("mcs_type") != MAT_RETURN
        so = m.get("_mcs_serviceorderid_value")
        lock, lock_wh = "", ""
        if so:
            flt = f"statecode eq 0 and mcs_orderstatus ne 60 and mcs_repairmaterialorderid ne {mid} and _mcs_serviceorderid_value eq {so}"
            others = self.browser.fetch_json(self.base, self._api(
                f"mcs_repairmaterialorders?$select=mcs_code,_mcs_warehouse_value&$filter={quote(flt)}")).get("value", [])
            if others:
                lock = tr('这张工单已有其它借料单（{{codes}}），D365 锁定卖方/工厂/仓库与它们一致', codes=join(o.get("mcs_code") or "" for o in others[:3]))
                # 仓库要和它们一致：这张单的仓库还空着时就用它们的
                lock_wh = next((o["_mcs_warehouse_value"] for o in others if o.get("_mcs_warehouse_value")), "")
        whs = []
        if m.get("_mcs_factory_value"):
            wf = (f"statecode eq 0 and _mcs_factoryid_value eq {m['_mcs_factory_value']} and Microsoft.Dynamics.CRM."
                  "ContainValues(PropertyName='mcs_warehouselocationidentifier',PropertyValues=['2'])")
            whs = [{"id": w["mcs_warehouseid"], "label": f"{w.get('mcs_code') or ''} {w.get('mcs_name') or ''}".strip()}
                   for w in self.browser.fetch_json(self.base, self._api(
                       f"mcs_warehouses?$select=mcs_warehouseid,mcs_name,mcs_code&$orderby=mcs_code&$filter={quote(wf)}")).get("value", [])]
        f = lambda k: m.get(k + FV) or ""  # noqa: E731
        types = [o for o in self._options("mcs_type") if o["value"] != MAT_RETURN]  # 归还单不在这里建
        # 空着的字段按英国借料单通常的填法给默认值（界面上预先选好，保存时写入）
        eng = next((w["id"] for w in whs if MAT_DEFAULT_WAREHOUSE in w["label"]), "")
        defaults = {"type": MAT_BORROW, "orderreason": MAT_DEFAULT_REASON, "outbound": MAT_DEFAULT_OUTBOUND,
                    "warehouse_id": lock_wh if lock else eng}
        return {
            "id": mid, "code": m.get("mcs_code"), "status": f("mcs_orderstatus"), "status_code": st, "editable": editable,
            "type": m.get("mcs_type"), "types": types,
            "outbound_code": m.get("mcs_outboundmethod"), "outbounds": self._options("mcs_outboundmethod"),
            "defaults": defaults,
            "warehouse_lock": lock, "seller": f("_mcs_seller_value"), "factory": f("_mcs_factory_value"),
            "customer": f("_mcs_customer_value"), "outbound": f("mcs_outboundmethod"), "supply": f("mcs_supplymethod"),
            "costcenter": f("_mcs_costcenter_value"),
            "warehouse_id": m.get("_mcs_warehouse_value") or "", "warehouse": f("_mcs_warehouse_value"), "warehouses": whs,
            "orderreason": m.get("mcs_orderreason"), "orderreasons": self._options("mcs_orderreason"),
            "partial": m.get("mcs_acceptpartialshipment"), "partials": self._options("mcs_acceptpartialshipment"),
            "reason": m.get("mcs_reasonforapplication") or "",
            "sap_number": m.get("mcs_sapnumber") or "", "erp_status": f("mcs_synchronizationstatus"),
            "erp_message": m.get("mcs_erpmessage") or "", "approval_time": to_local(m.get("mcs_approvaltime")),
        }

    def save_material(self, mid: str, data: dict) -> dict:
        cur = self.material_form(mid)
        if not cur["editable"]:
            raise RuntimeError(tr('借料单 {{cur}} 当前状态为「{{cur2}}」，只有已创建或已拒绝时可以修改', cur=cur['code'], cur2=cur['status']))
        body: dict = {}
        if "reason" in data and (data["reason"] or "") != cur["reason"]:
            body["mcs_reasonforapplication"] = data["reason"] or None
        for key, attr, opts in (("type", "mcs_type", cur["types"]),
                                ("orderreason", "mcs_orderreason", cur["orderreasons"]),
                                ("outbound_code", "mcs_outboundmethod", cur["outbounds"]),
                                ("partial", "mcs_acceptpartialshipment", cur["partials"])):
            if data.get(key) not in (None, "") and int(data[key]) != cur[key]:
                if int(data[key]) not in [o["value"] for o in opts]:
                    raise RuntimeError(tr('选项不在 D365 的可选范围内'))
                body[attr] = int(data[key])
        wh = data.get("warehouse_id")
        if wh and wh != cur["warehouse_id"]:
            if cur["warehouse_lock"] and wh != cur["defaults"]["warehouse_id"]:
                raise RuntimeError(cur["warehouse_lock"])
            if wh not in [w["id"] for w in cur["warehouses"]]:
                raise RuntimeError(tr('这个仓库不属于借料单的发货工厂'))
            body["mcs_warehouse@odata.bind"] = f"/mcs_warehouses({wh})"
        if body:
            self.browser.fetch_json(self.base, self._api(f"mcs_repairmaterialorders({mid})"), method="PATCH",
                                    body=body, headers={"If-Match": "*"})
        return {"changed": len(body), "code": cur["code"]}

    def submit_material(self, mid: str) -> str:
        chk = self.material_check(mid)
        if chk["blockers"]:
            raise RuntimeError("；".join(chk["blockers"]))
        self.browser.fetch_json(self.base, self._api(f"mcs_repairmaterialorders({mid})"), method="PATCH",
                                body={"mcs_orderstatus": 20}, headers={"If-Match": "*"})
        return chk["code"]

    # ---------- 借料单变更：删减配件（同借料单上的「变更」和变更单上的「删除」「Submit Approval」） ----------
    # 只有已批准的借料单能变更（mcs_repairmaterialorder.js）；点「变更」先调 SCM 校验，再新建变更单，表头抄借料单的字段；
    # D365 后台（RepairMaterialOrderChangePostAsyncCreatePlugin）把借料单每一行抄进变更明细；要删的行点「删除」=
    # 明细「变更类型」= 2（单价清 0）；提交 = 变更订单状态改为 20，D365 随后发起 BPP 审批，批准后删掉这些行
    def material_change_info(self, mid: str) -> dict:
        """能不能申请变更、借料单上的配件行（已发货的不能删）、还没提交的变更单（有就接着用）。"""
        m = self.browser.fetch_json(self.base, self._api(
            f"mcs_repairmaterialorders({mid})?$select=mcs_code,mcs_orderstatus,mcs_shipmentstatus"))
        code = m.get("mcs_code") or ""
        blockers = []
        if m.get("mcs_orderstatus") != MATERIAL_APPROVED:
            blockers.append(tr('借料单 {{code}} 当前是「{{s}}」，D365 只允许已批准的借料单申请变更',
                               code=code, s=m.get("mcs_orderstatus" + FV) or m.get("mcs_orderstatus")))
        flt = f"_mcs_borroworder_value eq {mid} and statecode eq 0 and (mcs_changeorderstatus eq 10 or mcs_changeorderstatus eq 20)"
        draft = None
        for c in self.browser.fetch_json(self.base, self._api(
                f"mcs_repairmaterialorderchanges?$select=mcs_name,mcs_changeorderstatus,mcs_approvalstatus&$filter={quote(flt)}")).get("value", []):
            if c.get("mcs_changeorderstatus") == CHANGE_SUBMITTED:
                blockers.append(tr('借料单 {{code}} 已有变更单 {{no}} 在审批中，等审批完再申请', code=code, no=c.get("mcs_name")))
            else:
                cid = c["mcs_repairmaterialorderchangeid"]
                marked = [d.get("mcs_name") for d in self.get_all(
                    "mcs_repairmaterialorderchangedetails?$select=mcs_name,mcs_changetype"
                    f"&$filter={quote(f'_mcs_repairmaterialorderchange_value eq {cid}')}") if d.get("mcs_changetype")]
                draft = {"id": cid, "no": c.get("mcs_name") or "", "marked": marked}
        rows = self.get_all("mcs_serviceparts?$select=mcs_name,_mcs_part_value,mcs_partfullname,mcs_quantity,mcs_shipmentquantity"
                            f"&$filter={quote(f'_mcs_repairmaterialorderid_value eq {mid}')}&$orderby=mcs_name")
        lines = [{"line": r.get("mcs_name") or "", "part_no": str(_fv(r, "_mcs_part_value") or ""), "name": r.get("mcs_partfullname") or "",
                  "qty": r.get("mcs_quantity") or 0, "shipped": r.get("mcs_shipmentquantity") or 0,
                  "deletable": not r.get("mcs_shipmentquantity")} for r in rows]
        if not any(x["deletable"] for x in lines) and not blockers:
            blockers.append(tr('借料单 {{code}} 上的配件都已发货，不能再删减', code=code))
        return {"id": mid, "code": code, "status": str(m.get("mcs_orderstatus" + FV) or ""),
                "shipment": str(m.get("mcs_shipmentstatus" + FV) or ""), "blockers": blockers, "draft": draft, "lines": lines}

    def request_material_change(self, mid: str, lines: list[str], reason: str) -> dict:
        """申请变更借料单：删掉这几行（行号）。建变更单（或接着用还没提交的那张）→ 等 D365 生成明细 → 标「删除」→ 提交审批。"""
        info = self.material_change_info(mid)
        if info["blockers"]:
            raise RuntimeError("；".join(info["blockers"]))
        reason = (reason or "").strip()
        if not reason:
            raise RuntimeError(tr('请填写变更原因'))
        by_line = {x["line"]: x for x in info["lines"]}
        chosen = [by_line[n] for n in dict.fromkeys(lines or []) if n in by_line]
        if not chosen:
            raise RuntimeError(tr('请选择要删除的配件'))
        shipped = [x for x in chosen if not x["deletable"]]
        if shipped:
            raise RuntimeError(tr('已发货的配件不能删减：{{x}}', x=join(f"{x['line']} {x['name']}" for x in shipped)))
        if info["draft"]:
            cid, no = info["draft"]["id"], info["draft"]["no"]
            self.browser.fetch_json(self.base, self._api(f"mcs_repairmaterialorderchanges({cid})"), method="PATCH",
                                    body={"mcs_borrowchangereason": reason}, headers={"If-Match": "*"})
        else:
            # 同借料单「变更」按钮：先让 SCM 校验能不能变更
            res = self._action("mcs_repairmaterialchangeorderverifybyscmapi", {"data": json.dumps({"id": mid, "operatorType": "1"})})
            if isinstance(res, dict) and "Result" in res and not res.get("Result"):
                raise RuntimeError(tr('SCM 不允许变更：{{msg}}', msg=res.get("Description") or ""))
            body = self._change_header(mid, reason)
            c = self.browser.fetch_json(self.base, self._api("mcs_repairmaterialorderchanges?$select=mcs_repairmaterialorderchangeid,mcs_name"),
                                        method="POST", body=body, headers={"Prefer": "return=representation"})
            cid, no = c["mcs_repairmaterialorderchangeid"], c.get("mcs_name") or ""
        details = self._wait_change_details(cid)
        if not details:
            raise RuntimeError(tr('变更单 {{no}} 已建好，但 D365 还没生成变更明细；稍后再点一次「申请变更」会接着用这张单', no=no))
        det = {d.get("mcs_name"): d for d in details}
        # 接着用的变更单上已经标了删除 / 调减、这次又没选的行：提交后 D365 也会改它们，所以先让人确认
        extra = [n for n, d in det.items() if d.get("mcs_changetype") and n not in {x["line"] for x in chosen}]
        if extra:
            raise RuntimeError(tr('变更单 {{no}} 上这些行已标了删除或调减：{{x}}；要一起删就勾上，不删请到 D365 里处理', no=no, x=join(extra)))
        missing = [x for x in chosen if x["line"] not in det]
        if missing:
            raise RuntimeError(tr('变更单 {{no}} 的明细里没有这些行：{{x}}', no=no, x=join(x["line"] for x in missing)))
        for x in chosen:
            self.browser.fetch_json(self.base, self._api(f"mcs_repairmaterialorderchangedetails({det[x['line']]['mcs_repairmaterialorderchangedetailid']})"),
                                    method="PATCH", body={"mcs_changetype": CHANGE_DELETE, "mcs_price": 0}, headers={"If-Match": "*"})
        # 同变更单「Submit Approval」：变更订单状态改为提交，D365 随后发起 BPP 审批
        self.browser.fetch_json(self.base, self._api(f"mcs_repairmaterialorderchanges({cid})"), method="PATCH",
                                body={"mcs_changeorderstatus": CHANGE_SUBMITTED}, headers={"If-Match": "*"})
        h = self.browser.fetch_json(self.base, self._api(
            f"mcs_repairmaterialorderchanges({cid})?$select=mcs_name,mcs_changeorderstatus,mcs_approvalstatus"))
        return {"id": cid, "no": h.get("mcs_name") or no, "status": str(h.get("mcs_changeorderstatus" + FV) or ""),
                "approval": str(h.get("mcs_approvalstatus" + FV) or ""), "deleted": [f"{x['line']} {x['name']}" for x in chosen],
                "link": f"{self.base}/main.aspx?pagetype=entityrecord&etn=mcs_repairmaterialorderchange&id={cid}"}

    def _change_header(self, mid: str, reason: str) -> dict:
        """变更单表头：同借料单「变更」按钮，从借料单抄这些字段（空的不抄）。"""
        sel = ",".join(CHANGE_COPY_FIELDS + [f"_{k}_value" for k in CHANGE_COPY_LOOKUPS])
        m = self.browser.fetch_json(self.base, self._api(f"mcs_repairmaterialorders({mid})?$select={sel}"))
        body = {k: m[k] for k in CHANGE_COPY_FIELDS if m.get(k) is not None}
        for k, entity_set in CHANGE_COPY_LOOKUPS.items():
            v = m.get(f"_{k}_value")
            if v:
                body[f"{k}@odata.bind"] = f"/{entity_set}({v})"
        body.update({"mcs_borroworder@odata.bind": f"/mcs_repairmaterialorders({mid})",
                     "mcs_borrowchangereason": reason, "mcs_scraporder": False})
        return body

    def _wait_change_details(self, cid: str, tries: int = 30, gap: float = 2.0) -> list[dict]:
        """等 D365 后台生成变更明细（一般几秒），表头「明细已创建」为是且有明细才算好。"""
        for i in range(tries):
            h = self.browser.fetch_json(self.base, self._api(f"mcs_repairmaterialorderchanges({cid})?$select=mcs_isdetailcreate"))
            if h.get("mcs_isdetailcreate"):
                rows = self.get_all("mcs_repairmaterialorderchangedetails?$select=mcs_name,mcs_changetype"
                                    f"&$filter={quote(f'_mcs_repairmaterialorderchange_value eq {cid}')}")
                if rows:
                    return rows
            if i < tries - 1:
                time.sleep(gap)
        return []

    def progress_for(self, order_ids: list[str]) -> list[dict]:
        return [normalize_progress(r) for r in
                self._by_orders("mcs_serviceorderprocessingprogresses", PROGRESS_SELECT, "_mcs_serviceorder_value", order_ids)]

    def material_changes_for(self, mats: list[dict]) -> list[dict]:
        """这些借料单的变更单（BCG，含已完成 / 已取消的）和每张单上标了删除 / 调减的行。"""
        by_id = {m["id"]: m for m in mats}
        heads = self._by_orders("mcs_repairmaterialorderchanges", CHANGE_SELECT, "_mcs_borroworder_value", list(by_id))
        lines: dict[str, list] = {}
        for d in self._by_orders("mcs_repairmaterialorderchangedetails", CHANGE_DETAIL_SELECT, "_mcs_repairmaterialorderchange_value",
                                 [h["mcs_repairmaterialorderchangeid"] for h in heads]):
            if d.get("mcs_changetype"):
                lines.setdefault(d.get("_mcs_repairmaterialorderchange_value"), []).append(
                    {"line": d.get("mcs_name") or "", "type_code": d.get("mcs_changetype"), "type": str(_fv(d, "mcs_changetype")),
                     "qty": d.get("mcs_quantity") or 0, "new_qty": d.get("mcs_currentquantity") or 0,
                     "part_no": str(_fv(d, "_mcs_partid_value") or ""), "name": d.get("mcs_partname") or ""})
        return [normalize_change(h, by_id.get(h.get("_mcs_borroworder_value")) or {},
                                 sorted(lines.get(h["mcs_repairmaterialorderchangeid"], []), key=lambda x: x["line"])) for h in heads]

    def writeoffs_for(self, order_ids: list[str]) -> list[dict]:
        return [normalize_writeoff(r) for r in
                self._by_orders("mcs_partswriteoffdocs", WRITEOFF_SELECT, "_mcs_serviceorderid_value", order_ids)]

    # ---------- 配件核销（同 D365 工单上的「配件核销」：partswriteoff.html） ----------
    # 按钮只在「服务完工」显示，服务代理商模式不显示（PartsWriteOffEnableRule，非印度）；可核销的配件由
    # Service_GetServicePartListApi 给出，核销调 Service_PartsWriteOffApi，Type 1 = 免费核销，2 = 报单核销
    def _writeoff_rule(self, o: dict) -> str:
        if o.get("mcs_serviceordermode") == 20:
            return tr('服务代理商模式的工单不能在这里核销')
        if o.get("mcs_orderstatus") != 110:
            return tr('工单状态为「{{get}}」，D365 只允许「服务完工」后核销配件', get=o.get('mcs_orderstatus' + FV) or o.get('mcs_orderstatus'))
        return ""

    def writeoff_list(self, rid: str) -> dict:
        o = self._order_live(rid)
        res = self._action("Service_GetServicePartListApi", {"OrderId": rid})
        items = [{"id": x.get("Id"), "line": x.get("Code") or "", "part_no": x.get("PartCode") or "",
                  "name": x.get("PartName") or "", "qty": x.get("ConsumptionQty") or ""}
                 for x in (res.get("ServicePartInfoData") or [])]
        return {"order_no": o.get("mcs_ordernumber"), "blocker": self._writeoff_rule(o), "items": items}

    def writeoff(self, rid: str, part_ids: list[str], kind: int) -> int:
        if kind not in (1, 2):
            raise RuntimeError(tr('核销类型不对'))
        if not part_ids:
            raise RuntimeError(tr('请选择要核销的配件'))
        chk = self.writeoff_list(rid)
        if chk["blocker"]:
            raise RuntimeError(chk["blocker"])
        ok = {x["id"] for x in chk["items"]}
        bad = [x for x in part_ids if x not in ok]
        if bad:
            raise RuntimeError(tr('有配件已经不在 D365 的可核销列表里了，请刷新后重选'))
        self._action("Service_PartsWriteOffApi", {"PartsWriteOffParame": json.dumps(
            {"OrderId": rid, "ServicePartList": part_ids, "Type": str(kind)})})
        return len(part_ids)

    def materials_for(self, order_ids: list[str]) -> list[dict]:
        return [normalize_material(r) for r in
                self._by_orders("mcs_repairmaterialorders", MATERIAL_SELECT, "_mcs_serviceorderid_value", order_ids)]

    def _query(self, flt: str, order: str = "createdon desc", top: int = 0) -> list[dict]:
        sel = ",".join(SELECT) + (f"&$top={top}" if top else "")
        return self.get_all(f"{ENTITY_SET}?$select={sel}&$filter={quote(flt)}&$orderby={quote(order)}")

    def list_orders(self, since: datetime, sources: list[int]) -> list[dict]:
        flt = f"createdon ge {since.strftime('%Y-%m-%dT%H:%M:%SZ')}"
        if sources:
            flt += " and (" + " or ".join(f"mcs_ordersource eq {int(s)}" for s in sources) + ")"
        return self._query(flt)

    def by_ids(self, ids: list[str]) -> list[dict]:
        out = []
        for i in range(0, len(ids), 15):
            chunk = ids[i:i + 15]
            out += self._query(" or ".join(f"mcs_serviceorderid eq {x}" for x in chunk))
        return out

    def find(self, number: str) -> list[dict]:
        n = _q(number.strip())
        return self._query(f"mcs_ordernumber eq '{n}' or mcs_referencenumber eq '{n}'")

    def search(self, keyword: str) -> tuple[list[dict], bool]:
        """按机台号、服务订单号或 Udesk 工单号查全部来源的工单，返回（工单, 是否完全匹配）。
        先完全匹配（约 1 秒）；没有才按包含查（要扫全表，约 7 秒），最多 SEARCH_LIMIT 单。"""
        n = _q(keyword.strip())
        rows = self._query(" or ".join(f"{k} eq '{n}'" for k in SEARCH_FIELDS))
        if rows or len(n) < SEARCH_MIN_PARTIAL:
            return rows, True
        return self._query(" or ".join(f"contains({k},'{n}')" for k in SEARCH_FIELDS), top=SEARCH_LIMIT), False

    # ---------- 写入（规则与 D365 表单 mcs_serviceorder.js / dispatchuser.html 一致） ----------
    def _live(self, rid: str) -> dict:
        """写入前重新读一次订单的实时状态，避免用过期数据做判断。"""
        sel = "mcs_ordernumber,mcs_orderstatus,mcs_approvalstatus,_mcs_engineer_value,mcs_appointmenttime," \
              "mcs_appointmenttimechangenumber"
        return self.browser.fetch_json(self.base, self._api(f"{ENTITY_SET}({rid})?$select={sel}"))

    def _action(self, name: str, params: dict, headers: dict | None = None) -> dict:
        data = self.browser.fetch_json(self.base, self._api(name), method="POST", body=params, headers=headers)
        res = data.get("Result")
        if isinstance(res, str) and res.strip().startswith("{"):
            res = json.loads(res)
            if res.get("IsSuccess") is False:
                raise RuntimeError(res.get("Message") or res.get("ErrorMessage") or f"{name} 执行失败")
            return res
        return data

    def engineer_list(self, rid: str, keyword: str = "") -> list[dict]:
        """D365 派工对话框用的工程师列表（Service_GetEngineerListApi，只读）。"""
        res = self._action("Service_GetEngineerListApi", {"OrderId": rid, "FilterName": keyword, "AllowSelf": True})
        return [{"id": e.get("id"), "name": " ".join(str(e.get("name") or "").replace("#", " ").split()),
                 "jobcard": e.get("jobcard") or "", "network": e.get("Network") or "",
                 "skill": e.get("personnelskill") or ""} for e in res.get("EngineerData") or []]

    def assign_engineer(self, rid: str, person_id: str) -> str:
        """已创建 → 派工（Service_DispatchEngineerApi）；已派工/已接收 → 转派（Service_TransferEngineerApi）。"""
        cur = self._live(rid)
        code, no = cur.get("mcs_orderstatus"), cur.get("mcs_ordernumber")
        if cur.get("mcs_approvalstatus") in (20, 81, 90, 110, 130):
            raise RuntimeError(tr('{{no}} 正在审批中，D365 不允许转派', no=no))
        if code == 10:
            action, verb = "Service_DispatchEngineerApi", "派工"
        elif code in (20, 70):
            if (cur.get("_mcs_engineer_value") or "").lower() == person_id.lower():
                raise RuntimeError(tr('{{no}} 已经派给这位工程师了', no=no))
            action, verb = "Service_TransferEngineerApi", "转派"
        else:
            raise RuntimeError(tr('{{no}} 当前状态为「{{get}}」，D365 只允许在已创建/已派工/已接收时派工或转派', no=no, get=cur.get('mcs_orderstatus' + FV)))
        self._action(action, {"DispatchParame": json.dumps({"personid": person_id, "orderid": rid})})
        return verb

    def set_appointment(self, rid: str, local_dt: datetime) -> None:
        """改预约上门时间：D365 表单只允许「已创建」状态修改（CC 角色除外），并累加修改次数。"""
        cur = self._live(rid)
        if cur.get("mcs_orderstatus") != 10:
            raise RuntimeError(tr('{{get}} 当前状态为「{{get2}}」，D365 只允许在「已创建」时修改预约上门时间，请在 D365 里由 CC 修改', get=cur.get('mcs_ordernumber'), get2=cur.get('mcs_orderstatus' + FV)))
        body = {"mcs_appointmenttime": local_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        if cur.get("mcs_appointmenttime"):
            body["mcs_appointmenttimechangenumber"] = int(cur.get("mcs_appointmenttimechangenumber") or 0) + 1
        self.browser.fetch_json(self.base, self._api(f"{ENTITY_SET}({rid})"), method="PATCH", body=body,
                                headers={"If-Match": "*"})


PART_SELECT = [
    "mcs_servicepartid", "_mcs_serviceorder_value", "_mcs_part_value", "mcs_partfullname", "mcs_quantity",
    "mcs_confirmquantity", "mcs_remainingquantity", "mcs_consumptionquantity", "mcs_ischarge", "mcs_price",
    "mcs_discount", "mcs_totalamount", "_mcs_repairmaterialorderid_value", "_mcs_partswriteoffdocid_value",
    "_mcs_retunorderid_value", "createdon", "modifiedon", "mcs_shipmentquantity",
]
MATERIAL_SELECT = [
    "mcs_repairmaterialorderid", "_mcs_serviceorderid_value", "mcs_code", "mcs_type", "mcs_orderstatus",
    "mcs_returnmaterialstatus", "mcs_shipmentstatus", "_mcs_borroworder_value", "mcs_orderreason",
    "createdon", "modifiedon", "mcs_sapnumber", "mcs_synchronizationstatus", "mcs_erpmessage",
    "mcs_materialdocnumber", "mcs_approvaltime", "_mcs_warehouse_value",
]
WRITEOFF_SELECT = ["mcs_partswriteoffdocid", "_mcs_serviceorderid_value", "mcs_code", "mcs_type", "mcs_erpordercode",
                   "mcs_synchronizationstatus", "mcs_erpmessage", "_mcs_repairmaterialorderid_value", "createdon"]
# 借料单变更单（BCG）：变更订单状态 10 创建 / 20 提交 / 30 已完成 / 40 已取消 / 50 已作废；mcs_scraporder 是 = 作废整张借料单
IMAGE_EXTS = {"jpg", "jpeg", "png", "gif", "bmp", "webp", "heic"}  # 附件里当照片显示的扩展名
IMAGE_SIGNATURES = ((b"\xff\xd8\xff", "jpg"), (b"\x89PNG\r\n\x1a\n", "png"))  # 能上传的照片按文件头认；别的格式界面先转成 JPG
MAX_PHOTO_BYTES = 10 << 20
ORDER_TYPE_REPAIR, TRAVEL_SELF_DRIVING = 30, 30  # mcs_ordertype 维修 / mcs_travelmode 自驾
# D365 附件页每张工单都能选的类型（另有 000 未分类，不给选）；维修单、自驾的另加，见 file_rules
FILE_TYPES_ALWAYS = ("001", "002", "003", "006", "009", "011", "015", "017", "100", "101")
# 类型的标准英文名（D365 附件页改类型、App 上传时用作文件名）。006 / 009 / 015 没查到标准名，改成这几类时保留原文件名
FILE_TYPE_EN = {"001": "Nameplate number", "002": "Whole machine far shot", "003": "Working hours photo",
                "004": "Fault recent photography", "005": "Fault distant photo", "007": "Mileage photo before departure",
                "008": "Mileage photo upon arrival", "011": "Other photos", "017": "Man machine group photo",
                "100": "Completion Certificate", "101": "Electronic Work Order"}

CHANGE_SELECT = ["mcs_repairmaterialorderchangeid", "mcs_name", "_mcs_borroworder_value", "mcs_changeorderstatus", "mcs_approvalstatus",
                 "mcs_borrowchangereason", "mcs_scraporder", "mcs_synchronizationstatus", "createdon", "modifiedon", "_ownerid_value"]
CHANGE_DETAIL_SELECT = ["_mcs_repairmaterialorderchange_value", "mcs_name", "mcs_changetype", "mcs_quantity", "mcs_currentquantity",
                        "_mcs_partid_value", "mcs_partname"]
PROGRESS_SELECT = ["mcs_serviceorderprocessingprogressid", "_mcs_serviceorder_value", "mcs_name", "mcs_processingprogress",
                   "mcs_processingtime", "createdon", "_ownerid_value", "statecode"]
# mcs_repairmaterialorder.mcs_type：10 向事业部领料 · 20 向子公司借料 · 30 归还单 · 40 向子公司领料 · 50 向寄售库领料
MAT_BORROW, MAT_RETURN = 20, 30

# 查配件价格（mcs_QueryPartPriceListApi）：英国销售组织 2O00（mcs_erpsalesareapara）、英镑；
# type 1 价格类型价（mcs_partpriceforpricetype）、2 渠道价（mcs_partpriceforchannel）、3 客户组价（mcs_partpriceforcustomergroup）
PRICE_SALES_ORG, PRICE_CURRENCY = "afffcf08-3e0c-ef11-9f89-6045bd8b7edb", "GBP"
PRICE_KINDS = (1, 2, 3)
MAT_EDITABLE = (10, 40)  # 已创建、已拒绝：还没提交，可以改借料单信息、移出配件
MAT_CANCELLED = 60  # 已取消：D365 取消借料单后配件仍挂在单上，不算待申请，要移出才能重新申请
# 借料单空着时的默认填法（英国：订单原因 紧急备件、出库方式 子公司出库、仓库 England Parts WH）
MAT_DEFAULT_REASON = 803750001
MAT_DEFAULT_OUTBOUND = 10
MAT_DEFAULT_WAREHOUSE = "England Parts"
# 这些工单状态下不允许改配件消耗：已取消、提交审批、服务完工、远程完工、异常完工
CONSUMPTION_LOCKED = {15, 105, 110, 130, 140}


def _fv(rec: dict, k: str):
    return rec.get(k + FV) or (rec.get(k) if rec.get(k) is not None else "")


def _part_label(p: dict) -> str:
    return f"{p['part_no']} {p['name']}".strip()


def normalize_part(r: dict) -> dict:
    return {
        "id": r["mcs_servicepartid"], "order_d365_id": r.get("_mcs_serviceorder_value") or "",
        "part_no": _fv(r, "_mcs_part_value"), "name": r.get("mcs_partfullname") or "",
        "quantity": r.get("mcs_quantity") or 0, "confirm_qty": r.get("mcs_confirmquantity") or 0,
        "remaining_qty": r.get("mcs_remainingquantity") or 0, "consumption_qty": r.get("mcs_consumptionquantity") or 0,
        "writeoff_doc": str(_fv(r, "_mcs_partswriteoffdocid_value") or ""),
        "return_order": str(_fv(r, "_mcs_retunorderid_value") or ""),
        "is_charge": int(bool(r.get("mcs_ischarge"))),
        "price": r.get("mcs_price") or 0, "discount": r.get("mcs_discount") or 0,
        "total": r.get("mcs_totalamount") or 0, "total_text": str(_fv(r, "mcs_totalamount")),
        "material_id": r.get("_mcs_repairmaterialorderid_value") or "",
        "material_code": _fv(r, "_mcs_repairmaterialorderid_value"),
        "created": to_local(r.get("createdon")), "modified": to_local(r.get("modifiedon")),
        # 这一行实际发了多少（D365「发货数量」）：借料单部分发货时，看出哪个配件发了、哪个没发；还没发货是空
        "shipped_qty": r.get("mcs_shipmentquantity"),
    }


def normalize_writeoff(r: dict) -> dict:
    return {"id": r["mcs_partswriteoffdocid"], "order_d365_id": r.get("_mcs_serviceorderid_value") or "",
            "code": r.get("mcs_code") or "", "type": str(_fv(r, "mcs_type") or ""), "erp_code": r.get("mcs_erpordercode") or "",
            "erp_status": str(_fv(r, "mcs_synchronizationstatus") or ""), "erp_message": (r.get("mcs_erpmessage") or "")[:500],
            "material_code": str(_fv(r, "_mcs_repairmaterialorderid_value") or ""), "created": to_local(r.get("createdon"))}


def normalize_progress(r: dict) -> dict:
    return {"id": r["mcs_serviceorderprocessingprogressid"], "order_d365_id": r.get("_mcs_serviceorder_value") or "",
            "code": r.get("mcs_name") or "", "text": r.get("mcs_processingprogress") or "",
            "time": to_local(r.get("mcs_processingtime") or r.get("createdon")), "owner": str(_fv(r, "_ownerid_value") or "")}


def normalize_change(r: dict, mat: dict, lines: list[dict]) -> dict:
    return {"id": r["mcs_repairmaterialorderchangeid"], "order_d365_id": mat.get("order_d365_id") or "",
            "material_id": r.get("_mcs_borroworder_value") or "", "material_code": mat.get("code") or str(_fv(r, "_mcs_borroworder_value") or ""),
            "no": r.get("mcs_name") or "", "status_code": r.get("mcs_changeorderstatus"), "status": str(_fv(r, "mcs_changeorderstatus")),
            "approval": str(_fv(r, "mcs_approvalstatus")), "scrap": int(bool(r.get("mcs_scraporder"))),
            "sync_status": str(_fv(r, "mcs_synchronizationstatus")), "reason": r.get("mcs_borrowchangereason") or "",
            "owner": str(_fv(r, "_ownerid_value")), "created": to_local(r.get("createdon")), "modified": to_local(r.get("modifiedon")),
            "lines": json.dumps(lines, ensure_ascii=False)}


def normalize_material(r: dict) -> dict:
    return {
        "id": r["mcs_repairmaterialorderid"], "order_d365_id": r.get("_mcs_serviceorderid_value") or "",
        "code": r.get("mcs_code") or "", "type_code": r.get("mcs_type"), "type": _fv(r, "mcs_type"),
        "status_code": r.get("mcs_orderstatus"), "status": _fv(r, "mcs_orderstatus"),
        "return_code": r.get("mcs_returnmaterialstatus"), "return_status": _fv(r, "mcs_returnmaterialstatus"),
        "shipment": _fv(r, "mcs_shipmentstatus"), "borrow_id": r.get("_mcs_borroworder_value") or "",
        "borrow_code": _fv(r, "_mcs_borroworder_value"), "reason": _fv(r, "mcs_orderreason"),
        "created": to_local(r.get("createdon")), "modified": to_local(r.get("modifiedon")),
        # 审批后同步到 ERP：ERP 文档编号、同步状态（待同步 / 同步成功 / 同步失败 / 同步中）、ERP 消息
        "sap_number": r.get("mcs_sapnumber") or "", "erp_status": _fv(r, "mcs_synchronizationstatus"),
        "erp_message": (r.get("mcs_erpmessage") or "")[:500], "material_doc": r.get("mcs_materialdocnumber") or "",
        "approval_time": to_local(r.get("mcs_approvaltime")), "warehouse": _fv(r, "_mcs_warehouse_value"),
    }


def normalize(rec: dict) -> dict:
    """D365 记录 → 本地 orders 表字段。"""
    f = lambda k: rec.get(k + FV) or (rec.get(k) if rec.get(k) is not None else "")  # noqa: E731
    contact = " ".join(x for x in (rec.get("mcs_equipmentcontact1"), rec.get("mcs_equipmentcontacttel")) if x)
    created = to_local(rec.get("mcs_customerordertime") or rec.get("createdon"))
    code = rec.get("mcs_orderstatus")
    return {
        "d365_id": rec["mcs_serviceorderid"],
        "service_order_no": rec.get("mcs_ordernumber") or "",
        "udesk_no": rec.get("mcs_referencenumber") or "",
        "order_type": f("mcs_ordertype"),
        "day": created[:10],
        "customer": f("_mcs_customer_value"),
        "serial": rec.get("mcs_equipmentno") or "",
        "model": rec.get("mcs_equipmentmodel") or "",
        "problem": rec.get("mcs_orderdescription") or "",
        "engineer": " ".join(str(f("_mcs_engineer_value")).replace("#", " ").split()),
        "d365_status": f("mcs_orderstatus"),
        "d365_status_code": code,
        "status": local_status(code),
        "appointment": to_local(rec.get("mcs_appointmenttime")),
        "dispatch_time": to_local(rec.get("mcs_dispatchdate")),
        "setoff_time": to_local(rec.get("mcs_setofftime")),
        "arrival_time": to_local(rec.get("mcs_actualarrivaldate")),
        "complete_time": to_local(rec.get("mcs_onsitecompletiondate")),
        "address": rec.get("mcs_equipmentlocation") or "",
        "contact": contact,
        "network": f("_mcs_networkid_value"),
        "warranty": f("mcs_warrantystatus"),
        "source": f("mcs_ordersource"),
        "d365_json": json.dumps(rec, ensure_ascii=False),
    }
