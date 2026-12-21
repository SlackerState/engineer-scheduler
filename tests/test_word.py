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
        # 名称同工程师 App：其他费用名称中 / 英三份都写费用类型的英文名（D365 列表和服务报告显示的是它）
        self.assertEqual([body[k] for k in ("mcs_othername", "mcs_othername_1033", "mcs_othername_2052")], ["Mileage fee"] * 3)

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


    def fees_d365(self, order_status=70):
        rows = [{"mcs_serviceotherfeeid": "a", "_mcs_otherfee_value" + FV: "YSST", "mcs_name": "009010", "mcs_othername": "Travel fee",
                 "mcs_othername_1033": "Travel fee", "mcs_othername_2052": "Travel fee", "mcs_otherfee": {"mcs_feename_1033": "Travel fee"}},
                {"mcs_serviceotherfeeid": "b", "_mcs_otherfee_value" + FV: "YSS", "mcs_name": "009030",
                 "mcs_otherfee": {"mcs_feename": "服务标准工时费", "mcs_feename_1033": "Service standard working hours fee"}},
                {"mcs_serviceotherfeeid": "c", "_mcs_otherfee_value" + FV: "YSM", "mcs_name": "009040", "mcs_othername": "里程费",
                 "mcs_othername_1033": "Mileage fee", "mcs_othername_2052": "里程费", "mcs_otherfee": {"mcs_feename": "里程费", "mcs_feename_1033": "Mileage fee"}}]
        browser = mock.Mock()
        browser.fetch_json.side_effect = lambda base, url, **kw: (
            {"mcs_orderstatus": order_status, "mcs_ordernumber": "2611000001"} if "$select=mcs_ordernumber" in url
            else {"value": rows} if "mcs_serviceotherfees?" in url else {})
        return D365(browser, lambda: {"d365_url": "https://x.crm4.dynamics.com"}), browser

    def test_fee_name_never_shows_line_number_and_flags_wrong_names(self):
        d, _ = self.fees_d365()
        fees = d.other_fees("so1")
        self.assertEqual([(f["name_en"], f["name_wrong"]) for f in fees],
                         [("Travel fee", False), ("Service standard working hours fee", True), ("Mileage fee", True)])
        self.assertEqual(fees[1]["name_zh"], "Service standard working hours fee", "名称空着时显示费用类型的英文名，不显示行号 009030")

    def test_fix_names_writes_english_name_to_all_three_fields(self):
        d, browser = self.fees_d365()
        self.assertEqual(d.fix_other_fee_names("so1"), ["YSS Service standard working hours fee", "YSM Mileage fee"])
        patches = [(c.args[1].split("/v9.2/")[1], c.kwargs["body"]) for c in browser.fetch_json.call_args_list if c.kwargs.get("method") == "PATCH"]
        self.assertEqual(patches, [
            ("mcs_serviceotherfees(b)", dict.fromkeys(("mcs_othername", "mcs_othername_1033", "mcs_othername_2052"), "Service standard working hours fee")),
            ("mcs_serviceotherfees(c)", dict.fromkeys(("mcs_othername", "mcs_othername_1033", "mcs_othername_2052"), "Mileage fee"))])
        d, browser = self.fees_d365(110)  # 服务完工后同改数量一样不能改
        with self.assertRaises(RuntimeError):
            d.fix_other_fee_names("so1")
        self.assertFalse(any(c.kwargs.get("method") == "PATCH" for c in browser.fetch_json.call_args_list))


class OrderFiles(unittest.TestCase):
    def test_reads_all_pages_and_marks_photos(self):
        pages = {1: [{"ID": "b", "Name": "Whole machine far shot.JPG", "Type": "002", "UserName": "a@x.com",
                      "CreateTime": "2026-05-18T08:11:02.5266667", "FileUrl": "https://blob/b?sig=1", "FileSize": "104 KB"}],
                 2: [{"ID": "a", "Name": "report.pdf", "Type": "101", "CreateTime": "2026-05-18T08:10:00", "FileUrl": "https://blob/a?sig=1"}]}
        browser = mock.Mock()
        browser.fetch_json.side_effect = lambda base, url, method=None, body=None, **kw: {
            "Result": json.dumps({"CurrentPage": body["Page"], "TotalCount": 2, "Results": pages.get(body["Page"], [])})}
        d = D365(browser, lambda: {"d365_url": "https://x.crm4.dynamics.com"})
        with mock.patch("backend.d365.to_local", side_effect=lambda ts: "local " + ts):
            files = d.order_files("so1")
        self.assertEqual([(f["id"], f["image"], f["time"]) for f in files],
                         [("a", False, "local 2026-05-18T08:10:00Z"), ("b", True, "local 2026-05-18T08:11:02.5266667Z")],
                         "按上传时间先后，照片按扩展名认，时间按 UTC 转本机时间")
        self.assertEqual([c.kwargs["body"] for c in browser.fetch_json.call_args_list],
                         [{"EntityID": "so1", "EntityName": "mcs_serviceorder", "Page": p} for p in (1, 2)])
        self.assertTrue(all(c.kwargs["method"] == "POST" and c.args[1].endswith("/mcs_QueryUploadFile") for c in browser.fetch_json.call_args_list))


