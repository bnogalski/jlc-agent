"""The MCP server's tool list and annotations, and its refusals, which happen before any connection."""

import asyncio
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch

HAVE_MCP = importlib.util.find_spec("mcp") is not None


@unittest.skipUnless(HAVE_MCP, "needs the mcp extra")
class ToolsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from jlc_agent import mcp_server
        cls.server = mcp_server
        cls.tools = {t.name: t for t in asyncio.run(mcp_server.server.list_tools())}

    def test_every_tool_is_described_and_annotated(self):
        self.assertGreaterEqual(len(self.tools), 25)
        for name, tool in self.tools.items():
            self.assertTrue(name.startswith("jlc_"), name)
            self.assertTrue((tool.description or "").strip(), name)
            self.assertIsNotNone(tool.annotations, name)

    def test_descriptions_document_the_catalogue_route_contract(self):
        # E2E 2026-12-13: the model had no way to learn from the tools themselves that a
        # jlc_global_search code is a Global Sourcing componentCode the RFQ form cannot resolve.
        # The descriptions now carry that warning and the preview's part_status signal.
        search = self.tools["jlc_global_search"].description or ""
        self.assertIn("route", search)
        self.assertIn("SMT catalogue", search)
        preview = self.tools["jlc_rfq_preview"].description or ""
        self.assertIn("part_status", preview)
        self.assertIn("global_sourcing", preview)
        self.assertIn("clear_rows", preview)
        apply_tool = self.tools["jlc_rfq_apply_draft"].description or ""
        self.assertIn("hint", apply_tool)
        self.assertIn("clear_rows", apply_tool)

    def hints(self, name):
        # as the client receives them; mcp 1.x names the fields in camelCase, 2.x in snake_case
        annotations = self.tools[name].annotations
        assert annotations is not None
        hints = annotations.model_dump(by_alias=True, exclude_none=True)
        return {camel: hints.get(camel, hints.get(snake)) for camel, snake in (
            ("readOnlyHint", "read_only_hint"), ("destructiveHint", "destructive_hint"),
        )}

    def test_only_reads_claim_to_be_read_only(self):
        read_only = {n for n in self.tools if self.hints(n).get("readOnlyHint")}
        for name in ("jlc_api_write", "jlc_message", "jlc_quote", "jlc_start", "jlc_open", "jlc_trace",
                     "jlc_cpl_check", "jlc_preflight", "jlc_rfq_apply_draft", "jlc_bom_tool_match",
                     "jlc_ui_click"):
            self.assertNotIn(name, read_only)
        for name in ("jlc_orders", "jlc_order", "jlc_messages", "jlc_parts", "jlc_inventory",
                     "jlc_api", "jlc_endpoints", "jlc_rfq_order_guide", "jlc_rfq_read",
                     "jlc_rfq_preview", "jlc_rfq_history", "jlc_global_search", "jlc_bom_tool_read",
                     "jlc_screen_read"):
            self.assertIn(name, read_only)
        self.assertTrue(self.hints("jlc_api_write")["destructiveHint"])
        self.assertFalse(self.hints("jlc_bom_tool_match")["destructiveHint"])
        self.assertFalse(self.hints("jlc_ui_click")["destructiveHint"])

    def test_rfq_profile_exposes_focused_tool_set(self):
        rfq_server = self.server.build_server("rfq")
        rfq_tools = {t.name for t in asyncio.run(rfq_server.list_tools())}
        self.assertEqual(rfq_tools, set(self.server.RFQ_PROFILE_TOOLS))
        self.assertEqual(len(rfq_tools), 13)
        with self.assertRaises(ValueError):
            self.server.build_server("unknown")  # type: ignore[arg-type]

    def test_refusals_come_before_any_connection_with_their_reason(self):
        # a ToolError is what the SDK passes to the client with its message intact
        with self.assertRaisesRegex(self.server.ToolError, "use jlc_api_write"):
            self.server.jlc_api("POST", "/overseas-pcb-order/v1/msgCustomerMessage/replyMsgMessage")
        for call in (self.server.jlc_api, self.server.jlc_api_write):
            with self.assertRaisesRegex(self.server.ToolError, "never makes that call"):
                call("POST", "overseas-pcb-order/v1/orderTrade/paySupplement")


