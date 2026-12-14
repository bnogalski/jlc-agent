"""jlc_screen_read and jlc_ui_click: the DOM screen dump and the transaction-guarded click.

Offline like the RFQ form tests: a FakeScreenCdp stands in for the JLCONE card and implements
the page-side contract of screen.READ/CLICK/FOCUS over a plain element list, so the Python
side (matching, refusal, post-click state) is exercised without JLCONE or a network.
"""

import asyncio
import importlib.util
import json
import unittest
from unittest.mock import patch

from jlc_agent import app as jlc_app, screen
from jlc_agent.app import JlcError

SITE = "https://jlcpcb.com"
PAGE_URL = SITE + "/parts/componentSearch"
RFQ_PAGE_URL = SITE + "/parts/request-quote"


def page(**overrides):
    base = {
        "url": PAGE_URL,
        "title": "JLCPCB Parts Search",
        "focused": True,
        "elements": [
            {"tag": "button", "text": "Order Guide", "role": "button"},
            {"tag": "button", "text": "+ Add Part", "role": "button", "type": "button"},
            {"tag": "a", "text": "Order Status", "role": "link", "href": "/user-center/orders",
             "selectors": ["a.orders", "a[href='/user-center/orders']"],
             "navigate": SITE + "/user-center/orders"},
            {"tag": "input", "text": "search parts", "role": "textbox", "type": "text",
             "name": "keyword", "id": "search", "selectors": ["#search", "input[name='keyword']"]},
            {"tag": "select", "text": "Package", "role": "combobox", "name": "package"},
            {"tag": "button", "text": "Checkout", "role": "button", "selectors": ["#checkout"]},
            {"tag": "button", "text": "Save to Cart", "role": "button"},
            {"tag": "button", "text": "Submit Quote", "role": "button"},
        ],
        "headings": [{"tag": "h1", "text": "JLCPCB Parts Search"}],
        "text": "Order Guide + Add Part Order Status search parts Package Checkout Save to Cart Submit Quote",
    }
    base.update(overrides)
    return base


