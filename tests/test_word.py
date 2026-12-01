"""电子工单（服务订单 Word）。运行：python -m unittest discover tests"""
import base64
import json
import unittest
from unittest import mock

from backend.d365 import D365, FV, WORD_JS, node_hours


class ServiceOrderWord(unittest.TestCase):
    def d365(self, result):
        browser = mock.Mock()
        browser.eval_d365.return_value = result
        return D365(browser, lambda: {"d365_url": "https://x.crm4.dynamics.com"}), browser

    def test_returns_file_generated_in_d365_page(self):
        d, browser = self.d365({"name": "2611013263.docx", "b64": base64.b64encode(b"PK-docx").decode()})
        name, data = d.service_order_word("{86368B18-059F-490D-959D-42DB8E3A7634}")
        self.assertEqual((name, data), ("2611013263.docx", b"PK-docx"))
        base, js, arg = browser.eval_d365.call_args[0]
        self.assertIs(js, WORD_JS)
        self.assertEqual(arg, ["86368b18-059f-490d-959d-42db8e3a7634"], "D365 id 去掉花括号、转小写")

    def test_error_from_page_is_raised(self):
        d, _ = self.d365({"error": "D365 里这单没有电子工单模板"})
        with self.assertRaisesRegex(RuntimeError, "没有电子工单模板"):
            d.service_order_word("abc")

    def test_uses_d365_own_template_action(self):
        # 和 D365 表单「服务完工 → 电子工单」一样：同一个动作、同一个 ActionName、D365 自己的脚本库
        self.assertIn("ms_GenerateFileTemplateData", WORD_JS)
        self.assertIn("ServiceOrderTemplate", WORD_JS)
        self.assertIn("/WebResources/mcs_/CommonCore/Scripts/", WORD_JS)


class FindParts(unittest.TestCase):
    def test_batch_lookup_keeps_input_order_and_lists_missing(self):
        # 添加配件时批量加：按完整物料号一次查 D365，查到的按输入顺序返回，没查到的单独列出
        from backend.api import Api
        rows = [{"mcs_partid": "id-b", "mcs_name": "B222100000640", "mcs_partname": "Filter"},
                {"mcs_partid": "id-a", "mcs_name": "A820101", "mcs_partname": "Seal"},
                {"mcs_partid": "id-x", "mcs_name": "X1", "mcs_partname": "Old", "mcs_deleteflag": True}]
        browser = mock.Mock()
        browser.fetch_json.return_value = {"value": rows}
        api = Api.__new__(Api)
        api._d365 = D365(browser, lambda: {"d365_url": "https://x.crm4.dynamics.com"})
        r = api.find_parts(["a820101", "NOPE1", "B222100000640", "X1"])
        self.assertEqual([p["no"] for p in r["found"]], ["A820101", "B222100000640"])
        self.assertEqual(r["found"][0], {"id": "id-a", "no": "A820101", "name": "Seal"})
        self.assertEqual(r["missing"], ["NOPE1", "X1"], "D365 里已删除的物料也算没找到")
        self.assertEqual(browser.fetch_json.call_count, 1, "25 个以内一次查完")


class PartShipment(unittest.TestCase):
    def test_line_shipped_quantity_is_synced(self):
        # 借料单部分发货时要看出每行发了没有：同步 D365 服务配件的「发货数量」
        from backend.d365 import PART_SELECT, normalize_part
        self.assertIn("mcs_shipmentquantity", PART_SELECT)
        base = {"mcs_servicepartid": "p1", "mcs_confirmquantity": 3}
        self.assertEqual(normalize_part({**base, "mcs_shipmentquantity": 1})["shipped_qty"], 1)
        self.assertIsNone(normalize_part(base)["shipped_qty"], "还没发货是空，不当成 0 件")