class FileTypes(unittest.TestCase):
    def d365(self, status=100, order_type=30, travel=20, applies=True):
        files = [{"ID": "a", "Name": "WorkPal_Far_shot_1.JPG", "Type": "011"}, {"ID": "b", "Name": "1779.png", "Type": "000"},
                 {"ID": "c", "Name": "Whole machine far shot.jpg", "Type": "002"}]
        sent = []

        def fetch(base, url, method=None, body=None, **kw):
            if url.endswith("/mcs_UpdateUploadFileType"):
                sent.append(body)
                for f in files:
                    if applies and f["ID"] in json.loads(body["IDs"]):
                        f.update(Type=body["Type"], Name=body["FileName"])
                return {}
            if url.endswith("/mcs_QueryUploadFile"):
                return {"Result": json.dumps({"TotalCount": len(files), "Results": files})}
            return {"mcs_ordernumber": "2612019104", "mcs_orderstatus": status, "mcs_ordertype": order_type, "mcs_travelmode": travel}
        browser = mock.Mock()
        browser.fetch_json.side_effect = fetch
        return D365(browser, lambda: {"d365_url": "https://x.crm4.dynamics.com"}), sent

    def test_types_follow_order_type_and_travel_mode(self):
        repair, _ = self.d365()
        self.assertEqual(repair.file_rules("so1")["types"], ["001", "002", "003", "004", "005", "006", "009", "011", "015", "017", "100", "101"])
        service, _ = self.d365(order_type=80, travel=30)
        self.assertEqual(service.file_rules("so1")["types"], ["001", "002", "003", "006", "007", "008", "009", "011", "015", "017", "100", "101"])

    def test_sends_same_request_as_d365_page(self):
        d, sent = self.d365()
        self.assertEqual(d.set_file_type("so1", ["a", "b", "c"], "002"), 2, "已经是这一类的不再写")
        self.assertEqual(sent, [{"IDs": json.dumps([i]), "EntityID": "so1", "EntityName": "mcs_serviceorder", "Type": "002", "FileName": n}
                                for i, n in (("a", "Whole machine far shot.JPG"), ("b", "Whole machine far shot.png"))])

    def test_keeps_file_name_when_standard_name_unknown(self):
        d, sent = self.d365()
        d.set_file_type("so1", ["a"], "006")
        self.assertEqual(sent[0]["FileName"], "WorkPal_Far_shot_1.JPG")

    def test_refuses_before_writing(self):
        for kw, ids, code in (({"status": 110}, ["a"], "002"), ({"status": 15}, ["a"], "002"), ({}, ["a"], "007"), ({}, ["gone"], "002"), ({}, [], "002")):
            d, sent = self.d365(**kw)
            with self.subTest(kw=kw, ids=ids, code=code), self.assertRaises(RuntimeError):
                d.set_file_type("so1", ids, code)
            self.assertEqual(sent, [])

    def test_reports_when_d365_did_not_apply(self):
        d, _ = self.d365(applies=False)
        with self.assertRaises(RuntimeError):
            d.set_file_type("so1", ["a"], "002")


