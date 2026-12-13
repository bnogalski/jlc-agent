"""Tests for Global Sourcing search and BOM Tool matching (no JLCONE or network)."""

import unittest
from unittest.mock import MagicMock, patch

from jlc_agent import app as jlc_app, rfq_global
from jlc_agent.app import JlcError


class ActiveBomIdTest(unittest.TestCase):
    def test_returns_none_when_devtools_down_or_oserror(self):
        with patch.object(jlc_app, "devtools_up", return_value=False):
            self.assertIsNone(rfq_global.active_bom_id())
        with patch.object(jlc_app, "devtools_up", return_value=True), \
                patch.object(jlc_app, "targets", side_effect=OSError("boom")):
            self.assertIsNone(rfq_global.active_bom_id())

    def test_extracts_file_access_id_from_bom_tool_tab(self):
        tabs = [
            {"type": "background_page", "url": "https://jlcpcb.com/parts/bom-tool-res/?fileAccessId=ignored"},
            {"type": "page", "url": "https://jlcpcb.com/user-center/orders"},
            {"type": "page", "url": "https://jlcpcb.com/parts/bom-tool-res/?fileAccessId="},
            {"type": "webview", "url": "https://jlcpcb.com/parts/bom-tool-res/?fileAccessId=bom-abc-123&foo=1"},
        ]
        with patch.object(jlc_app, "devtools_up", return_value=True), \
                patch.object(jlc_app, "targets", return_value=tabs):
            self.assertEqual(rfq_global.active_bom_id(), "bom-abc-123")