@unittest.skipUnless(HAVE_MCP, "needs the mcp extra")
class RfqPrimitivesMcpTest(unittest.TestCase):
    def test_stdio_initialize_list_tools_and_refusals(self):
        frames = [
            {"id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-03-26", "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"}}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
            {"id": 3, "method": "tools/call", "params": {"name": "jlc_parts", "arguments": {"keyword": "OPN", "page": 0}}},
            {"id": 4, "method": "tools/call", "params": {"name": "jlc_rfq_order_guide", "arguments": {"items": []}}},
            {"id": 5, "method": "tools/call", "params": {"name": "jlc_inventory", "arguments": {"codes": []}}},
            {"id": 6, "method": "tools/call", "params": {"name": "jlc_rfq_preview", "arguments": {"parts": []}}},
            {"id": 7, "method": "tools/call", "params": {"name": "jlc_rfq_history", "arguments": {"limit": 0}}},
            {"id": 8, "method": "tools/call", "params": {"name": "jlc_global_search", "arguments": {"keyword": "OPN", "limit": 0}}},
            {"id": 9, "method": "tools/call", "params": {"name": "jlc_bom_tool_read", "arguments": {"list_files": True, "limit": 0}}},
            {"id": 10, "method": "tools/call", "params": {"name": "jlc_bom_tool_read", "arguments": {"boards": 0}}},
            {"id": 11, "method": "tools/call", "params": {
                "name": "jlc_bom_tool_match",
                "arguments": {"bom_row_id": "r1", "source": "jlcpcb", "code": "bad", "mpn": "OPN"},
            }},
        ]
        # Keep stdin open while replies are being generated; EOF shuts down the SDK task group.
        with subprocess.Popen([sys.executable, "-B", "-m", "jlc_agent.mcp_server"],
                              cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as proc:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(1) as pool:
                try:
                    stdin, stdout = proc.stdin, proc.stdout
                    assert stdin is not None and stdout is not None

                    def exchange():
                        replies = {}
                        for frame in frames:
                            stdin.write(json.dumps(dict(frame, jsonrpc="2.0")) + "\n")
                            stdin.flush()
                            if "id" in frame:
                                reply = json.loads(stdout.readline())
                                replies[reply["id"]] = reply
                        return replies
                    replies = pool.submit(exchange).result(timeout=20)
                finally:
                    proc.terminate()
        self.assertEqual(replies[1]["result"]["serverInfo"]["name"], "jlc-agent")
        tools = {t["name"]: t for t in replies[2]["result"]["tools"]}
        rfq_tools = {name for name in tools if name.startswith("jlc_rfq_")}
        self.assertEqual(rfq_tools, {
            "jlc_rfq_order_guide",
            "jlc_rfq_read",
            "jlc_rfq_preview",
            "jlc_rfq_apply_draft",
            "jlc_rfq_history",
        })
        for retired in ("jlc_rfq_open", "jlc_rfq_stock", "jlc_global_providers", "jlc_bom_files",
                        "jlc_bom_read", "jlc_bom_match_part"):
            self.assertNotIn(retired, tools)
        self.assertFalse(any("rfq_case" in name or "_case" in name for name in tools))
        self.assertFalse(any("submit" in name for name in tools))

        parts_schema = tools["jlc_parts"]["inputSchema"]
        self.assertEqual(set(parts_schema["properties"]), {"keyword", "limit", "page"})
        self.assertEqual(parts_schema["required"], ["keyword"])
        self.assertEqual(parts_schema["properties"]["page"]["type"], "integer")
        self.assertEqual(parts_schema["properties"]["page"]["default"], 1)

        expected = {
            "jlc_open": ({"what", "wait_ready"}, ["what"], False),
            "jlc_inventory": ({"search", "limit", "codes"}, [], True),
            "jlc_rfq_order_guide": ({"items"}, ["items"], True),
            "jlc_rfq_read": (set(), [], True),
            "jlc_rfq_preview": ({"parts", "owned_rows", "remove_rows", "clear_rows"}, [], True),
            "jlc_rfq_apply_draft": ({"parts", "digest", "owned_rows", "remove_rows", "clear_rows"}, [], False),
            "jlc_rfq_history": ({"limit", "page", "search"}, [], True),
            "jlc_global_search": ({"keyword", "providers", "limit", "page"}, [], True),
            "jlc_bom_tool_read": ({"bom_id", "boards", "only_unmatched", "list_files", "limit", "page"}, [], True),
            "jlc_bom_tool_match": (
                {
                    "bom_row_id", "source", "code", "mpn", "maker",
                    "provider", "provider_part", "source_part_id", "description", "bom_id", "boards",
                },
                ["bom_row_id", "source"],
                False,
            ),
        }
        for name, (keys, required, readonly) in expected.items():
            with self.subTest(name=name):
                spec = tools[name]
                schema = spec["inputSchema"]
                self.assertEqual(set(schema.get("properties", {})), keys)
                self.assertEqual(schema.get("required", []), required)
                hints = spec["annotations"]
                self.assertIs(hints.get("readOnlyHint", hints.get("read_only_hint")), readonly)
                self.assertIs(hints.get("openWorldHint", hints.get("open_world_hint")), True)
                if not readonly:
                    self.assertIs(hints.get("destructiveHint", hints.get("destructive_hint")), False)

        for call_id, snippet in (
            (3, "positive integer"),
            (4, "1 to 5"),
            (5, "1 to 20"),
            (6, "nonempty list"),
            (7, "1 to 100"),
            (8, "1 to 50"),
            (9, "1 to 100"),
            (10, "1 to 100000"),
            (11, "Invalid C-code"),
        ):
            with self.subTest(call_id=call_id):
                self.assertTrue(replies[call_id]["result"]["isError"])
                self.assertIn(snippet, replies[call_id]["result"]["content"][0]["text"])

    def test_stdio_rfq_profile_flag_exposes_only_rfq_tools(self):
        from jlc_agent.mcp_server import RFQ_PROFILE_TOOLS
        frames = [
            {"id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-03-26", "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"}}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
        ]
        with subprocess.Popen([sys.executable, "-B", "-m", "jlc_agent.mcp_server", "--profile", "rfq"],
                              cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as proc:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(1) as pool:
                try:
                    stdin, stdout = proc.stdin, proc.stdout
                    assert stdin is not None and stdout is not None

                    def exchange():
                        replies = {}
                        for frame in frames:
                            stdin.write(json.dumps(dict(frame, jsonrpc="2.0")) + "\n")
                            stdin.flush()
                            if "id" in frame:
                                reply = json.loads(stdout.readline())
                                replies[reply["id"]] = reply
                        return replies
                    replies = pool.submit(exchange).result(timeout=20)
                finally:
                    proc.terminate()
        tool_names = {t["name"] for t in replies[2]["result"]["tools"]}
        self.assertEqual(tool_names, set(RFQ_PROFILE_TOOLS))

    def test_jlc_parts_pagination_and_validation(self):
        from jlc_agent import account, mcp_server

        fake_session = MagicMock()
        fake_session.__enter__.return_value = fake_session
        with patch.object(account, "Session", return_value=fake_session) as session_cls, \
                patch.object(account, "parts", wraps=account.parts) as parts_fn:
            fake_session.api.return_value = {"componentPageInfo": {"total": 25, "list": []}}
            result = mcp_server.jlc_parts("OPN", limit=15, page=2)
            self.assertEqual(result, {"total": 25, "page": 2, "page_size": 15, "total_pages": 2, "parts": []})
            session_cls.assert_called_once()

            session_cls.reset_mock()
            parts_fn.reset_mock()
            for bad_page in (0, -1, True, False):
                with self.subTest(page=bad_page), self.assertRaisesRegex(mcp_server.ToolError, "positive integer"):
                    mcp_server.jlc_parts("OPN", page=bad_page)
            session_cls.assert_not_called()

    def test_rfq_order_guide_and_inventory_forwarding(self):
        from jlc_agent import account, mcp_server, rfq_attrition
        from jlc_agent.app import JlcError

        items = [{"code": "C123", "mpn": "OPN", "boards": 10, "per_board": 2, "side": "Single-Sided"}]
        guide_result = {"observed_at_utc": "2026-12-09T00:00:00Z", "items": []}
        stock_result = {"account_fingerprint": "a" * 64, "observed_at_utc": "2026-12-09T00:00:00Z", "stock": {}}
        with patch.object(rfq_attrition, "read_order_guide", return_value=guide_result) as guide_fn, \
                patch.object(account, "query_inventory", return_value=stock_result) as inv_fn:
            self.assertEqual(mcp_server.jlc_rfq_order_guide(items), guide_result)
            guide_fn.assert_called_once_with(items)
            self.assertEqual(mcp_server.jlc_inventory(codes=["C123"]), stock_result)
            inv_fn.assert_called_once_with(search="", limit=50, codes=["C123"])

            guide_fn.side_effect = JlcError("bad guide")
            with self.assertRaisesRegex(mcp_server.ToolError, "bad guide"):
                mcp_server.jlc_rfq_order_guide(items)
            inv_fn.side_effect = JlcError("account changed")
            with self.assertRaisesRegex(mcp_server.ToolError, "account changed"):
                mcp_server.jlc_inventory(codes=["C123"])

    def test_open_history_and_remove_forwarding(self):
        from jlc_agent import account, mcp_server, rfq

        history_result = {"total": 1, "page": 1, "page_size": 20, "total_pages": 1, "quotes": []}
        open_result = {"what": "request_quote", "url": rfq.URL, "opened": True, "already_open": False}
        removals = [{"row": 1, "code": "C123"}]
        with patch.object(rfq, "open_page", return_value=open_result) as open_fn, \
                patch.object(rfq, "preview", return_value={"digest": "a" * 64}) as preview_fn, \
                patch.object(rfq, "apply_draft", return_value={"status": "applied"}) as apply_fn, \
                patch.object(account, "rfq_history", return_value=history_result) as history_fn:
            self.assertEqual(mcp_server.jlc_open("request_quote"), open_result)
            open_fn.assert_called_once_with("request_quote", wait_ready=True)
            self.assertEqual(mcp_server.jlc_rfq_preview(remove_rows=removals), {"digest": "a" * 64})
            preview_fn.assert_called_once_with(None, None, removals, None)
            self.assertEqual(mcp_server.jlc_rfq_apply_draft(digest="a" * 64, remove_rows=removals),
                             {"status": "applied"})
            apply_fn.assert_called_once_with(None, "a" * 64, None, removals, None)
            self.assertEqual(mcp_server.jlc_rfq_history(limit=10, page=2, search="C123"), history_result)
            history_fn.assert_called_once_with(None, limit=10, page=2, search="C123")

        with patch.object(account, "Session") as session_cls:
            with self.assertRaisesRegex(mcp_server.ToolError, "1 to 100"):
                mcp_server.jlc_rfq_history(limit=101)
            session_cls.assert_not_called()

    def test_global_sourcing_and_bom_tools_forwarding(self):
        from jlc_agent import mcp_server, rfq_global
        from jlc_agent.app import JlcError

        with patch.object(rfq_global, "search_global", return_value={"total": 1, "parts": []}) as search_fn, \
                patch.object(rfq_global, "bom_read", return_value={"bom_id": "b1", "counts": {}}) as read_fn, \
                patch.object(rfq_global, "bom_match_part", return_value={"bom_id": "b1", "source": "global"}) as match_fn:
            self.assertEqual(
                mcp_server.jlc_global_search("STM32", providers=["digikey"], limit=5, page=2),
                {"total": 1, "parts": []},
            )
            search_fn.assert_called_once_with(None, "STM32", providers_list=["digikey"], limit=5, page=2)

            self.assertEqual(
                mcp_server.jlc_bom_tool_read(bom_id="b1", boards=20, only_unmatched=True, list_files=False, limit=10, page=2),
                {"bom_id": "b1", "counts": {}},
            )
            read_fn.assert_called_once_with(
                None, bom_id="b1", boards=20, only_unmatched=True, list_files=False, limit=10, page=2,
            )

            self.assertEqual(
                mcp_server.jlc_bom_tool_match(
                    bom_row_id="r1",
                    source="global",
                    mpn="TPS62840",
                    maker="TI",
                    provider="digikey",
                    provider_part="296-1",
                    source_part_id=None,
                    code=None,
                    bom_id="b1",
                    boards=10,
                ),
                {"bom_id": "b1", "source": "global"},
            )
            match_fn.assert_called_once_with(
                None,
                bom_row_id="r1",
                source="global",
                bom_id="b1",
                boards=10,
                code=None,
                mpn="TPS62840",
                maker="TI",
                provider="digikey",
                provider_part="296-1",
                source_part_id=None,
                description=None,
            )

            match_fn.side_effect = JlcError("row not found")
            with self.assertRaisesRegex(mcp_server.ToolError, "row not found"):
                mcp_server.jlc_bom_tool_match(bom_row_id="r1", source="jlcpcb", code="C123", mpn="OPN")

        with patch.object(rfq_global, "Session") as session_cls:
            with self.assertRaisesRegex(mcp_server.ToolError, "1 to 50"):
                mcp_server.jlc_global_search("OPN", limit=51)
            session_cls.assert_not_called()


if __name__ == "__main__":
    unittest.main()
