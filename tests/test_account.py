"""The account readers' offline logic: JLC's time zones and the order-list summary."""

import datetime
import unittest

from unittest.mock import Mock

from jlc_agent.account import batch_summary, inventory, parts, rfq_history, smt_progress, when
from jlc_agent.app import JlcError


class FakeSession:
    """Answers every call with `result`, or raises it when it is an exception."""

    def __init__(self, result):
        self.result = result

    def api(self, method, path, body=None, query=None, write=False, form=False):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class TimeTest(unittest.TestCase):
    def test_text_dates_are_china_time(self):
        # an order carries the same moment in both forms
        self.assertEqual(when("2026-09-27 05:16:31"), when(1790457391420))

    def test_milliseconds_are_local(self):
        expected = datetime.datetime.fromtimestamp(1790596800).strftime("%Y-%m-%d %H:%M")
        self.assertEqual(when(1790596800000), expected)
        self.assertEqual(when("1790596800000"), expected)

    def test_empty(self):
        for value in (None, "", 0, "0"):
            self.assertIsNone(when(value))


class OrderListTest(unittest.TestCase):
    def test_waiting_and_unpaid_are_flagged(self):
        row = batch_summary({
            "batchNum": "W1", "batchStatus": "inProduce", "batchCreateTime": 1789766137000,
            "payUnionSecondVO": {"totalFee": 10.0, "orderInfoVOList": [
                {"orderType": "order_pcb", "orderCode": "Y1", "orderStatus": "inProduce",
                 "awaitConfirmationTypes": ["none"], "waitConfirm": False},
                {"orderType": "order_smt", "orderCode": "SMT1", "orderStatus": "waitConfirm",
                 "awaitConfirmationTypes": ["productionFile"], "waitConfirm": True}]},
            "unPayUnionSecondVO": {"orderInfoVOList": [{"orderType": "order_steel", "orderCode": "S1",
                                                        "awaitConfirmationTypes": None, "waitConfirm": True}]},
            "paymentInfoVO": {"hadSuppleFlag": True, "supplementReason": "panel"},
            "expressInfoVO": {"freightModeName": "DHL Express", "expressNo": ""}})
        self.assertEqual([o["waiting_for_you"] for o in row["orders"]], [[], ["productionFile"], ["confirmation"]])
        self.assertEqual([o["kind"] for o in row["orders"]], ["PCB", "PCBA", "stencil"])
        self.assertTrue(row["unpaid"])
        self.assertTrue(row["supplement"])
        self.assertIsNone(row["tracking"])


class ReaderEdgeTest(unittest.TestCase):
    def test_assembly_without_steps_yet(self):
        # minutes after paying, JLC answers HTTP 501 with an empty body until assembly has steps
        progress = smt_progress(FakeSession(JlcError("/overseas-pcb-order/v1/smtOrder/smtWipProcess: HTTP 501")), "u")
        self.assertEqual((progress["steps"], progress["note"]), ([], "no assembly steps published yet"))
        with self.assertRaises(JlcError):
            smt_progress(FakeSession(JlcError("HTTP 500")), "u")

    def test_an_empty_stock_line_stays_zero(self):
        rows = inventory(FakeSession({"list": [
            {"componentCode": "C1", "componentModel": "A", "privateStockCount": 0, "stockNumber": 7},
            {"componentCode": "C2", "componentModel": "B", "privateStockCount": 12}]}))
        self.assertEqual([r["in_stock"] for r in rows], [0, 12])