class PhotoUpload(unittest.TestCase):
    JPG, PNG = b"\xff\xd8\xff\xe0data", b"\x89PNG\r\n\x1a\ndata"

    def upload(self, name, data, code, status=100, put_ok=True):
        """返回（发给 D365 的动作，PUT 的内容）。"""
        acts, puts = [], []

        def fetch(base, url, method=None, body=None, **kw):
            if method == "POST":
                acts.append((url.rsplit("/", 1)[1], body))
                return {"Result": json.dumps({"ID": "f1", "FileUrl": "https://blob/f1?sig=1"})}
            return {"mcs_ordernumber": "2612019104", "mcs_orderstatus": status, "mcs_ordertype": 30, "mcs_travelmode": 20}

        def put(system, method, url, content=None, **kw):
            puts.append((method, url, content))
            if not put_ok:
                raise RuntimeError("断网")
        browser = mock.Mock()
        browser.fetch_json.side_effect = fetch
        d = D365(browser, lambda: {"d365_url": "https://x.crm4.dynamics.com"})
        with mock.patch("backend.d365.net.request", put), mock.patch("backend.d365.net.check"):
            try:
                self.assertEqual(d.add_photo("so1", name, data, code), "f1")
            except RuntimeError as e:
                return acts, puts, str(e)
        return acts, puts, ""

    def test_three_steps_with_standard_name(self):
        acts, puts, err = self.upload("IMG_0012.JPEG", self.JPG, "002")
        key = {"EntityID": "so1", "EntityName": "mcs_serviceorder"}
        self.assertEqual(acts, [("mcs_InitUploadFile", {**key, "FileName": "Whole machine far shot.jpg", "Type": "002"}),
                                ("mcs_CommitUploadFile", {**key, "ID": "f1"})])
        self.assertEqual(puts, [("PUT", "https://blob/f1?sig=1", self.JPG)])
        self.assertEqual(err, "")

    def test_keeps_own_name_when_type_has_no_standard_name(self):
        acts, _, _ = self.upload("old / new pump.png", self.PNG, "006")
        self.assertEqual(acts[0][1]["FileName"], "old_new_pump.png")

    def test_refuses_before_uploading(self):
        for name, data, code, status in (("a.jpg", b"%PDF-1.7", "002", 100), ("a.jpg", b"", "002", 100), ("a.jpg", self.JPG, "007", 100),
                                         ("a.jpg", self.JPG, "", 100), ("a.jpg", self.JPG, "002", 110), ("a.jpg", self.JPG + b"0" * (11 << 20), "002", 100)):
            acts, puts, err = self.upload(name, data, code, status)
            self.assertTrue(err)
            self.assertEqual((acts, puts), ([], []))

    def test_no_commit_when_file_not_stored(self):
        acts, _, err = self.upload("a.jpg", self.JPG, "002", put_ok=False)
        self.assertEqual(([a for a, _ in acts], err), (["mcs_InitUploadFile"], "断网"))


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


