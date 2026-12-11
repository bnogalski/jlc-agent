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
                     "jlc_cpl_check", "jlc_preflight", "jlc_rfq_open", "jlc_rfq_apply_draft",
                     "jlc_bom_match_part"):
            self.assertNotIn(name, read_only)
        for name in ("jlc_orders", "jlc_order", "jlc_messages", "jlc_parts", "jlc_api", "jlc_endpoints",
                     "jlc_rfq_order_guide", "jlc_rfq_stock", "jlc_rfq_read", "jlc_rfq_preview", "jlc_rfq_history",
                     "jlc_global_providers", "jlc_global_search", "jlc_bom_files", "jlc_bom_read"):
            self.assertIn(name, read_only)
        self.assertTrue(self.hints("jlc_api_write")["destructiveHint"])
        self.assertFalse(self.hints("jlc_bom_match_part")["destructiveHint"])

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
            {"id": 5, "method": "tools/call", "params": {"name": "jlc_rfq_stock", "arguments": {"codes": []}}},
            {"id": 6, "method": "tools/call", "params": {"name": "jlc_rfq_preview", "arguments": {"parts": []}}},
            {"id": 7, "method": "tools/call", "params": {"name": "jlc_rfq_history", "arguments": {"limit": 0}}},
            {"id": 8, "method": "tools/call", "params": {"name": "jlc_global_search", "arguments": {"keyword": "  "}}},
            {"id": 9, "method": "tools/call", "params": {"name": "jlc_bom_files", "arguments": {"limit": 0}}},
            {"id": 10, "method": "tools/call", "params": {"name": "jlc_bom_read", "arguments": {"boards": 0}}},
            {"id": 11, "method": "tools/call", "params": {
                "name": "jlc_bom_match_part",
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
            "jlc_rfq_open",
            "jlc_rfq_order_guide",
            "jlc_rfq_stock",
            "jlc_rfq_read",
            "jlc_rfq_preview",
            "jlc_rfq_apply_draft",
            "jlc_rfq_history",
        })
        self.assertFalse(any("rfq_case" in name or "_case" in name for name in tools))
        self.assertFalse(any("submit" in name for name in tools))

        parts_schema = tools["jlc_parts"]["inputSchema"]
        self.assertEqual(set(parts_schema["properties"]), {"keyword", "limit", "page"})
        self.assertEqual(parts_schema["required"], ["keyword"])
        self.assertEqual(parts_schema["properties"]["page"]["type"], "integer")
        self.assertEqual(parts_schema["properties"]["page"]["default"], 1)

        expected_rfq = {
            "jlc_rfq_open": ({"page"}, ["page"], False),
            "jlc_rfq_order_guide": ({"items"}, ["items"], True),
            "jlc_rfq_stock": ({"codes"}, ["codes"], True),
            "jlc_rfq_read": (set(), [], True),
            "jlc_rfq_preview": ({"parts", "owned_rows", "remove_rows"}, [], True),
            "jlc_rfq_apply_draft": ({"parts", "digest", "owned_rows", "remove_rows"}, [], False),
            "jlc_rfq_history": ({"limit", "page", "search"}, [], True),
            "jlc_global_providers": (set(), [], True),
            "jlc_global_search": ({"keyword", "providers", "limit", "page"}, ["keyword"], True),
            "jlc_bom_files": ({"limit", "page"}, [], True),
            "jlc_bom_read": ({"bom_id", "boards", "only_unmatched"}, [], True),
            "jlc_bom_match_part": (
                {
                    "bom_row_id", "source", "code", "mpn", "maker",
                    "provider", "provider_part", "source_part_id", "description", "bom_id", "boards",
                },
                ["bom_row_id", "source"],
                False,
            ),
        }
        for name, (keys, required, readonly) in expected_rfq.items():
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
            (8, "nonblank string"),
            (9, "1 to 100"),
            (10, "1 to 100000"),
            (11, "Invalid C-code"),
        ):
            with self.subTest(call_id=call_id):
                self.assertTrue(replies[call_id]["result"]["isError"])
                self.assertIn(snippet, replies[call_id]["result"]["content"][0]["text"])

    def test_jlc_parts_pagination_and_validation(self):
        from jlc_agent import account, mcp_server

        fake_session = MagicMock()
        fake_session.__enter__.return_value = fake_session
        with patch.object(mcp_server, "Session", return_value=fake_session) as session_cls, \
                patch.object(account, "parts", return_value={"total": 25, "parts": []}) as parts_fn:
            result = mcp_server.jlc_parts("OPN", limit=15, page=2)
            self.assertEqual(result, {"total": 25, "parts": []})
            parts_fn.assert_called_once_with(fake_session, "OPN", 15, page=2)
            session_cls.assert_called_once()

            session_cls.reset_mock()
            parts_fn.reset_mock()
            for bad_page in (0, -1, True, False):
                with self.subTest(page=bad_page), self.assertRaisesRegex(mcp_server.ToolError, "positive integer"):
                    mcp_server.jlc_parts("OPN", page=bad_page)
            session_cls.assert_not_called()
            parts_fn.assert_not_called()

    def test_rfq_order_guide_and_stock_forwarding(self):
        from jlc_agent import mcp_server, rfq_attrition, rfq_stock
        from jlc_agent.app import JlcError

        items = [{"code": "C123", "mpn": "OPN", "boards": 10, "per_board": 2, "side": "Single-Sided"}]
        guide_result = {"observed_at_utc": "2026-12-09T00:00:00Z", "items": []}
        stock_result = {"account_fingerprint": "a" * 64, "observed_at_utc": "2026-12-09T00:00:00Z", "stock": {}}
        with patch.object(rfq_attrition, "read_order_guide", return_value=guide_result) as guide_fn, \
                patch.object(rfq_stock, "read_stock_batch", return_value=stock_result) as stock_fn:
            self.assertEqual(mcp_server.jlc_rfq_order_guide(items), guide_result)
            guide_fn.assert_called_once_with(items)
            self.assertEqual(mcp_server.jlc_rfq_stock(["C123"]), stock_result)
            stock_fn.assert_called_once_with(["C123"])

            guide_fn.side_effect = JlcError("bad guide")
            with self.assertRaisesRegex(mcp_server.ToolError, "bad guide"):
                mcp_server.jlc_rfq_order_guide(items)
            stock_fn.side_effect = JlcError("account changed")
            with self.assertRaisesRegex(mcp_server.ToolError, "account changed"):
                mcp_server.jlc_rfq_stock(["C123"])

    def test_rfq_open_history_and_remove_forwarding(self):
        from jlc_agent import account, mcp_server, rfq

        fake_session = MagicMock()
        fake_session.__enter__.return_value = fake_session
        history_result = {"total": 1, "page": 1, "page_size": 20, "quotes": []}
        open_result = {"page": "request_quote", "url": rfq.URL, "opened": True, "already_open": False}
        removals = [{"row": 1, "code": "C123"}]
        with patch.object(rfq, "open_rfq_page", return_value=open_result) as open_fn, \
                patch.object(rfq, "preview", return_value={"digest": "a" * 64}) as preview_fn, \
                patch.object(rfq, "apply_draft", return_value={"status": "applied"}) as apply_fn, \
                patch.object(mcp_server, "Session", return_value=fake_session) as session_cls, \
                patch.object(account, "rfq_history", return_value=history_result) as history_fn:
            self.assertEqual(mcp_server.jlc_rfq_open("request_quote"), open_result)
            open_fn.assert_called_once_with("request_quote")
            self.assertEqual(mcp_server.jlc_rfq_preview(remove_rows=removals), {"digest": "a" * 64})
            preview_fn.assert_called_once_with(None, None, removals)
            self.assertEqual(mcp_server.jlc_rfq_apply_draft(digest="a" * 64, remove_rows=removals),
                             {"status": "applied"})
            apply_fn.assert_called_once_with(None, "a" * 64, None, removals)
            self.assertEqual(mcp_server.jlc_rfq_history(limit=10, page=2, search="C123"), history_result)
            history_fn.assert_called_once_with(fake_session, limit=10, page=2, search="C123")
            session_cls.assert_called_once()

            session_cls.reset_mock()
            history_fn.reset_mock()
            with self.assertRaisesRegex(mcp_server.ToolError, "1 to 100"):
                mcp_server.jlc_rfq_history(limit=101)
            session_cls.assert_not_called()
            history_fn.assert_not_called()

    def test_global_sourcing_and_bom_tools_forwarding(self):
        from jlc_agent import mcp_server, rfq_global
        from jlc_agent.app import JlcError

        fake_session = MagicMock()
        fake_session.__enter__.return_value = fake_session
        with patch.object(mcp_server, "Session", return_value=fake_session) as session_cls, \
                patch.object(rfq_global, "providers", return_value=[{"id": "digikey", "name": "DigiKey"}]) as prov_fn, \
                patch.object(rfq_global, "search_global", return_value={"total": 1, "parts": []}) as search_fn, \
                patch.object(rfq_global, "bom_files", return_value={"total": 1, "files": []}) as files_fn, \
                patch.object(rfq_global, "bom_read", return_value={"bom_id": "b1", "counts": {}}) as read_fn, \
                patch.object(rfq_global, "bom_match_part", return_value={"bom_id": "b1", "source": "global"}) as match_fn:
            self.assertEqual(mcp_server.jlc_global_providers(), [{"id": "digikey", "name": "DigiKey"}])
            prov_fn.assert_called_once_with(fake_session)

            self.assertEqual(
                mcp_server.jlc_global_search("STM32", providers=["digikey"], limit=5, page=2),
                {"total": 1, "parts": []},
            )
            search_fn.assert_called_once_with(fake_session, "STM32", providers_list=["digikey"], limit=5, page=2)

            self.assertEqual(mcp_server.jlc_bom_files(limit=10, page=2), {"total": 1, "files": []})
            files_fn.assert_called_once_with(fake_session, limit=10, page=2)

            self.assertEqual(
                mcp_server.jlc_bom_read(bom_id="b1", boards=20, only_unmatched=True),
                {"bom_id": "b1", "counts": {}},
            )
            read_fn.assert_called_once_with(fake_session, bom_id="b1", boards=20, only_unmatched=True)

            self.assertEqual(
                mcp_server.jlc_bom_match_part(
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
                fake_session,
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
                mcp_server.jlc_bom_match_part(bom_row_id="r1", source="jlcpcb", code="C123", mpn="OPN")

            session_cls.reset_mock()
            with self.assertRaisesRegex(mcp_server.ToolError, "1 to 50"):
                mcp_server.jlc_global_search("OPN", limit=51)
            session_cls.assert_not_called()


if __name__ == "__main__":
    unittest.main()