class OtherFees(unittest.TestCase):
    def d365(self, order_status=70):
        browser = mock.Mock()
        browser.fetch_json.side_effect = lambda base, url, **kw: (
            {"mcs_orderstatus": order_status, "mcs_ordernumber": "2611000001"} if "$select=mcs_ordernumber" in url
            else {"mcs_name": "Mileage fee", "mcs_amount": 82.5})
        return D365(browser, lambda: {"d365_url": "https://x.crm4.dynamics.com"}), browser

    def test_add_fee_sends_type_quantity_and_lets_d365_price_it(self):
        d, browser = self.d365()
        r = d.add_other_fees("so1", [{"fee": {"id": "f1", "code": "YSM", "name_en": "Mileage fee"}, "qty": 110, "description": ""}])
        self.assertEqual([a["code"] for a in r["added"]], ["YSM"])
        body = browser.fetch_json.call_args_list[-1].kwargs["body"]
        self.assertEqual(body["mcs_otherfee@odata.bind"], "/mcs_otherfees(f1)")
        self.assertEqual((body["mcs_quantity"], body["mcs_name"]), (110, "Mileage fee"))
        self.assertNotIn("mcs_price", body, "单价由 D365 按价格表算")

    def test_fees_only_between_dispatch_and_onsite_completion(self):
        # 同 D365「其他费用」子表的新建按钮：已派工之后、现场完工及以前
        for st in (10, 20, 105, 110):
            d, _ = self.d365(st)
            with self.assertRaises(RuntimeError):
                d.add_other_fees("so1", [{"fee": {"id": "f1", "code": "YSS"}, "qty": 1}])

    def test_add_with_own_price_patches_price_after_create(self):
        # 填了单价：先建（D365 按价格表定价），再把单价改成填的（同在 D365 表单里改单价）
        d, browser = self.d365()
        browser.fetch_json.side_effect = lambda base, url, **kw: (
            {"mcs_orderstatus": 70, "mcs_ordernumber": "2611000001"} if "$select=mcs_ordernumber" in url
            else {"mcs_serviceotherfeeid": "of1", "mcs_name": "Mileage fee", "mcs_amount": 82.5})
        d.add_other_fees("so1", [{"fee": {"id": "f1", "code": "YSM", "name_en": "Mileage fee"}, "qty": 110, "price": 0.9}])
        last = browser.fetch_json.call_args_list[-1]
        self.assertIn("mcs_serviceotherfees(of1)", last.args[1])
        self.assertEqual((last.kwargs["method"], last.kwargs["body"]), ("PATCH", {"mcs_price": 0.9}))

    def test_update_quantity_and_price_until_service_completion(self):
        # 同 D365 费用表单：没取消、服务完工之前可以改数量和单价，金额由 D365 重算
        d, browser = self.d365(100)  # 现场完工也能改
        d.update_other_fee("so1", "of1", qty=3, price=120)
        last = browser.fetch_json.call_args_list[-1]
        self.assertIn("mcs_serviceotherfees(of1)", last.args[1])
        self.assertEqual((last.kwargs["method"], last.kwargs["body"]), ("PATCH", {"mcs_quantity": 3.0, "mcs_price": 120.0}))
        d.update_other_fee("so1", "of1", price=0)
        self.assertEqual(browser.fetch_json.call_args_list[-1].kwargs["body"], {"mcs_price": 0.0})
        for st in (15, 105, 110):
            d, browser = self.d365(st)
            with self.assertRaises(RuntimeError):
                d.update_other_fee("so1", "of1", qty=2)
            self.assertFalse(any(c.kwargs.get("method") == "PATCH" for c in browser.fetch_json.call_args_list))
        d, browser = self.d365()
        d.update_other_fee("so1", "of1", is_charge=True)  # 是否收费同 D365 表单可以改
        self.assertEqual(browser.fetch_json.call_args_list[-1].kwargs["body"], {"mcs_ischarge": True})
        d, _ = self.d365()
        for kw in ({"qty": 0}, {"price": -1}):
            with self.assertRaises(RuntimeError):
                d.update_other_fee("so1", "of1", **kw)


class Nodes(unittest.TestCase):
    @staticmethod
    def ev(*pairs):
        from datetime import datetime, timezone
        return [(c, datetime.fromisoformat(f"2026-11-{t}").replace(tzinfo=timezone.utc)) for c, t in pairs]

    def test_travel_and_work_with_pause_repair(self):
        # 真实工单：出发 09:05 → 到达 10:16（路途 1.18），到达 → 暂停维修 12:01、再到达 16:55 → 现场完工 17:29（现场 1.75 + 0.57）
        r = node_hours(self.ev((20, "20T08:00"), (70, "20T08:10"), (75, "20T09:05"), (90, "20T10:16"), (96, "20T12:01"),
                               (90, "20T16:55"), (100, "20T17:29"), (105, "30T15:26")))
        self.assertEqual((r["travel_hours"], r["work_hours"], r["trips"], r["open"]), (1.18, 2.32, 1, ""))

    def test_second_visit_adds_up_and_open_leg_not_counted(self):
        # 第一次去了现场暂停维修，过几天再出发：两段路途、两段现场都累加
        r = node_hours(self.ev((75, "06T10:23"), (90, "06T10:50"), (96, "06T11:09"), (75, "13T09:23"), (90, "13T11:42"), (100, "13T13:43")))
        self.assertEqual((r["travel_hours"], r["work_hours"], r["trips"]), (2.77, 2.33, 2))
        r = node_hours(self.ev((75, "01T08:00"), (90, "01T09:30")))  # 还在现场
        self.assertEqual((r["travel_hours"], r["work_hours"], r["open"]), (1.5, 0, "work"))
        r = node_hours(self.ev((75, "01T08:00"), (73, "01T08:30")))  # 暂停出发：路途到暂停为止
        self.assertEqual((r["travel_hours"], r["open"]), (0.5, ""))

    def test_order_nodes_reads_status_changes_and_skips_repeated_taps(self):
        browser = mock.Mock()
        browser.fetch_json.side_effect = lambda base, url, **kw: (
            {"mcs_customerordertime": "2026-12-01T10:26:01Z"} if "mcs_customerordertime" in url else {"value": [
                {"mcs_orderstatus": 75, "createdon": "2026-12-01T10:48:49Z", "_mcs_operator_value" + FV: "Ryan"},
                {"mcs_orderstatus": 75, "createdon": "2026-12-01T10:49:20Z"},  # App 连点两次
                {"mcs_orderstatus": 90, "createdon": "2026-12-01T12:06:07Z"},
                {"mcs_orderstatus": 100, "createdon": "2026-12-01T14:42:11Z"}]})
        r = D365(browser, lambda: {"d365_url": "https://x.crm4.dynamics.com"}).order_nodes("so1")
        self.assertEqual([n["name"] for n in r["nodes"]], ["客户下单", "已出发", "已到达", "现场完工"])
        self.assertEqual(r["nodes"][1]["operator"], "Ryan")
        self.assertEqual((r["travel_hours"], r["work_hours"]), (1.29, 2.6))


