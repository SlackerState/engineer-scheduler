"""电子工单（服务订单 Word）。运行：python -m unittest discover tests"""
import base64
import unittest
from unittest import mock

from backend.d365 import D365, WORD_JS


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