class FakeScreenCdp:
    """The page side of screen.READ / screen.CLICK / screen.FOCUS over a plain element list."""

    def __init__(self, state):
        self.page = state
        self.clicks = []
        self.mutate_after_find = None  # (old text, new text): the page changes between find and click

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def pump(self, seconds):
        pass

    def evaluate(self, expression, timeout):
        if expression == screen.FOCUS:
            return {"url": self.page["url"], "title": self.page["title"],
                    "focused": bool(self.page.get("focused", True))}
        script, args = expression.rsplit("(...", 1)
        values = json.loads(args[:-1])
        if script == screen.READ:
            return self._read(*values)
        if script == screen.CLICK:
            return self._click_js(*values)
        raise AssertionError(f"unexpected script: {script[:60]!r}")

    def _read(self, limit, text_limit):
        elements = []
        for entry in self.page["elements"]:
            clean = {k: v for k, v in entry.items() if k not in ("selectors", "navigate")}
            elements.append(clean)
        total = len(elements)
        return {"url": self.page["url"], "title": self.page["title"],
                "focused": bool(self.page.get("focused", True)),
                "elements": elements[:limit], "elements_total": total,
                "elements_truncated": total > limit,
                "headings": [dict(h) for h in self.page["headings"]],
                "text": " ".join(self.page["text"].split())[:text_limit]}

    def _pool(self):
        return [e for e in self.page["elements"] if not e.get("disabled")]

    def _describe(self, entry, index):
        described = {"index": index, "tag": entry["tag"], "role": entry.get("role"),
                     "text": entry.get("text")}
        for key in ("href", "type", "name", "id", "action"):
            if entry.get(key) is not None:
                described[key] = entry[key]
        return described

    def _not_found(self, reference):
        pool = self._pool()
        def score(entry):
            text = " ".join((entry.get("text") or "").lower().split())
            prefix = 0
            while prefix < min(len(text), len(reference)) and text[prefix] == reference[prefix]:
                prefix += 1
            share = 0.5 if reference and (reference in text or text in reference) else 0
            return share + prefix / max(1, max(len(text), len(reference)))
        order = sorted(range(len(pool)), key=lambda i: (-score(pool[i]), i))
        return {"base": pool, "picked": None, "matches": [], "reason": "not_found",
                "candidates": [self._describe(pool[i], i) for i in order[:20]]}

    def _resolve(self, mode, primary, secondary):
        if mode == "selector":
            pool = self._pool()
            hits = [e for e in pool if primary in e.get("selectors", [])]
            if len(hits) == 1:
                index = pool.index(hits[0])
                return {"base": pool, "picked": index, "matches": [self._describe(hits[0], index)]}
            if len(hits) > 1:
                return {"base": pool, "picked": None, "matches": [], "reason": "ambiguous",
                        "candidates": [self._describe(e, pool.index(e)) for e in hits[:20]]}
            return self._not_found(primary)
        reference = " ".join(primary.lower().split())
        role_wanted = primary.lower() if mode == "role" else None
        name = " ".join(secondary.lower().split()) if mode == "role" else None
        pool = self._pool()
        ranked = []
        for i, entry in enumerate(pool):
            text = " ".join((entry.get("text") or "").lower().split())
            if not text:
                continue
            if mode == "role":
                if (entry.get("role") or "").lower() != role_wanted:
                    continue
                if text == name:
                    ranked.append((i, 0))
                elif text.startswith(name):
                    ranked.append((i, 1))
                elif name in text:
                    ranked.append((i, 2))
            else:
                if text == reference:
                    ranked.append((i, 0))
                elif text.startswith(reference):
                    ranked.append((i, 1))
                elif reference in text:
                    ranked.append((i, 2))
                elif text in reference and len(text) >= 3:
                    ranked.append((i, 3))
        if not ranked:
            return self._not_found(reference)
        best = min(rank for _, rank in ranked)
        top = [(i, rank) for i, rank in ranked if rank == best]
        if len(top) == 1:
            index = top[0][0]
            return {"base": pool, "picked": index, "matches": [self._describe(pool[index], index)]}
        return {"base": pool, "picked": None, "matches": [], "reason": "ambiguous",
                "candidates": [self._describe(pool[i], i) for i, _ in top[:20]]}

    def _click_js(self, mode, primary, secondary, action, expected):
        if action == "click" and self.mutate_after_find is not None:
            old, new = self.mutate_after_find
            for entry in self.page["elements"]:
                if entry.get("text") == old:
                    entry["text"] = new
            self.mutate_after_find = None
        resolved = self._resolve(mode, primary, secondary)
        if action == "find":
            out = {"url": self.page["url"], "title": self.page["title"]}
            if resolved.get("error"):
                out["error"] = resolved["error"]
                return out
            if resolved["picked"] is not None:
                out["found"] = resolved["matches"][0]
                return out
            out["reason"] = resolved.get("reason", "not_found")
            out["candidates"] = resolved.get("candidates", [])
            return out
        if resolved.get("error"):
            return {"error": resolved["error"]}
        if resolved["picked"] is None:
            return {"error": "The element no longer matches uniquely; read the screen and try again."}
        entry = resolved["base"][resolved["picked"]]
        now = self._describe(entry, resolved["picked"])
        for key, value in (expected or {}).items():
            got = now.get(key)
            if ("" if got is None else str(got)) != ("" if value is None else str(value)):
                return {"error": "The page changed before the click; read the screen and try again."}
        self.clicks.append(dict(now))
        if entry.get("navigate"):
            self.page["url"] = entry["navigate"]
            self.page["title"] = "JLCPCB Order Center"
        return {"clicked": True, "element": now}