class MaterialChange(unittest.TestCase):
    """申请变更借料单（删减配件）：同 D365 借料单「变更」→ 变更明细点「删除」→ Submit Approval。"""

    def setup(self, status=30, parts=None, changes=None, details=None, scm_ok=True, detail_ready=True):
        self.order = {"mcs_code": "BC1", "mcs_orderstatus": status, "mcs_orderstatus" + FV: "已批准" if status == 30 else "创建",
                      "mcs_shipmentstatus" + FV: "未发货", "mcs_type": 10, "mcs_reasonforapplication": None,
                      "_mcs_customer_value": "a1", "_mcs_serviceorderid_value": "so1", "_mcs_warehouse_value": None}
        self.parts = parts if parts is not None else [
            {"mcs_name": "0010", "_mcs_part_value" + FV: "P1", "mcs_partfullname": "Filter", "mcs_quantity": 2, "mcs_shipmentquantity": None},
            {"mcs_name": "0020", "_mcs_part_value" + FV: "P2", "mcs_partfullname": "Pump", "mcs_quantity": 1, "mcs_shipmentquantity": 1},
            {"mcs_name": "0030", "_mcs_part_value" + FV: "P3", "mcs_partfullname": "Seal", "mcs_quantity": 4, "mcs_shipmentquantity": 0}]
        self.changes = changes or []
        self.details = details if details is not None else [
            {"mcs_repairmaterialorderchangedetailid": f"d{n}", "mcs_name": n, "mcs_changetype": None} for n in ("0010", "0020", "0030")]
        self.scm_ok, self.detail_ready, self.writes = scm_ok, detail_ready, []

        def fetch(base, url, method="GET", body=None, headers=None):
            if method != "GET":
                self.writes.append((method, url.split("/v9.2/")[1], body))
            if "verifybyscmapi" in url:
                return {"Result": json.dumps({"Result": self.scm_ok, "Description": "已发货"})}
            if method == "PATCH":
                return {}
            if "mcs_repairmaterialorderchangedetails" in url:
                return {"value": self.details}
            if "mcs_repairmaterialorderchanges(" in url:
                if "mcs_isdetailcreate" in url:
                    return {"mcs_isdetailcreate": self.detail_ready}
                return {"mcs_name": "BCG1", "mcs_changeorderstatus" + FV: "提交", "mcs_approvalstatus" + FV: "待处理"}
            if "mcs_repairmaterialorderchanges" in url:
                if method == "POST":
                    return {"mcs_repairmaterialorderchangeid": "c1", "mcs_name": "BCG1"}
                return {"value": self.changes}
            if "mcs_repairmaterialorders(" in url:
                return self.order
            if "mcs_serviceparts" in url:
                return {"value": self.parts}
            raise AssertionError(url)

        browser = mock.Mock()
        browser.fetch_json.side_effect = fetch
        return D365(browser, lambda: {"d365_url": "https://x.crm4.dynamics.com"})

    def test_info_lists_lines_and_only_unshipped_are_deletable(self):
        info = self.setup().material_change_info("m1")
        self.assertEqual(info["blockers"], [])
        self.assertEqual([(x["line"], x["part_no"], x["deletable"]) for x in info["lines"]],
                         [("0010", "P1", True), ("0020", "P2", False), ("0030", "P3", True)])

    def test_blockers(self):
        # 没批准、已有提交的变更单在审批、全部都发了货：都不能申请
        self.assertTrue(self.setup(status=10).material_change_info("m1")["blockers"])
        sub = [{"mcs_repairmaterialorderchangeid": "c0", "mcs_name": "BCG0", "mcs_changeorderstatus": 20}]
        self.assertIn("BCG0", self.setup(changes=sub).material_change_info("m1")["blockers"][0])
        shipped = [{"mcs_name": "0010", "mcs_quantity": 1, "mcs_shipmentquantity": 1}]
        self.assertTrue(self.setup(parts=shipped).material_change_info("m1")["blockers"])
        d = self.setup(status=10)
        with self.assertRaises(RuntimeError):
            d.request_material_change("m1", ["0010"], "x")
        self.assertEqual(self.writes, [])

    def test_request_creates_change_marks_lines_and_submits(self):
        d = self.setup()
        with mock.patch("backend.d365.time.sleep"):
            r = d.request_material_change("m1", ["0010", "0030", "0010"], "  客户取消  ")
        verify, create, *patches = self.writes
        self.assertIn("verifybyscmapi", verify[1])
        self.assertEqual(json.loads(verify[2]["data"]), {"id": "m1", "operatorType": "1"})
        self.assertEqual(create[0], "POST")
        body = create[2]
        self.assertEqual(body["mcs_borroworder@odata.bind"], "/mcs_repairmaterialorders(m1)")
        self.assertEqual((body["mcs_borrowchangereason"], body["mcs_type"]), ("客户取消", 10))
        self.assertEqual(body["mcs_customer@odata.bind"], "/accounts(a1)")
        self.assertEqual(body["mcs_serviceorderid@odata.bind"], "/mcs_serviceorders(so1)")
        self.assertNotIn("mcs_reasonforapplication", body, "空字段不抄")
        self.assertNotIn("mcs_warehouse@odata.bind", body)
        self.assertEqual([(m, u, b) for m, u, b in patches], [
            ("PATCH", "mcs_repairmaterialorderchangedetails(d0010)", {"mcs_changetype": 2, "mcs_price": 0}),
            ("PATCH", "mcs_repairmaterialorderchangedetails(d0030)", {"mcs_changetype": 2, "mcs_price": 0}),
            ("PATCH", "mcs_repairmaterialorderchanges(c1)", {"mcs_changeorderstatus": 20})])
        self.assertEqual((r["no"], r["deleted"]), ("BCG1", ["0010 Filter", "0030 Seal"]))

    def test_rejects_bad_input_before_writing(self):
        for lines, reason in ((["0010"], " "), ([], "x"), (["9999"], "x"), (["0020"], "x")):  # 没原因 / 没选 / 不存在 / 已发货
            d = self.setup()
            with self.assertRaises(RuntimeError):
                d.request_material_change("m1", lines, reason)
            self.assertEqual(self.writes, [])

    def test_scm_refusal_stops_before_create(self):
        d = self.setup(scm_ok=False)
        with self.assertRaisesRegex(RuntimeError, "已发货"):
            d.request_material_change("m1", ["0010"], "x")
        self.assertEqual(len(self.writes), 1)

    def test_reuses_unsubmitted_draft(self):
        draft = [{"mcs_repairmaterialorderchangeid": "c9", "mcs_name": "BCG9", "mcs_changeorderstatus": 10}]
        d = self.setup(changes=draft)
        self.assertEqual(d.material_change_info("m1")["draft"], {"id": "c9", "no": "BCG9", "marked": []})
        d.request_material_change("m1", ["0010"], "x")
        self.assertEqual([(m, u) for m, u, _ in self.writes], [
            ("PATCH", "mcs_repairmaterialorderchanges(c9)"),  # 只改原因，不再建新单、不再调 SCM 校验
            ("PATCH", "mcs_repairmaterialorderchangedetails(d0010)"), ("PATCH", "mcs_repairmaterialorderchanges(c9)")])

    def test_draft_with_other_marked_lines_needs_confirmation(self):
        draft = [{"mcs_repairmaterialorderchangeid": "c9", "mcs_name": "BCG9", "mcs_changeorderstatus": 10}]
        det = [{"mcs_repairmaterialorderchangedetailid": "d1", "mcs_name": "0010", "mcs_changetype": None},
               {"mcs_repairmaterialorderchangedetailid": "d3", "mcs_name": "0030", "mcs_changetype": 1}]
        d = self.setup(changes=draft, details=det)
        self.assertEqual(d.material_change_info("m1")["draft"]["marked"], ["0030"])
        with self.assertRaisesRegex(RuntimeError, "0030"):
            d.request_material_change("m1", ["0010"], "x")
        self.assertFalse(any(m == "PATCH" and "details" in u for m, u, _ in self.writes))

    def test_details_not_generated_yet(self):
        d = self.setup(detail_ready=False)
        with mock.patch("backend.d365.time.sleep"), self.assertRaisesRegex(RuntimeError, "BCG1"):
            d.request_material_change("m1", ["0010"], "x")
        self.assertFalse(any("changeorderstatus" in json.dumps(b or {}) for _, _, b in self.writes), "没明细不提交")

    def test_change_history_reads_headers_and_marked_lines(self):
        heads = [{"mcs_repairmaterialorderchangeid": "c1", "mcs_name": "BCG1", "_mcs_borroworder_value": "m1",
                  "mcs_changeorderstatus": 30, "mcs_changeorderstatus" + FV: "Completed", "mcs_approvalstatus" + FV: "Approved",
                  "mcs_scraporder": False, "mcs_borrowchangereason": "换件", "createdon": "2026-12-07T08:47:37Z", "_ownerid_value" + FV: "Li"},
                 {"mcs_repairmaterialorderchangeid": "c2", "mcs_name": "BCG2", "_mcs_borroworder_value": "m1",
                  "mcs_changeorderstatus": 30, "mcs_scraporder": True, "createdon": "2026-11-18T17:33:10Z"}]
        det = [{"_mcs_repairmaterialorderchange_value": "c1", "mcs_name": "0030", "mcs_changetype": 2, "mcs_changetype" + FV: "Delete",
                "mcs_quantity": 1, "_mcs_partid_value" + FV: "P3", "mcs_partname": "Seal"},
               {"_mcs_repairmaterialorderchange_value": "c1", "mcs_name": "0010", "mcs_changetype": 1, "mcs_quantity": 4, "mcs_currentquantity": 2},
               {"_mcs_repairmaterialorderchange_value": "c1", "mcs_name": "0020", "mcs_changetype": None}]
        d = self.setup(changes=heads, details=det)
        rows = d.material_changes_for([{"id": "m1", "code": "BC1", "order_d365_id": "so1"}])
        c1, c2 = rows
        self.assertEqual((c1["no"], c1["order_d365_id"], c1["material_code"], c1["status_code"], c1["status"], c1["approval"], c1["scrap"]),
                         ("BCG1", "so1", "BC1", 30, "Completed", "Approved", 0))
        lines = json.loads(c1["lines"])
        self.assertEqual([(x["line"], x["type_code"], x["qty"], x["new_qty"]) for x in lines], [("0010", 1, 4, 2), ("0030", 2, 1, 0)],
                         "只要标了删除 / 调减的行，按行号排")
        self.assertEqual((c2["scrap"], json.loads(c2["lines"])), (1, []))