class FaultCodes(unittest.TestCase):
    PATH = [{"code": "STH100000060", "name_en": "Telehandler", "name_zh": "伸缩臂叉车主体"},
            {"code": "STH011392814", "name_en": "Electrical System", "name_zh": "电气系统"},
            {"code": "STH010519457", "name_en": "Layout of boom electrical wiring harness components", "name_zh": ""},
            {"code": "140529000066B", "name_en": "Wire Pull Sensor", "name_zh": ""}]

    def d365(self, blocker=""):
        browser = mock.Mock()
        browser.fetch_json.return_value = {"mcs_serviceorderfaultcodeid": "fc1", "mcs_name": "FC1"}
        d = D365(browser, lambda: {"d365_url": "https://x.crm4.dynamics.com"})
        d.fault_options = mock.Mock(return_value={"blocker": blocker, "product_group": "pg1"})
        d._action = mock.Mock(return_value={})
        return d, browser

    def test_writes_sis_path_like_engineer_app_and_matches_repair_code(self):
        # 同 D365 里来源为 sis 的记录：部位编号 + 英文名，来源 sis；建好后按处理方式匹配维修代码（同 D365 表单）
        d, browser = self.d365()
        r = d.add_fault_code("so1", {"path": self.PATH, "mode": "m1", "attribution": "10", "handling": "2", "description": "Loose section"})
        body = browser.fetch_json.call_args.kwargs["body"]
        self.assertEqual((body["mcs_source"], body["mcs_whetherfromsis"]), ("sis", True))
        self.assertEqual((body["mcs_locationcode4"], body["mcs_locationname4"]), ("140529000066B", "Wire Pull Sensor"))
        self.assertEqual((body["mcs_faultattribution"], body["mcs_handlingmethod"]), (10, 2))
        self.assertEqual(body["mcs_faultphenomenon@odata.bind"], "/mcs_faultphenomenons(m1)")
        name, params = d._action.call_args.args
        data = json.loads(params["Data"])
        self.assertEqual(name, "Service_ServiceOrderFaultCodeApi")
        self.assertEqual((data["mcs_productid"], data["mcs_parentmaterialcode"], data["mcs_parentIndex"], data["joinName"]),
                         ("140529000066B", "STH010519457", 3, "mcs_cleanworkcode"))
        self.assertEqual((r["no"], r["repair_code_matched"]), ("FC1", True))

    def test_needs_at_least_system_level_and_allowed_status(self):
        d, _ = self.d365()
        with self.assertRaises(RuntimeError):
            d.add_fault_code("so1", {"path": self.PATH[:1], "mode": "m1", "attribution": "1", "handling": "2"})
        d, browser = self.d365(blocker="不允许")
        with self.assertRaisesRegex(RuntimeError, "不允许"):
            d.add_fault_code("so1", {"path": self.PATH, "mode": "m1", "attribution": "1", "handling": "2"})
        browser.fetch_json.assert_not_called()

    def test_sis_structure_nodes(self):
        from backend.sis import Sis
        s = Sis(browser=None, get_settings=lambda: {})
        tree = {"equipmentJson": {"bomTree": [
            {"id": 1, "partCode": "STH100000060", "partVersion": "A.B.7", "belongLevel": 1, "partName": "伸缩臂叉车主体", "enPartName": "Telehandler", "childrenFlag": True},
            {"id": 2, "partCode": "STH011392814", "partVersion": "A.A-1.3", "belongLevel": 2, "partName": "电气系统", "enPartName": "Electrical System", "childrenFlag": ""}]}}
        with mock.patch.object(Sis, "_form", return_value=tree):
            nodes = s.structure("TH1440CF0830")
        self.assertEqual([(n["code"], n["level"], n["name_en"]) for n in nodes],
                         [("STH100000060", 1, "Telehandler"), ("STH011392814", 2, "Electrical System")])
        with mock.patch.object(Sis, "_form", return_value=[]) as f:
            self.assertEqual(s.children("TH1440CF0830", nodes[1]), [])
        sent = f.call_args.args[1]
        self.assertEqual((sent["partCode"], sent["parentPartVersion"], sent["id"], sent["belongLevel"]), ("STH011392814", "A.A-1.3", "2", 2))