class ScreenTest(unittest.TestCase):
    def setUp(self):
        self.tab = dict(type="page", url=PAGE_URL, id="card", webSocketDebuggerUrl="ws-card")
        self._install([self.tab], [page()])

    def _install(self, tabs, states):
        self.tabs = tabs
        self.cdps = {tab["webSocketDebuggerUrl"]: FakeScreenCdp(state)
                     for tab, state in zip(tabs, states)}
        for target in (screen, jlc_app):
            patcher = patch.object(target, "devtools_up", return_value=True)
            self.addCleanup(patcher.stop)
            patcher.start()
        patcher = patch.object(jlc_app, "targets", return_value=tabs)
        self.addCleanup(patcher.stop)
        self.targets = patcher.start()
        patcher = patch.object(screen, "Cdp", side_effect=self._connect)
        self.addCleanup(patcher.stop)
        self.cdp_cls = patcher.start()

    def _connect(self, ws_url):
        return self.cdps[ws_url]

    @property
    def cdp(self):
        return self.cdps["ws-card"]

    # --- jlc_screen_read -----------------------------------------------------------------------

    def test_read_returns_the_active_card(self):
        result = screen.read()
        self.assertEqual(result["url"], PAGE_URL)
        self.assertEqual(result["title"], "JLCPCB Parts Search")
        texts = [e["text"] for e in result["elements"]]
        self.assertIn("Order Guide", texts)
        self.assertIn("Order Status", texts)
        self.assertIn("search parts", texts)
        self.assertEqual({e["tag"] for e in result["elements"]},
                         {"button", "a", "input", "select"})
        self.assertEqual(result["headings"], [{"tag": "h1", "text": "JLCPCB Parts Search"}])
        self.assertIn("Order Guide", result["text"])
        self.assertEqual(result["tabs"], [])
        search = next(e for e in result["elements"] if e.get("id") == "search")
        self.assertEqual(search["type"], "text")
        self.assertEqual(search["name"], "keyword")

    def test_read_limits_the_dump_size(self):
        tight = screen.read(limit=2, text_limit=10)
        self.assertEqual(len(tight["elements"]), 2)
        self.assertEqual(tight["elements_total"], 8)
        self.assertTrue(tight["elements_truncated"])
        self.assertEqual(len(tight["text"]), 10)
        self.cdp_cls.reset_mock()  # the invalid bounds below must be refused before connecting
        for bad in ((0, 800), (201, 800), (True, 800), (40, 0), (40, 4001), (40, "x")):
            with self.subTest(bad=bad), self.assertRaisesRegex(JlcError, "must be an integer"):
                screen.read(*bad)
        self.cdp_cls.assert_not_called()

    def test_read_requires_jlcone_and_a_site_card(self):
        with patch.object(screen, "devtools_up", return_value=False):
            with self.assertRaisesRegex(JlcError, "jlc_start"):
                screen.read()
        self.cdp_cls.assert_not_called()
        self.targets.return_value = []
        with self.assertRaisesRegex(JlcError, "No open jlcpcb.com tab"):
            screen.read()

    def test_read_picks_the_focused_card(self):
        other_url = SITE + "/user-center/orders"
        tabs = [dict(type="page", url=PAGE_URL, id="a", webSocketDebuggerUrl="ws-a"),
                dict(type="page", url=other_url, id="b", webSocketDebuggerUrl="ws-b")]
        self._install(tabs, [page(focused=False), page(url=other_url, title="Order Center")])
        result = screen.read()
        self.assertEqual(result["url"], other_url)
        self.assertEqual(result["title"], "Order Center")
        self.assertEqual(result["tabs"], [PAGE_URL])

    def test_read_skips_a_card_that_does_not_answer(self):
        # A stale CDP target (recycled renderer) must not kill the read; the card that answers wins.
        other_url = SITE + "/user-center/orders"
        tabs = [dict(type="page", url=PAGE_URL, id="a", webSocketDebuggerUrl="ws-a"),
                dict(type="page", url=other_url, id="b", webSocketDebuggerUrl="ws-b")]
        self._install(tabs, [page(), page(url=other_url, title="Order Center")])
        self.cdp_cls.side_effect = self._connect_or_refuse
        result = screen.read()
        self.assertEqual(result["url"], other_url)
        self.assertEqual(result["tabs"], [])  # the dead card is absent: only answering cards list

    def _connect_or_refuse(self, ws_url):
        if ws_url == "ws-a":
            raise OSError("connection refused (recycled target)")
        return self.cdps[ws_url]

    def test_read_when_no_card_answers(self):
        self.cdp_cls.side_effect = lambda ws: (_ for _ in ()).throw(OSError("refused"))
        with self.assertRaisesRegex(JlcError, "No JLCONE card answered"):
            screen.read()

    # --- jlc_ui_click: addressing ---------------------------------------------------------------

    def test_click_by_text_exact_and_case_insensitive(self):
        result = screen.click(text="order guide")
        self.assertTrue(result["clicked"])
        self.assertEqual(result["element"]["tag"], "button")
        self.assertEqual(result["element"]["text"], "Order Guide")
        self.assertEqual(self.cdp.clicks, [result["element"]])
        self.assertEqual(result["url_before"], PAGE_URL)
        self.assertEqual(result["url_after"], PAGE_URL)
        self.assertEqual(result["screen"]["url"], PAGE_URL)
        self.assertTrue(result["screen"]["elements"])

    def test_click_by_text_nearest_containment(self):
        result = screen.click(text="Order Sta")
        self.assertTrue(result["clicked"])
        self.assertEqual(result["element"]["tag"], "a")
        self.assertEqual(result["element"]["text"], "Order Status")

    def test_click_navigates_and_returns_post_state(self):
        result = screen.click(text="Order Status")
        self.assertTrue(result["clicked"])
        self.assertEqual(result["element"]["href"], "/user-center/orders")
        self.assertEqual(result["url_before"], PAGE_URL)
        self.assertEqual(result["url_after"], SITE + "/user-center/orders")
        self.assertEqual(result["screen"]["url"], SITE + "/user-center/orders")
        self.assertIn("Order Center", result["screen"]["title"])
        self.assertEqual(result["screen"]["elements"][0]["text"], "Order Guide")

    def test_click_unknown_text_returns_candidates(self):
        result = screen.click(text="Totally Missing")
        self.assertFalse(result["clicked"])
        self.assertEqual(result["reason"], "not_found")
        self.assertTrue(result["candidates"])
        self.assertIn("Order Guide", {c["text"] for c in result["candidates"]})
        self.assertIn("hint", result)
        self.assertEqual(self.cdp.clicks, [])

    def test_click_ambiguous_text_returns_candidates(self):
        state = page()
        state["elements"].extend([{"tag": "button", "text": "Filter", "role": "button"},
                                  {"tag": "button", "text": "filter", "role": "button"}])
        self._install([self.tab], [state])
        result = screen.click(text="Filter")
        self.assertFalse(result["clicked"])
        self.assertEqual(result["reason"], "ambiguous")
        self.assertEqual(len(result["candidates"]), 2)
        self.assertEqual(self.cdp.clicks, [])

    def test_click_by_role_and_name_and_selector(self):
        result = screen.click(role="link", name="Order Status")
        self.assertTrue(result["clicked"])
        self.assertEqual(result["element"]["tag"], "a")
        result = screen.click(selector="#search")
        self.assertTrue(result["clicked"])
        self.assertEqual(result["element"]["tag"], "input")
        self.assertEqual(result["element"]["id"], "search")

    def test_click_ambiguous_selector_returns_candidates(self):
        state = page()
        state["elements"].append({"tag": "button", "text": "Help", "role": "button", "selectors": [".x"]})
        state["elements"].append({"tag": "button", "text": "Help 2", "role": "button", "selectors": [".x"]})
        self._install([self.tab], [state])
        result = screen.click(selector=".x")
        self.assertFalse(result["clicked"])
        self.assertEqual(result["reason"], "ambiguous")
        self.assertEqual(len(result["candidates"]), 2)
        self.assertEqual(self.cdp.clicks, [])

    def test_click_address_validation(self):
        with self.assertRaisesRegex(JlcError, "exactly one"):
            screen.click()
        with self.assertRaisesRegex(JlcError, "exactly one"):
            screen.click(text="Order Guide", selector="#search")
        with self.assertRaisesRegex(JlcError, "role needs name"):
            screen.click(role="button")
        with self.assertRaisesRegex(JlcError, "nonempty"):
            screen.click(text="   ")
        with self.assertRaisesRegex(JlcError, "nonempty"):
            screen.click(text=123)
        with self.assertRaisesRegex(JlcError, "name only pairs with role"):
            screen.click(text="Order Guide", name="Order Guide")
        with self.assertRaisesRegex(JlcError, "nonempty"):
            screen.click(role="button", name="")
        self.cdp_cls.assert_not_called()

    def test_click_disabled_elements_are_not_addressable(self):
        state = page()
        state["elements"].append({"tag": "button", "text": "Next Page", "role": "button", "disabled": True})
        self._install([self.tab], [state])
        result = screen.click(text="Next Page")
        self.assertFalse(result["clicked"])
        self.assertEqual(result["reason"], "not_found")
        self.assertEqual(self.cdp.clicks, [])
        read = screen.read()
        self.assertTrue(any(e.get("disabled") for e in read["elements"]))

    def test_click_verification_catches_a_changed_page(self):
        self.cdp.mutate_after_find = ("Order Guide", "Order Guide 2")
        with self.assertRaisesRegex(JlcError, "changed before the click"):
            screen.click(text="Order Guide")
        self.assertEqual(self.cdp.clicks, [])

    def test_click_acts_on_the_focused_card(self):
        other_url = SITE + "/user-center/orders"
        tabs = [dict(type="page", url=PAGE_URL, id="a", webSocketDebuggerUrl="ws-a"),
                dict(type="page", url=other_url, id="b", webSocketDebuggerUrl="ws-b")]
        self._install(tabs, [page(focused=False), page(url=other_url, title="Order Center")])
        result = screen.click(text="order guide")
        self.assertTrue(result["clicked"])
        self.assertEqual(self.cdps["ws-b"].clicks, [result["element"]])
        self.assertEqual(self.cdps["ws-a"].clicks, [])

    # --- the transaction denylist ---------------------------------------------------------------

    def test_click_transactional_request_refused_before_connecting(self):
        for label in ("Checkout", "Save to Cart", "Add to Cart", "Place Order", "Pay Now",
                      "Submit Quote", "Submit Purchase Order", "Buy"):
            with self.subTest(label=label), self.assertRaisesRegex(JlcError, "transactional"):
                screen.click(text=label)
        for selector in ("#checkout", "a[href*='add-to-cart']", ".btn-pay", "button.checkout"):
            with self.subTest(selector=selector), self.assertRaisesRegex(JlcError, "transactional"):
                screen.click(selector=selector)
        with self.assertRaisesRegex(JlcError, "transactional"):
            screen.click(role="button", name="checkout")
        self.cdp_cls.assert_not_called()
        self.assertEqual(self.cdp.clicks, [])
        with self.assertRaisesRegex(JlcError, "transactional") as caught:
            screen.click(text="Checkout")
        refusal = str(caught.exception)
        self.assertIn("semantic tools", refusal)
        self.assertIn("account owner", refusal)

    def test_click_transactional_page_refuses_everything(self):
        self._install([self.tab], [page(url=SITE + "/cart/checkout", title="Checkout")])
        with self.assertRaisesRegex(JlcError, "active card is at"):
            screen.click(text="Order Guide")
        self.assertEqual(self.cdp.clicks, [])

    def test_click_transactional_element_refused_before_clicking(self):
        state = page()
        state["elements"].append({"tag": "button", "text": "Pay Now", "role": "button",
                                  "selectors": ["#final"]})
        self._install([self.tab], [state])
        with self.assertRaisesRegex(JlcError, "transactional"):
            screen.click(selector="#final")
        self.assertEqual(self.cdp.clicks, [])

    def test_click_rfq_submit_control_refused_on_the_rfq_form(self):
        state = page(url=RFQ_PAGE_URL, title="Parts Request Quote", elements=[
            {"tag": "button", "text": "+ Add Part", "role": "button", "type": "button"},
            {"tag": "input", "text": "Go", "role": "button", "type": "submit", "selectors": ["#go"]},
        ], headings=[{"tag": "h1", "text": "Parts Request Quote"}], text="+ Add Part Go")
        self._install([self.tab], [state])
        with self.assertRaisesRegex(JlcError, "Parts Request Quote form"):
            screen.click(selector="#go")
        with self.assertRaisesRegex(JlcError, "transactional"):
            screen.click(text="Submit")
        # A non-submit control on the same form stays clickable: the rule is about submitting.
        result = screen.click(text="+ Add Part")
        self.assertTrue(result["clicked"])
        self.assertEqual(len(self.cdp.clicks), 1)

    # --- MCP registration (needs the mcp extra) -------------------------------------------------

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "needs the mcp extra")
    def test_mcp_registration_annotations_and_profiles(self):
        from jlc_agent import mcp_server

        tools = {tool.name: tool for tool in asyncio.run(mcp_server.server.list_tools())}
        self.assertIn("jlc_screen_read", tools)
        self.assertIn("jlc_ui_click", tools)

        def hints(name):
            ann = tools[name].annotations.model_dump(by_alias=True)
            return {camel: ann.get(camel, ann.get(snake)) for camel, snake in (
                ("readOnlyHint", "read_only_hint"), ("destructiveHint", "destructive_hint"),
                ("openWorldHint", "open_world_hint"))}

        self.assertIs(hints("jlc_screen_read")["readOnlyHint"], True)
        self.assertIs(hints("jlc_screen_read")["openWorldHint"], True)
        self.assertIs(hints("jlc_ui_click")["readOnlyHint"], False)
        self.assertIs(hints("jlc_ui_click")["destructiveHint"], False)
        self.assertIs(hints("jlc_ui_click")["openWorldHint"], True)

        rfq_server = mcp_server.build_server("rfq")
        rfq_names = {tool.name for tool in asyncio.run(rfq_server.list_tools())}
        self.assertNotIn("jlc_screen_read", rfq_names)
        self.assertNotIn("jlc_ui_click", rfq_names)

        with patch.object(mcp_server.screen, "read", return_value={"url": PAGE_URL}) as read_fn:
            self.assertEqual(mcp_server.jlc_screen_read(limit=5, text_limit=100), {"url": PAGE_URL})
            read_fn.assert_called_once_with(5, 100)
        with patch.object(mcp_server.screen, "click", return_value={"clicked": True}) as click_fn:
            self.assertEqual(mcp_server.jlc_ui_click(text="Order Guide"), {"clicked": True})
            click_fn.assert_called_once_with(text="Order Guide", selector=None, role=None, name=None)
        with patch.object(mcp_server.screen, "click", side_effect=JlcError("boom")):
            with self.assertRaisesRegex(mcp_server.ToolError, "boom"):
                mcp_server.jlc_ui_click(text="Order Guide")


if __name__ == "__main__":
    unittest.main()