class ChangeSync(unittest.TestCase):
    """同步配件时一起存借料单变更单；读不到变更单时保留上次的，不影响其它配件数据。"""

    def test_sync_keeps_old_changes_when_read_fails(self):
        import tempfile
        from pathlib import Path
        from backend.db import DB
        from backend.sync import Syncer
        from backend import parts
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        db = DB(Path(tmp.name) / "t.db")
        self.addCleanup(db.conn.close)  # 先关库再删临时目录（Windows 打开的文件删不掉）
        d = mock.Mock()
        d.parts_for.return_value = d.progress_for.return_value = d.writeoffs_for.return_value = []
        d.materials_for.return_value = [{"id": "m1", "order_d365_id": "so1", "code": "BC1"}]
        d.material_changes_for.return_value = [{"id": "c1", "order_d365_id": "so1", "material_id": "m1", "no": "BCG1",
                                                "created": "2026-12-07 08:47", "lines": json.dumps([{"line": "0010"}])}]
        sync = Syncer(db, d)
        sync.sync_parts(["so1"])
        got = parts.order_parts(db, "so1")["changes"]
        self.assertEqual([(c["no"], c["lines"]) for c in got], [("BCG1", [{"line": "0010"}])])
        d.material_changes_for.side_effect = RuntimeError("no privilege")
        sync.sync_parts(["so1"])
        self.assertEqual([c["no"] for c in parts.order_parts(db, "so1")["changes"]], ["BCG1"])
        self.assertTrue(any("no privilege" in x for x in sync.state["log"]))
        d.material_changes_for.side_effect = None
        d.material_changes_for.return_value = []
        sync.sync_parts(["so1"])
        self.assertEqual(parts.order_parts(db, "so1")["changes"], [], "D365 里没有了就清掉")