class PartsTest(unittest.TestCase):
    def test_malformed_catalogue_payload_fails_without_raw_data(self):
        for data in ([], {"componentPageInfo": []}, *(
            {"componentPageInfo": page} for page in (
                {"total": 0, "list": {}}, {"list": []}, {"total": False, "list": []},
                {"total": False, "list": None}, {"total": 1, "list": None},
                {"total": 1, "list": [None]},
                {"total": 1, "list": [{"componentPrices": {}}]},
                {"total": 1, "list": [{"componentPrices": [None]}]},
                {"total": 1, "list": [{"componentPrices": [{"productPrice": {"secret": 1}}]}]},
                {"total": 1, "list": [{"componentLibraryType": []}]},
            )
        )):
            with self.subTest(data=data), self.assertRaisesRegex(JlcError, r"^Invalid parts catalogue "):
                parts(FakeSession(data), "OPN")
        self.assertEqual(parts(FakeSession({"componentPageInfo": {"total": 0, "list": []}}), "OPN"),
                         {"total": 0, "parts": []})
        self.assertEqual(parts(FakeSession({"componentPageInfo": {"total": 0, "list": None}}), "OPN"),
                         {"total": 0, "parts": []})

    def test_default_and_explicit_page_keep_legacy_shape(self):
        jlc = Mock()
        jlc.api.return_value = {"componentPageInfo": {"total": 2, "list": [
            {"componentCode": "C2", "componentModelEn": "OPN"}]}}
        first = parts(jlc, "OPN", 1)
        second = parts(jlc, "OPN", 1, page=2)
        self.assertEqual(first, second)
        self.assertEqual(set(second), {"total", "parts"})
        self.assertEqual((second["total"], second["parts"][0]["code"]), (2, "C2"))
        for number, call in enumerate(jlc.api.call_args_list, 1):
            self.assertEqual(call.args[2], {"keyword": "OPN", "currentPage": number,
                                            "pageSize": 1, "searchSource": "search"})

    def test_invalid_page_fails_before_request(self):
        jlc = Mock()
        for page in (0, -1, True, 1.0, "2", None):
            with self.subTest(page=page), self.assertRaises(ValueError):
                parts(jlc, "OPN", page=page)
        jlc.api.assert_not_called()

    def test_parts_extracts_price_tiers_moq_reel_and_attributes(self):
        data = {"componentPageInfo": {"total": 2, "list": [
            {
                "componentCode": "C100",
                "componentModelEn": "RC0402FR-0710KL",
                "componentSpecificationEn": "0402",
                "componentBrandEn": "YAGEO",
                "componentLibraryType": "base",
                "stockCount": 50000,
                "describe": "10kOhm 1% 0402",
                "minPurchaseNum": 20,
                "encapsulationNumber": 10000,
                "componentPrices": [
                    {"startNumber": 1, "endNumber": 99, "productPrice": 0.0012},
                    {"startNumber": 100, "endNumber": -1, "productPrice": 0.0008},
                ],
                "attributes": [
                    {"attribute_name_en": "Resistance", "attribute_value_name": "10kΩ"},
                    {"attribute_name_en": "Tolerance", "attribute_value_name": "±1%"},
                    None,
                    {"attribute_name_en": "", "attribute_value_name": "ignored"},
                    {"attribute_name_en": "BadVal", "attribute_value_name": 123},
                ],
            },
            {
                "componentCode": "C200",
                "minPurchaseNum": True,
                "encapsulationNumber": "bad",
                "attributes": "not-a-list",
            },
        ]}}
        result = parts(FakeSession(data), "10k")
        self.assertEqual(result["total"], 2)
        first, second = result["parts"]
        self.assertEqual(first["min_purchase"], 20)
        self.assertEqual(first["reel_qty"], 10000)
        self.assertEqual(first["unit_price"], 0.0012)
        self.assertEqual(first["price_tiers"], [
            {"min_qty": 1, "max_qty": 99, "price": 0.0012},
            {"min_qty": 100, "max_qty": -1, "price": 0.0008},
        ])
        self.assertEqual(first["attributes"], {"Resistance": "10kΩ", "Tolerance": "±1%"})
        self.assertIsNone(second["min_purchase"])
        self.assertIsNone(second["reel_qty"])
        self.assertEqual(second["price_tiers"], [])
        self.assertEqual(second["attributes"], {})


class RfqHistoryTest(unittest.TestCase):
    def test_history_calls_endpoint_and_returns_page(self):
        jlc = Mock()
        jlc.api.return_value = {"total": 3, "list": [{"purchaseOrderNo": "PO1"}]}
        out = rfq_history(jlc, limit=15, page=2, search="C123")
        self.assertEqual(out, {"total": 3, "page": 2, "page_size": 15, "quotes": [{"purchaseOrderNo": "PO1"}]})
        jlc.api.assert_called_once_with(
            "GET",
            "/overseas-smt-component-order-platform/v1/overseasSmtComponentOrder/purchaseOrder/selectHistoryPurchaseOrder",
            query={"pageNum": 2, "pageSize": 15, "keyword": "C123"},
        )

    def test_history_handles_null_data_and_list(self):
        for payload in (None, {}, {"total": None, "list": None}):
            with self.subTest(payload=payload):
                self.assertEqual(
                    rfq_history(FakeSession(payload)),
                    {"total": 0, "page": 1, "page_size": 20, "quotes": []},
                )

    def test_history_validates_inputs_before_request(self):
        jlc = Mock()
        for kwargs in (
            {"page": 0}, {"page": -1}, {"page": True}, {"page": "1"},
            {"limit": 0}, {"limit": 101}, {"limit": False}, {"limit": "20"},
            {"search": 123},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(JlcError):
                rfq_history(jlc, **kwargs)
        jlc.api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
