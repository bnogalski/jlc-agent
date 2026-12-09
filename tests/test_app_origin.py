import json
import shutil
import subprocess
import unittest
from unittest.mock import patch

from jlc_agent import account, app


NODE = shutil.which("node")
RUN_PAGE = r"""
const vm = require('node:vm');
const {expression, origin} = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const calls = [];
let cookieReads = 0;
const window = {location: {origin}};
const document = {
  baseURI: 'https://different-base.invalid/user-center/',
  get cookie() { cookieReads++; return 'XSRF-TOKEN=fixture-xsrf'; },
};
const fetch = async (url, options) => {
  calls.push({url, resolved: new URL(url, document.baseURI).href, ...options});
  if (options.method === 'POST') return {json: async () => ({data: {keyId: 'fixture-key'}})};
  return {status: 200, text: async () => JSON.stringify({code: 200, data: {list: [
    {componentCode: 'C123', privateStockCount: 7},
  ]}})};
};
(async () => {
  const value = await vm.runInNewContext(expression, {window, document, fetch,
    crypto: require('node:crypto').webcrypto});
  process.stdout.write(JSON.stringify({value, calls, cookieReads,
    agentStateTouched: Object.hasOwn(window, '__jlcAgent')}));
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


@unittest.skipUnless(NODE, "Node is required to execute the injected page JavaScript")
class SessionOriginTest(unittest.TestCase):
    def make_session(self, origin):
        # CDP selected the correct tab; Runtime.evaluate sees the current document instead.
        target = {"type": "page", "url": app.SITE + "/user-center/orders",
                  "webSocketDebuggerUrl": "ws://unused"}
        runs = []

        def send(method, params=None, timeout=60.0):
            self.assertEqual(method, "Runtime.evaluate")
            assert params is not None and NODE is not None
            self.assertTrue(params["awaitPromise"])
            page = subprocess.run(
                [NODE, "-e", RUN_PAGE],
                input=json.dumps({"expression": params["expression"], "origin": origin}),
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(page.returncode, 0, page.stderr)
            run = json.loads(page.stdout)
            runs.append(run)
            return {"result": {"value": run["value"]}}

        with patch.object(app, "devtools_up", return_value=True), \
             patch.object(app, "targets", return_value=[target]), \
             patch.object(app, "connect"):
            session = app.Session()
        session.cdp.send = send
        self.addCleanup(session.__exit__)
        return session, runs

    def test_different_document_does_not_read_cookie_or_fetch(self):
        for origin in ("https://jlcpcb.com.other.invalid", "http://jlcpcb.com",
                       "https://jlcpcb.com:444", "null"):
            with self.subTest(origin=origin):
                session, runs = self.make_session(origin)
                with self.assertRaisesRegex(
                    app.JlcError, r"^JLCONE tab is not on the expected JLC site; reopen the JLC site and retry\.$"
                ):
                    account.inventory(session, search="C123")
                self.assertEqual(len(runs), 1)
                self.assertEqual(runs[0]["calls"], [])
                self.assertEqual(runs[0]["cookieReads"], 0)
                self.assertFalse(runs[0]["agentStateTouched"])

    def test_matching_document_fetches_stock_using_absolute_urls(self):
        session, runs = self.make_session(app.SITE)
        rows = account.inventory(session, search="C123")
        self.assertEqual([(row["code"], row["in_stock"]) for row in rows], [("C123", 7)])
        self.assertEqual(len(runs), 1)
        self.assertGreater(runs[0]["cookieReads"], 0)
        refresh, stock = runs[0]["calls"]
        self.assertEqual(refresh["method"], "POST")
        self.assertEqual(refresh["url"], app.SITE + "/api/overseas-core-platform/secret/update")
        self.assertEqual(stock["method"], "GET")
        self.assertEqual(stock["url"], app.SITE + "/api/overseas-smt-component-order-platform/v1/"
                         "overseasSmtComponentOrder/myLibrary/getCustomerComponentStock"
                         "?pageNum=1&pageSize=50&keyWord=C123")
        for call in (refresh, stock):
            self.assertEqual(call["resolved"], call["url"])
            self.assertEqual(call["headers"]["x-xsrf-token"], "fixture-xsrf")
        self.assertEqual(stock["headers"]["secretkey"], "fixture-key")
