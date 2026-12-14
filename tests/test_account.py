"""The account readers' offline logic: JLC's time zones and the order-list summary."""

import datetime
import unittest

from unittest.mock import MagicMock, Mock, patch, sentinel

from jlc_agent import account
from jlc_agent.account import (
    batch_summary,
    inventory,
    parts,
    query_inventory,
    read_stock,
    read_stock_batch,
    rfq_history,
    smt_progress,
    when,
)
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
                         {"total": 0, "page": 1, "page_size": 10, "total_pages": 0, "parts": []})
        self.assertEqual(parts(FakeSession({"componentPageInfo": {"total": 0, "list": None}}), "OPN"),
                         {"total": 0, "page": 1, "page_size": 10, "total_pages": 0, "parts": []})

    def test_default_and_explicit_page_return_unified_pagination(self):
        jlc = Mock()
        jlc.api.return_value = {"componentPageInfo": {"total": 2, "list": [
            {"componentCode": "C2", "componentModelEn": "OPN"}]}}
        first = parts(jlc, "OPN", 1)
        second = parts(jlc, "OPN", 1, page=2)
        self.assertEqual(set(second), {"total", "page", "page_size", "total_pages", "parts"})
        self.assertEqual((first["total"], first["page"], first["page_size"], first["total_pages"]), (2, 1, 1, 2))
        self.assertEqual((second["total"], second["page"], second["page_size"], second["total_pages"]), (2, 2, 1, 2))
        self.assertEqual(second["parts"][0]["code"], "C2")
        for number, call in enumerate(jlc.api.call_args_list, 1):
            self.assertEqual(call.args[2], {"keyword": "OPN", "currentPage": number,
                                            "pageSize": 1, "searchSource": "search"})

    def test_invalid_page_fails_before_request(self):
        jlc = Mock()
        for kwargs in (
            {"keyword": ""}, {"keyword": "   "}, {"keyword": 123},
            {"keyword": "OPN", "limit": 0}, {"keyword": "OPN", "limit": 101}, {"keyword": "OPN", "limit": True},
            {"keyword": "OPN", "page": 0}, {"keyword": "OPN", "page": -1},
            {"keyword": "OPN", "page": True}, {"keyword": "OPN", "page": 1.0},
            {"keyword": "OPN", "page": "2"}, {"keyword": "OPN", "page": None},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(JlcError):
                parts(jlc, **kwargs)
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
        self.assertEqual(first["min_order"], 20)
        self.assertEqual(first["reel_qty"], 10000)
        self.assertEqual(first["unit_price"], 0.0012)
        self.assertEqual(first["price_tiers"], [
            {"min_qty": 1, "max_qty": 99, "price": 0.0012},
            {"min_qty": 100, "max_qty": -1, "price": 0.0008},
        ])
        self.assertEqual(first["attributes"], {"Resistance": "10kΩ", "Tolerance": "±1%"})
        self.assertIsNone(second["min_order"])
        self.assertIsNone(second["reel_qty"])
        self.assertEqual(second["price_tiers"], [])
        self.assertEqual(second["attributes"], {})

    def test_parts_exposes_the_raw_purchase_fields_and_keeps_zero(self):
        # Live 2026-12-14 (read-only): the SMT catalogue reply carries minPurchaseNum,
        # preMinPurchaseNum, leastPatchNumber, encapsulationNumber and lossNumber, while
        # shopMinPurchaseNum/shopMaxPurchaseNum are the BOM-tool names of the same pair.
        # Zero is a value; null or a non-int is an absence, never guessed.
        data = {"componentPageInfo": {"total": 2, "list": [
            {
                "componentCode": "C3656896",
                "componentModelEn": "XS3A1T5157GSH",
                "componentSpecificationEn": "XSON-6(1x1)",
                "componentBrandEn": "Nexperia",
                "componentLibraryType": "expand",
                "stockCount": 1,
                "minPurchaseNum": 92, "preMinPurchaseNum": 92, "leastPatchNumber": 5,
                "encapsulationNumber": 5000, "lossNumber": 0,
            },
            {
                "componentCode": "C2862344",
                "minPurchaseNum": None, "preMinPurchaseNum": None, "leastPatchNumber": None,
                "encapsulationNumber": None, "lossNumber": None,
                "shopMinPurchaseNum": 0, "shopMaxPurchaseNum": "bad",
            },
        ]}}
        first, second = parts(FakeSession(data), "C3")["parts"]
        self.assertEqual(first["minPurchaseNum"], 92)
        self.assertEqual(first["preMinPurchaseNum"], 92)
        self.assertEqual(first["leastPatchNumber"], 5)
        self.assertEqual(first["encapsulationNumber"], 5000)
        self.assertEqual(first["lossNumber"], 0)  # zero is a real value, not an absence
        self.assertIsNone(first["shopMinPurchaseNum"])  # this catalogue reply sent no pair
        self.assertIsNone(first["shopMaxPurchaseNum"])
        self.assertEqual(first["min_order"], 92)  # the documented keys stay untouched
        self.assertEqual(first["reel_qty"], 5000)
        self.assertIsNone(second["minPurchaseNum"])  # null is an absence
        self.assertIsNone(second["preMinPurchaseNum"])
        self.assertIsNone(second["leastPatchNumber"])
        self.assertIsNone(second["encapsulationNumber"])
        self.assertIsNone(second["lossNumber"])
        self.assertEqual(second["shopMinPurchaseNum"], 0)  # zero survives
        self.assertIsNone(second["shopMaxPurchaseNum"])  # a non-int is dropped, never guessed


class RfqHistoryTest(unittest.TestCase):
    def test_history_calls_endpoint_and_returns_page(self):
        jlc = Mock()
        jlc.api.return_value = {"total": 3, "list": [{"purchaseOrderNo": "PO1"}]}
        out = rfq_history(jlc, limit=15, page=2, search="C123")
        self.assertEqual(
            out,
            {"total": 3, "page": 2, "page_size": 15, "total_pages": 1, "quotes": [{"purchaseOrderNo": "PO1"}]},
        )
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
                    {"total": 0, "page": 1, "page_size": 20, "total_pages": 0, "quotes": []},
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


class ReadStockTests(unittest.TestCase):
    def setUp(self):
        inv = patch("jlc_agent.account.inventory")
        self.inventory = inv.start()
        self.addCleanup(inv.stop)

    def assert_stock(self, status, private=None, overseas=None, post=None, code="C42"):
        self.assertEqual(read_stock(sentinel.session, code), {
            "code": code,
            "status": status,
            "privateStockCount": private,
            "overseasStockCount": overseas,
            "postStockCount": post,
        })

    def test_preserves_pool_zeroes_without_leaking_metadata(self):
        self.inventory.return_value = [{
            "code": "C42", "model": "account metadata", "in_stock": 200,
            "row": {"privateStockCount": 0, "overseasStockCount": 53,
                    "postStockCount": 0, "customerId": "secret"},
        }]
        self.assert_stock("observed", 0, 53, 0)
        self.inventory.assert_called_once_with(sentinel.session, search="C42")

    def test_missing_and_non_exact_matches(self):
        self.inventory.return_value = []
        self.assert_stock("missing")
        self.inventory.return_value = [
            {"code": code, "row": {"privateStockCount": 100}}
            for code in ("C420", "C042", "c42", "C42 ", "XC42")
        ]
        self.assert_stock("missing")
        self.inventory.return_value.append({"code": "C42", "row": {"privateStockCount": 4}})
        self.assert_stock("observed", private=4)

    def test_duplicate_exact_rows_are_ambiguous_even_if_identical(self):
        self.inventory.return_value = [{"code": "C42", "row": {"privateStockCount": 0}}] * 2
        self.assert_stock("ambiguous")

    def test_observed_allows_null_and_absent_individual_pools(self):
        self.inventory.return_value = [{
            "code": "C42", "row": {"privateStockCount": None, "overseasStockCount": 53},
        }]
        self.assert_stock("observed", overseas=53)
        self.inventory.return_value = [{"code": "C42", "row": {"privateStockCount": None}}]
        self.assert_stock("observed")

    def test_raw_row_missing_or_invalid(self):
        for raw in ({}, {"row": None}, {"row": [0, 53, 0]}, {"row": {"stockNumber": 53}}):
            with self.subTest(raw=raw):
                self.inventory.return_value = [{"code": "C42", "in_stock": 53, **raw}]
                self.assert_stock("invalid")

    def test_malformed_count_invalidates_whole_observation(self):
        for count in (-1, 3.0, 2.5, True, False, "53", "-1", "", {}, []):
            with self.subTest(count=count):
                self.inventory.return_value = [{
                    "code": "C42", "row": {"privateStockCount": 0, "postStockCount": count},
                }]
                self.assert_stock("invalid")

    def test_invalid_code_does_not_query_inventory(self):
        for code in ("", "C", "c42", "C42\n", "C٤٢", "C" + "1" * 52):
            with self.subTest(code=code):
                self.assert_stock("invalid", code=code)
        self.inventory.assert_not_called()


class ReadStockBatchTests(unittest.TestCase):
    def _make_session(self, customer_values):
        values = iter(customer_values)
        session = MagicMock()
        session.target = {"id": "tab-1", "webSocketDebuggerUrl": "ws://fake"}
        session.cdp = MagicMock()
        session.cdp.send.side_effect = lambda method, params: {
            "cookies": [{"name": "jlc_session_customer_code", "value": next(values)}],
        }
        session.__enter__.return_value = session
        return session

    def test_batch_preserves_pools_and_account_fingerprint(self):
        session = self._make_session(["acct-1"] * 3)
        rows_by_code = {
            "C10": [{"code": "C10", "row": {"privateStockCount": 0, "overseasStockCount": 5, "postStockCount": None}}],
            "C20": [],
        }
        with patch.object(account, "Session", return_value=session) as session_cls, \
                patch("jlc_agent.account.inventory", side_effect=lambda s, search="": rows_by_code[search]):
            result = read_stock_batch(["C10", "C20"])
        session_cls.assert_called_once()
        self.assertEqual(set(result), {"account_fingerprint", "observed_at_utc", "stock"})
        self.assertRegex(result["account_fingerprint"], r"^[0-9a-f]{64}$")
        self.assertNotIn("acct-1", repr(result))
        self.assertRegex(result["observed_at_utc"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertEqual(result["stock"], {
            "C10": {"code": "C10", "status": "observed", "privateStockCount": 0,
                    "overseasStockCount": 5, "postStockCount": None},
            "C20": {"code": "C20", "status": "missing", "privateStockCount": None,
                    "overseasStockCount": None, "postStockCount": None},
        })
        self.assertEqual(session.cdp.send.call_count, 3)

    def test_batch_allows_up_to_twenty_codes(self):
        codes = [f"C{i}" for i in range(1, 21)]
        session = self._make_session(["acct-1"] * 21)
        with patch.object(account, "Session", return_value=session) as session_cls, \
                patch("jlc_agent.account.inventory", return_value=[]):
            result = read_stock_batch(codes)
        session_cls.assert_called_once()
        self.assertEqual(list(result["stock"]), codes)

    def test_account_change_mid_batch_raises(self):
        session = self._make_session(["acct-1", "acct-1", "acct-2"])
        with patch.object(account, "Session", return_value=session), \
                patch("jlc_agent.account.inventory", return_value=[]):
            with self.assertRaisesRegex(JlcError, "account changed"):
                read_stock_batch(["C10", "C20"])

    def test_validation_rejects_before_session(self):
        bad_inputs = [
            [],
            "C10",
            [f"C{i}" for i in range(1, 22)],
            ["C10", "C10"],
            ["c10"],
            ["C10 "],
            [""],
            [123],
            ["C" + "1" * 52],
        ]
        with patch.object(account, "Session") as session_cls:
            for bad in bad_inputs:
                with self.subTest(bad=bad), self.assertRaises(JlcError):
                    read_stock_batch(bad)  # type: ignore[arg-type]
            for kwargs in ({"search": 123}, {"limit": 0}, {"limit": 201}, {"limit": True}):
                with self.subTest(kwargs=kwargs), self.assertRaises(JlcError):
                    query_inventory(**kwargs)
        session_cls.assert_not_called()

    def test_query_inventory_dispatches_search_and_codes(self):
        session = MagicMock()
        session.__enter__.return_value = session
        with patch.object(account, "Session", return_value=session), \
                patch.object(account, "inventory", return_value=[{
                    "code": "C1", "model": "R", "in_stock": 10,
                    "private_stock": 10, "overseas_stock": 0, "post_stock": 0, "row": {"secret": 1},
                }]):
            rows = query_inventory(search="R", limit=5)
        self.assertEqual(rows, [{
            "code": "C1", "model": "R", "in_stock": 10,
            "private_stock": 10, "overseas_stock": 0, "post_stock": 0,
        }])


if __name__ == "__main__":
    unittest.main()