class GlobalSearchTest(unittest.TestCase):
    def test_providers_normalizes_and_skips_blank(self):
        jlc = MagicMock()
        jlc.api.return_value = [
            {"itemValue": "digikey", "itemName": "DigiKey"},
            {"itemValue": "mouser", "itemName": ""},
            {"itemValue": "", "itemName": "Empty"},
            "bad",
        ]
        result = rfq_global.providers(jlc)
        self.assertEqual(result, [
            {"id": "digikey", "name": "DigiKey"},
            {"id": "mouser", "name": "mouser"},
        ])
        jlc.api.assert_called_once_with(
            "GET",
            "/overseas-smt-component-order-platform/v1/overseasSmtComponentOrder/componentSearch/selectShopProviders",
        )

    def test_search_global_default_providers_and_digikey_none_source_part_id(self):
        jlc = MagicMock()
        jlc.api.side_effect = [
            [
                {"itemValue": "digikey", "itemName": "DigiKey"},
                {"itemValue": "mouser", "itemName": "Mouser"},
            ],
            {
                "totalRow": 42,
                "currentPage": 2,
                "totalPage": 5,
                "shopComponentSearchVoList": [
                    {
                        "componentModelEn": "STM32G0B1CBT6",
                        "productGradePlateName": "STMicroelectronics",
                        "encapsulationModel": "LQFP-48",
                        "productDesc": "ARM MCU",
                        "shopComponentDetailsVos": [
                            {
                                "provider": "digikey",
                                "productCodeProvider": "497-STM32G0B1CBT6-ND",
                                "sourcePartId": None,
                                "componentCode": None,
                                "productCodeManufacturer": "STM32G0B1CBT6",
                                "productGradePlateName": "STMicroelectronics",
                                "stock": 1200,
                                "minOrderQuantity": 1,
                                "packagingList": ["Tray"],
                                "deliveryTimeWayDays": "7-10",
                                "attrition": 2,
                                "leastNumber": 1,
                                "pasteFlag": True,
                                "eccnCode": "3A991",
                                "componentPriceList": [
                                    {"startNumber": 1, "endNumber": 9, "productPrice": 2.45},
                                    {"startNumber": 10, "endNumber": 99, "productPrice": 2.10},
                                ],
                            },
                            {
                                "provider": "lcsc",
                                "productCodeProvider": "C9900167682",
                                "sourcePartId": "sp-99",
                                "componentCode": "C9900167682",
                                "productCodeManufacturer": "STM32G0B1CBT6",
                                "productGradePlateName": "STMicroelectronics",
                                "stock": 500,
                                "minOrderQuantity": 5,
                                "packagingList": None,
                                "deliveryTimeWayDays": "3-5",
                                "attrition": 1,
                                "leastNumber": 2,
                                "pasteFlag": True,
                                "eccnCode": None,
                                "componentPriceList": None,
                            },
                        ],
                    }
                ],
            },
        ]
        result = rfq_global.search_global(jlc, "  STM32G0B1CBT6  ", limit=10, page=2)
        self.assertEqual(result["total"], 42)
        self.assertEqual(result["page"], 2)
        self.assertEqual(result["page_size"], 10)
        self.assertEqual(result["total_pages"], 5)
        self.assertEqual(result["providers"], [
            {"id": "digikey", "name": "DigiKey"},
            {"id": "mouser", "name": "Mouser"},
        ])
        self.assertEqual(len(result["parts"]), 1)
        part = result["parts"][0]
        self.assertEqual(part["mpn"], "STM32G0B1CBT6")
        self.assertEqual(part["maker"], "STMicroelectronics")
        self.assertEqual(part["package"], "LQFP-48")
        self.assertEqual(part["description"], "ARM MCU")
        self.assertEqual(len(part["offers"]), 2)
        dk = part["offers"][0]
        self.assertEqual(dk["provider"], "digikey")
        self.assertEqual(dk["provider_part"], "497-STM32G0B1CBT6-ND")
        self.assertIsNone(dk["source_part_id"])
        self.assertIsNone(dk["code"])
        self.assertEqual(dk["route"], "global_sourcing")
        self.assertEqual(dk["packaging"], ["Tray"])
        self.assertEqual(dk["price_tiers"], [
            {"min_qty": 1, "max_qty": 9, "price": 2.45},
            {"min_qty": 10, "max_qty": 99, "price": 2.10},
        ])
        lcsc = part["offers"][1]
        self.assertEqual(lcsc["source_part_id"], "sp-99")
        self.assertEqual(lcsc["code"], "C9900167682")
        self.assertEqual(lcsc["route"], "global_sourcing")
        self.assertEqual(lcsc["stock"], 500)
        self.assertEqual(lcsc["packaging"], [])
        self.assertEqual(lcsc["price_tiers"], [])

        self.assertEqual(jlc.api.call_count, 2)
        self.assertEqual(
            jlc.api.call_args_list[1].args,
            (
                "POST",
                "/overseas-smt-component-order-platform/v1/overseasSmtComponentOrder/componentSearch/shopComponentFuzzySearch",
                {
                    "provider": "digikey,mouser",
                    "componentModelEn": "STM32G0B1CBT6",
                    "currentPage": 2,
                    "pageSize": 10,
                },
            ),
        )

    def test_search_offers_carry_the_global_sourcing_route(self):
        # E2E 2026-12-13: C36672940 came back from jlc_global_search with no signal that its
        # componentCode belongs to the Global Sourcing namespace, which the RFQ form cannot
        # resolve (it only fills SMT catalogue codes). Every offer now says where its code lives.
        jlc = MagicMock()
        jlc.api.side_effect = [
            [{"itemValue": "ti_ovs", "itemName": "TI"}],
            {"totalRow": 1, "currentPage": 1, "totalPage": 1, "shopComponentSearchVoList": [
                {
                    "componentModelEn": "SN74LV4T08BQAR",
                    "productGradePlateName": "Texas Instruments",
                    "encapsulationModel": "SOT-23-5",
                    "productDesc": "single buffer gate",
                    "shopComponentDetailsVos": [
                        {"provider": "ti_ovs", "productCodeProvider": "SN74LV4T08BQAR",
                         "sourcePartId": "sp-1", "componentCode": "C36672940",
                         "productCodeManufacturer": "SN74LV4T08BQAR", "stock": 3000},
                        {"provider": "mouser", "productCodeProvider": "595-SN74LV4T08BQAR",
                         "sourcePartId": None, "componentCode": None,
                         "productCodeManufacturer": "SN74LV4T08BQAR", "stock": 0},
                    ],
                },
            ]},
        ]
        result = rfq_global.search_global(jlc, "SN74LV4T08BQAR", limit=4)
        offers = result["parts"][0]["offers"]
        self.assertEqual([o["route"] for o in offers], ["global_sourcing", "global_sourcing"])
        self.assertEqual(offers[0]["code"], "C36672940")
        self.assertEqual(offers[0]["stock"], 3000)
        self.assertEqual(offers[1]["code"], None)
        self.assertEqual(offers[1]["stock"], 0)

    def test_search_global_explicit_providers_skips_provider_fetch(self):
        jlc = MagicMock()
        jlc.api.return_value = {"totalRow": 0, "currentPage": 1, "totalPage": 0, "shopComponentSearchVoList": []}
        result = rfq_global.search_global(jlc, "NE555", providers_list=[" digikey ", "mouser"], limit=5, page=1)
        self.assertEqual(result, {
            "total": 0,
            "page": 1,
            "page_size": 5,
            "total_pages": 0,
            "providers": [{"id": "digikey"}, {"id": "mouser"}],
            "parts": [],
        })
        jlc.api.assert_called_once_with(
            "POST",
            "/overseas-smt-component-order-platform/v1/overseasSmtComponentOrder/componentSearch/shopComponentFuzzySearch",
            {
                "provider": "digikey,mouser",
                "componentModelEn": "NE555",
                "currentPage": 1,
                "pageSize": 5,
            },
        )

    def test_search_global_empty_keyword_lists_providers(self):
        jlc = MagicMock()
        jlc.api.return_value = [{"itemValue": "digikey", "itemName": "DigiKey"}]
        self.assertEqual(
            rfq_global.search_global(jlc, ""),
            {"providers": [{"id": "digikey", "name": "DigiKey"}]},
        )
        jlc.api.assert_called_once_with(
            "GET",
            "/overseas-smt-component-order-platform/v1/overseasSmtComponentOrder/componentSearch/selectShopProviders",
        )

    def test_search_global_validation_errors(self):
        jlc = MagicMock()
        for kwargs in (
            {"keyword": 123},
            {"keyword": "OPN", "limit": 0},
            {"keyword": "OPN", "limit": 51},
            {"keyword": "OPN", "limit": True},
            {"keyword": "OPN", "page": 0},
            {"keyword": "OPN", "page": False},
            {"keyword": "OPN", "providers_list": []},
            {"keyword": "OPN", "providers_list": ["  "]},
            {"keyword": "OPN", "providers_list": "digikey"},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(JlcError):
                rfq_global.search_global(jlc, **kwargs)
        jlc.api.assert_not_called()


class BomFilesAndReadTest(unittest.TestCase):
    def test_bom_files_returns_active_id_and_normalized_entries(self):
        jlc = MagicMock()
        jlc.api.return_value = {
            "total": 2,
            "list": [
                {
                    "bomMatchFileRecordAccessId": "bom-1",
                    "bomFileName": "revA_bom.csv",
                    "fileAccessId": "file-1",
                    "createTime": "2026-12-10 12:30:00",
                    "manualFlag": 1,
                },
                {
                    "bomMatchFileRecordAccessId": "bom-2",
                    "bomFileName": "revB_bom.csv",
                    "fileAccessId": "file-2",
                    "createTime": None,
                    "manualFlag": 0,
                },
            ],
        }
        with patch.object(rfq_global, "active_bom_id", return_value="bom-1"):
            result = rfq_global.bom_files(jlc, limit=25, page=2)
        self.assertEqual(result["active_bom_id"], "bom-1")
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["page"], 2)
        self.assertEqual(len(result["files"]), 2)
        self.assertEqual(result["files"][0]["bom_id"], "bom-1")
        self.assertEqual(result["files"][0]["name"], "revA_bom.csv")
        self.assertEqual(result["files"][0]["file_access_id"], "file-1")
        self.assertIsNotNone(result["files"][0]["created"])
        self.assertTrue(result["files"][0]["manual_flag"])
        self.assertIsNone(result["files"][1]["created"])
        self.assertFalse(result["files"][1]["manual_flag"])
        jlc.api.assert_called_once_with(
            "GET",
            "/overseas-core-platform/bomMatchRecordController/getBomFileList",
            query={"pageNum": 2, "pageSize": 25},
        )

    def test_bom_files_validation(self):
        jlc = MagicMock()
        for limit, page in ((0, 1), (101, 1), (True, 1), (20, 0), (20, False)):
            with self.subTest(limit=limit, page=page), self.assertRaises(JlcError):
                rfq_global.bom_files(jlc, limit=limit, page=page)
        jlc.api.assert_not_called()

    def test_bom_read_autodetects_active_tab_and_normalizes_buckets(self):
        jlc = MagicMock()
        jlc.api.return_value = {
            "jlcStock": [{
                "bomResultAccessId": "row-stock",
                "bomComponentModel": "10k",
                "bomSpecification": "0402",
                "designator": "R1,R2",
                "designatorNum": 2,
                "componentCode": "C25744",
                "componentModel": "0402WGF1002TCE",
                "componentBrand": "UNI-ROYAL",
                "componentLibraryType": "base",
                "recommendNumber": 20,
                "unitPrice": 0.001,
                "privateStockCount": 100,
                "overseasShopStockCount": 0,
                "postStockCount": None,
            }],
            "jlcBuy": [{
                "bomResultAccessId": "row-buy",
                "bomComponentModel": "100nF",
                "bomSpecification": "0402",
                "designator": "C1",
                "designatorNum": 1,
                "componentCode": "C1525",
                "componentModel": "CL05B104KO5NNNC",
                "componentBrand": "Samsung",
                "componentLibraryType": "expand",
                "recommendNumber": 15,
                "unitPrice": 0.002,
                "privateStockCount": 0,
                "overseasShopStockCount": 50,
                "postStockCount": 0,
            }],
            "overseasShop": [{
                "bomResultAccessId": "row-global",
                "bomComponentModel": "TPS62840",
                "bomSpecification": "WSON-6",
                "designator": "U1",
                "designatorNum": 1,
                "componentCode": "C9900167682",
                "componentModel": "TPS62840DLCR",
                "componentBrand": "TI",
                "provider": "digikey",
                "productCodeProvider": "296-TPS62840DLCRCT-ND",
                "sourcePartId": None,
                "overseasShopNumber": 0,
                "overseasStockCount": 999,
                "recommendNumber": 10,
                "unitPrice": 1.85,
                "deliveryTimeWayDays": "7-10",
            }],
            "notSelect": [{
                "bomResultAccessId": "row-notsel",
                "bomComponentModel": "LED",
                "bomSpecification": "0603",
                "designator": "D1",
                "designatorNum": 1,
                "matchType": 1,
                "unhandledReason": "Multiple matches",
                "componentCode": None,
                "componentModel": None,
            }],
            "notMatch": [{
                "bomResultAccessId": "row-unmatched",
                "bomComponentModel": "CUSTOM-IC",
                "bomSpecification": "QFN-16",
                "designator": "U2",
                "designatorNum": 1,
                "matchType": 0,
                "unhandledReason": "Not found",
            }],
        }
        with patch.object(rfq_global, "active_bom_id", return_value="bom-open-1"):
            full = rfq_global.bom_read(jlc, boards=10, only_unmatched=False)
            compact = rfq_global.bom_read(jlc, boards=10, only_unmatched=True)

        self.assertEqual(full["bom_id"], "bom-open-1")
        self.assertEqual(full["boards"], 10)
        self.assertEqual(full["counts"], {
            "jlc_stock": 1,
            "jlc_buy": 1,
            "global_sourcing": 1,
            "not_selected": 1,
            "not_matched": 1,
        })
        self.assertEqual(len(full["jlc_matched"]), 2)
        self.assertEqual(full["jlc_matched"][0]["bucket"], "jlc_stock")
        self.assertEqual(full["jlc_matched"][1]["bucket"], "jlc_buy")
        # overseasShopNumber=0 is preserved (not overwritten by fallback overseasStockCount=999)
        self.assertEqual(full["global_sourcing"][0]["stock"], 0)
        self.assertIsNone(full["global_sourcing"][0]["source_part_id"])
        self.assertEqual(full["not_matched"][0]["bom_row_id"], "row-unmatched")
        self.assertEqual(full["not_selected"][0]["bom_row_id"], "row-notsel")
        self.assertNotIn("jlc_matched", compact)
        self.assertEqual(compact["counts"], full["counts"])

    def test_bom_read_missing_bom_id_falls_back_to_files_and_validation(self):
        jlc = MagicMock()
        jlc.api.return_value = {"total": 1, "list": [{
            "bomMatchFileRecordAccessId": "bom-1",
            "bomFileName": "board.csv",
            "fileAccessId": "f-1",
            "createTime": None,
            "manualFlag": 0,
        }]}
        with patch.object(rfq_global, "active_bom_id", return_value=None):
            fallback = rfq_global.bom_read(jlc)
            listed = rfq_global.bom_read(jlc, list_files=True, limit=10, page=1)
        self.assertIsNone(fallback["bom_id"])
        self.assertEqual(fallback["files"][0]["bom_id"], "bom-1")
        self.assertEqual(listed["page_size"], 10)
        self.assertEqual(listed["total_pages"], 1)

        jlc.api.reset_mock()
        for kwargs in (
            {"bom_id": "bom-1", "boards": 0},
            {"bom_id": "bom-1", "boards": 100001},
            {"bom_id": "bom-1", "boards": True},
            {"bom_id": "bom-1", "only_unmatched": "yes"},
            {"list_files": "yes"},
            {"list_files": True, "limit": 0},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(JlcError):
                rfq_global.bom_read(jlc, **kwargs)
        jlc.api.assert_not_called()


class BomMatchPartTest(unittest.TestCase):
    def _unmatched_response(self):
        return {
            "jlcStock": [],
            "jlcBuy": [],
            "overseasShop": [],
            "notSelect": [],
            "notMatch": [{
                "bomResultAccessId": "row-42",
                "bomComponentModel": "TPS62840DLCR",
                "bomSpecification": "WSON-6",
                "designator": "U1",
                "designatorNum": 1,
                "matchType": 0,
                "unhandledReason": "Not found",
            }],
        }

    def test_match_global_part_updates_verifies_and_refreshes_ui(self):
        jlc = MagicMock()
        readback_raw = {
            "jlcStock": [],
            "jlcBuy": [],
            "overseasShop": [{
                "bomResultAccessId": "row-42",
                "bomComponentModel": "TPS62840DLCR",
                "bomSpecification": "WSON-6",
                "designator": "U1",
                "designatorNum": 1,
                "componentCode": None,
                "componentModel": "TPS62840DLCR",
                "componentBrand": "TI",
                "provider": "digikey",
                "productCodeProvider": "296-TPS62840DLCRCT-ND",
                "sourcePartId": None,
                "overseasShopNumber": 400,
                "recommendNumber": 10,
                "unitPrice": 1.85,
                "deliveryTimeWayDays": "7-10",
            }],
            "notSelect": [],
            "notMatch": [],
        }
        jlc.api.side_effect = [self._unmatched_response(), None, readback_raw]

        fake_cdp = MagicMock()
        fake_cdp.__enter__.return_value = fake_cdp
        fake_cdp.evaluate.return_value = True

        tabs = [{"type": "webview", "url": "https://jlcpcb.com/parts/bom-tool-res/?fileAccessId=bom-9",
                 "webSocketDebuggerUrl": "ws://127.0.0.1:9339/page/1"}]
        with patch.object(jlc_app, "devtools_up", return_value=True), \
                patch.object(jlc_app, "targets", return_value=tabs), \
                patch.object(rfq_global, "Cdp", return_value=fake_cdp):
            result = rfq_global.bom_match_part(
                jlc,
                bom_row_id="row-42",
                source="global",
                boards=5,
                mpn="TPS62840DLCR",
                maker="TI",
                provider="digikey",
                provider_part="296-TPS62840DLCRCT-ND",
                source_part_id=None,
                code=None,
            )

        self.assertEqual(result["bom_id"], "bom-9")
        self.assertEqual(result["bom_row_id"], "row-42")
        self.assertEqual(result["source"], "global")
        self.assertEqual(result["matched"]["provider_part"], "296-TPS62840DLCRCT-ND")
        self.assertEqual(result["counts"]["global_sourcing"], 1)
        self.assertEqual(result["counts"]["not_matched"], 0)
        self.assertTrue(result["ui_refreshed"])

        write_call = jlc.api.call_args_list[1]
        self.assertEqual(write_call.args, (
            "POST",
            "/overseas-core-platform/bomMatchRecordController/updateBomMatchDetail",
            {
                "updateStrategy": 4,
                "fileRecordAccessId": "bom-9",
                "updateBomDetailVoList": [{
                    "matchType": 2,
                    "provider": "digikey",
                    "productCodeProvider": "296-TPS62840DLCRCT-ND",
                    "componentBrand": "TI",
                    "componentModel": "TPS62840DLCR",
                    "bomResultAccessId": "row-42",
                }],
                "loading": False,
            },
        ))
        self.assertNotIn("originType", write_call.args[2]["updateBomDetailVoList"][0])
        self.assertEqual(write_call.kwargs, {"write": True})
        self.assertIn('dispatch?.("app/getMatchResult")', fake_cdp.evaluate.call_args.args[0])

    def test_match_jlcpcb_part_uses_row_comment_and_footprint_and_verifies(self):
        jlc = MagicMock()
        readback_raw = {
            "jlcStock": [{
                "bomResultAccessId": "row-42",
                "bomComponentModel": "TPS62840DLCR",
                "bomSpecification": "WSON-6",
                "designator": "U1",
                "designatorNum": 1,
                "componentCode": "C2654123",
                "componentModel": "TPS62840DLCR",
                "componentBrand": "TI",
                "componentLibraryType": "expand",
                "recommendNumber": 10,
                "unitPrice": 1.2,
                "privateStockCount": 0,
                "overseasShopStockCount": 0,
                "postStockCount": 0,
            }],
            "jlcBuy": [],
            "overseasShop": [],
            "notSelect": [],
            "notMatch": [],
        }
        jlc.api.side_effect = [self._unmatched_response(), None, readback_raw]

        with patch.object(jlc_app, "devtools_up", return_value=False):
            result = rfq_global.bom_match_part(
                jlc,
                bom_row_id="row-42",
                source="jlcpcb",
                bom_id="bom-77",
                boards=5,
                code="C2654123",
                mpn="TPS62840DLCR",
                description="Buck converter",
            )

        self.assertEqual(result["bom_id"], "bom-77")
        self.assertEqual(result["source"], "jlcpcb")
        self.assertEqual(result["matched"]["code"], "C2654123")
        self.assertEqual(result["matched"]["bucket"], "jlc_stock")
        self.assertFalse(result["ui_refreshed"])

        write_call = jlc.api.call_args_list[1]
        self.assertEqual(write_call.args[2], {
            "updateStrategy": 4,
            "fileRecordAccessId": "bom-77",
            "updateBomDetailVoList": [{
                "matchType": 3,
                "componentCode": "C2654123",
                "commentIndex": "TPS62840DLCR",
                "footprintIndex": "WSON-6",
                "bomResultAccessId": "row-42",
                "describe": "Buck converter",
                "componentModelEn": "TPS62840DLCR",
            }],
            "loading": False,
        })
        self.assertEqual(write_call.kwargs, {"write": True})

    def test_ui_refresh_failure_is_swallowed_after_committed_update(self):
        jlc = MagicMock()
        readback_raw = {
            "jlcStock": [],
            "jlcBuy": [],
            "overseasShop": [{
                "bomResultAccessId": "row-42",
                "bomComponentModel": "TPS62840DLCR",
                "bomSpecification": "WSON-6",
                "designator": "U1",
                "designatorNum": 1,
                "componentCode": "C9900167682",
                "componentModel": "TPS62840DLCR",
                "componentBrand": "TI",
                "provider": "digikey",
                "productCodeProvider": "296-TPS62840DLCRCT-ND",
                "sourcePartId": "sp-1",
                "overseasShopNumber": 400,
                "recommendNumber": 10,
                "unitPrice": 1.85,
                "deliveryTimeWayDays": "7-10",
            }],
            "notSelect": [],
            "notMatch": [],
        }
        jlc.api.side_effect = [self._unmatched_response(), None, readback_raw]
        tabs = [{"type": "page", "url": "https://jlcpcb.com/parts/bom-tool-res/?fileAccessId=bom-9",
                 "webSocketDebuggerUrl": "ws://127.0.0.1:9339/page/1"}]
        with patch.object(jlc_app, "devtools_up", return_value=True), \
                patch.object(jlc_app, "targets", return_value=tabs), \
                patch.object(rfq_global, "Cdp", side_effect=RuntimeError("ws dropped")):
            result = rfq_global.bom_match_part(
                jlc,
                bom_row_id="row-42",
                source="global",
                bom_id="bom-9",
                mpn="TPS62840DLCR",
                maker="TI",
                provider="digikey",
                provider_part="296-TPS62840DLCRCT-ND",
                source_part_id="sp-1",
                code="C9900167682",
            )
        self.assertEqual(result["matched"]["bom_row_id"], "row-42")
        self.assertFalse(result["ui_refreshed"])
        write_entry = jlc.api.call_args_list[1].args[2]["updateBomDetailVoList"][0]
        self.assertEqual(write_entry["sourcePartId"], "sp-1")
        self.assertEqual(write_entry["componentCode"], "C9900167682")
        self.assertNotIn("originType", write_entry)

    def test_unknown_bom_row_id_refused_without_write(self):
        jlc = MagicMock()
        jlc.api.return_value = self._unmatched_response()
        with self.assertRaisesRegex(JlcError, "row-missing"):
            rfq_global.bom_match_part(
                jlc,
                bom_row_id="row-missing",
                source="jlcpcb",
                bom_id="bom-77",
                code="C2654123",
                mpn="TPS62840DLCR",
            )
        self.assertEqual(jlc.api.call_count, 1)

    def test_readback_mismatch_raises(self):
        jlc = MagicMock()
        jlc.api.side_effect = [self._unmatched_response(), None, self._unmatched_response()]
        with self.assertRaisesRegex(JlcError, "did not appear in jlc_matched"):
            rfq_global.bom_match_part(
                jlc,
                bom_row_id="row-42",
                source="jlcpcb",
                bom_id="bom-77",
                code="C2654123",
                mpn="TPS62840DLCR",
            )
        jlc.api.side_effect = [self._unmatched_response(), None, self._unmatched_response()]
        with self.assertRaisesRegex(JlcError, "SMT catalog"):
            rfq_global.bom_match_part(
                jlc,
                bom_row_id="row-42",
                source="global",
                bom_id="bom-77",
                code="C917473",
                mpn="BZX84C4V7-E3-08",
                maker="Vishay",
                provider="rscomponents",
                provider_part="BZX84C4V7-E3-08",
                source_part_id="1652863",
            )

    def test_invalid_inputs_refused_before_api(self):
        jlc = MagicMock()
        bad_calls = [
            {"bom_row_id": "", "source": "jlcpcb", "bom_id": "bom-1", "code": "C123", "mpn": "X"},
            {"bom_row_id": "r1", "source": "other", "bom_id": "bom-1", "code": "C123", "mpn": "X"},
            {"bom_row_id": "r1", "source": "jlcpcb", "bom_id": "bom-1", "code": "c123", "mpn": "X"},
            {"bom_row_id": "r1", "source": "jlcpcb", "bom_id": "bom-1", "code": "BAD", "mpn": "X"},
            {"bom_row_id": "r1", "source": "jlcpcb", "bom_id": "bom-1", "code": None, "mpn": "X"},
            {"bom_row_id": "r1", "source": "jlcpcb", "bom_id": "bom-1", "code": "C123", "mpn": ""},
            {"bom_row_id": "r1", "source": "global", "bom_id": "bom-1", "code": "c123",
             "mpn": "X", "maker": "TI", "provider": "digikey", "provider_part": "P1"},
            {"bom_row_id": "r1", "source": "global", "bom_id": "bom-1",
             "mpn": "X", "maker": "TI", "provider": "", "provider_part": "P1"},
            {"bom_row_id": "r1", "source": "global", "bom_id": "bom-1",
             "mpn": "X", "maker": "", "provider": "digikey", "provider_part": "P1"},
            {"bom_row_id": "r1", "source": "global", "bom_id": "bom-1",
             "mpn": "X", "maker": "TI", "provider": "digikey", "provider_part": ""},
        ]
        for kwargs in bad_calls:
            with self.subTest(kwargs=kwargs), self.assertRaises(JlcError):
                rfq_global.bom_match_part(jlc, **kwargs)
        jlc.api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