class PartPrices(unittest.TestCase):
    ROW = {"partcode": "142505000058B", "partdec": "Key Switch", "partdeccn": "按键开关", "saleorg": "三一英国销售组织",
           "currency": "Pound Sterling", "pricetype": "3", "price": 215.78, "unit": "PC", "channel": None,
           "pricequantity": 1.0, "startdate": "2024-11-11", "enddate": "9999-11-11", "customergroup": "-1",
           "Tagpricetype": "HK", "mcs_forceflag": False}

    def query(self, data, settings=None):
        sent = []

        def fetch(base, url, method=None, body=None, **kw):
            if url.endswith("/WhoAmI"):
                return {"UserId": "eddbe15e-0000"}
            sent.append((url.rsplit("/", 1)[1], json.loads(body["data"])))
            return {"Result": json.dumps({"Data": data.get(sent[-1][1]["type"], []), "Result": True})}
        browser = mock.Mock()
        browser.fetch_json.side_effect = fetch
        d = D365(browser, lambda: {"d365_url": "https://x.crm4.dynamics.com", **(settings or {})})
        return d.part_prices(" 142505000058b "), sent

    def test_same_request_as_d365_price_inquiry(self):
        r, sent = self.query({3: [self.ROW]})
        self.assertEqual([s[0] for s in sent], ["mcs_QueryPartPriceListApi"] * 3)
        self.assertEqual([s[1]["type"] for s in sent], [1, 2, 3])
        q = sent[0][1]
        self.assertEqual((q["PartCode"], q["salesorg"], q["currency"], q["userid"], q["page"]),
                         ("142505000058B", "afffcf08-3e0c-ef11-9f89-6045bd8b7edb", "GBP", "EDDBE15E-0000", 1))
        p, = r["rows"]
        self.assertEqual((p["price"], p["kind"], p["common"], p["group"], p["unit"], p["end"], p["valid"]),
                         (215.78, 3, True, "", "PC", "", True))

    def test_expired_last_and_other_parts_dropped(self):
        old = {**self.ROW, "price": 199.0, "enddate": "2020-01-01", "customergroup": "02"}
        other = {**self.ROW, "partcode": "142505000058C"}
        chan = {**self.ROW, "price": 180.0, "customergroup": None, "channel": "10", "pricetype": "2"}
        r, _ = self.query({3: [old, self.ROW, other], 2: [chan]})
        self.assertEqual([(p["price"], p["valid"]) for p in r["rows"]], [(215.78, True), (180.0, True), (199.0, False)])
        self.assertEqual(r["rows"][2]["group"], "02")

    def test_failure_message_from_d365(self):
        browser = mock.Mock()
        browser.fetch_json.side_effect = lambda base, url, **kw: (
            {"UserId": "u"} if url.endswith("/WhoAmI") else {"Result": json.dumps({"Result": False, "Description": "没有权限"})})
        d = D365(browser, lambda: {"d365_url": "https://x.crm4.dynamics.com"})
        with self.assertRaisesRegex(RuntimeError, "没有权限"):
            d.part_prices("142505000058B")
