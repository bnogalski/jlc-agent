"""The live catalogue signals jlc_rfq_preview reports per part code (advisory, never a gate).

E2E 2026-12-13: C36672940 came from jlc_global_search (a Global Sourcing componentCode), went
straight into an RFQ plan, and the apply died in the form's own part lookup because the form
resolves only codes that exist in JLCPCB's SMT catalogue. Preview now live-checks every part
code through the same calls jlc_parts uses, so the model sees the risk per position and decides
(swap the code, remove the row, skip the position) before an apply can hang.
"""
import unittest
from unittest.mock import MagicMock, patch

from jlc_agent import account, app as jlc_app, rfq, rfq_global
from jlc_agent.app import JlcError
from tests.test_rfq import FakeCdp, part


def catalogue_page(parts, total=None):
    return {"total": total if total is not None else len(parts), "page": 1, "page_size": 5,
            "total_pages": 1, "parts": parts}


def gs_result(offers):
    return {"total": 1, "page": 1, "page_size": 5, "total_pages": 1, "providers": [],
            "parts": [{"mpn": "SN74LV4T08BQAR", "maker": "Texas Instruments", "package": "",
                       "description": "", "offers": offers}]}


def offer(provider, code):
    return {"provider": provider, "provider_part": provider, "source_part_id": None, "code": code,
            "route": "global_sourcing", "mpn": "SN74LV4T08BQAR", "maker": "Texas Instruments",
            "stock": 3000, "min_order": 1, "packaging": [], "lead_time": None, "attrition": None,
            "min_assembly": None, "paste_ok": None, "eccn": None, "price_tiers": []}


class CatalogStatusTest(unittest.TestCase):
    """_catalog_status classifies one code through the exact calls jlc_parts/jlc_global_search use."""

    def setUp(self):
        self.jlc = MagicMock()
        self.jlc.__enter__.return_value = self.jlc
        self.session = patch.object(rfq, "Session", return_value=self.jlc)
        self.session.start()
        self.addCleanup(self.session.stop)

    def check(self, code, catalogue, gs=None):
        with patch.object(account, "parts", side_effect=[catalogue]), \
                patch.object(rfq_global, "search_global", side_effect=[gs or gs_result([])]):
            return rfq._catalog_status(self.jlc, code)

    def test_exact_catalogue_match_is_catalog(self):
        page = catalogue_page([{"code": "C123", "model": "OPN", "package": "", "maker": "TI",
                                "library": "Basic", "stock": 20, "unit_price": "0.1",
                                "description": "", "min_order": 1, "reel_qty": 10,
                                "price_tiers": [], "attributes": {}}])
        self.assertEqual(self.check("C123", page), {"code": "C123", "status": "catalog"})

    def test_global_sourcing_code_reports_the_providers(self):
        # The E2E shape: the catalogue has no exact match, but Global Sourcing offers carry the
        # code as componentCode -- the model learns where the part is actually sourceable.
        gs = gs_result([offer("ti_ovs", "C36672940"), offer("mouser", "C36672940")])
        self.assertEqual(self.check("C36672940", catalogue_page([]), gs),
                         {"code": "C36672940", "status": "global_sourcing",
                          "providers": ["mouser", "ti_ovs"]})

    def test_fuzzy_catalogue_hits_without_the_exact_code(self):
        page = catalogue_page([{"code": "C1234"}], total=3)
        self.assertEqual(self.check("C123", page), {"code": "C123", "status": "not_in_smt_catalog"})

    def test_nothing_anywhere_is_not_found(self):
        self.assertEqual(self.check("C424242", catalogue_page([])),
                         {"code": "C424242", "status": "not_found"})


class PartStatusesTest(unittest.TestCase):
    """_part_statuses is advisory: a failed check is reported, never guessed and never raised."""

    def setUp(self):
        self.jlc = MagicMock()
        self.jlc.__enter__.return_value = self.jlc
        self.session = patch.object(rfq, "Session", return_value=self.jlc)
        self.session.start()
        self.addCleanup(self.session.stop)

    def test_positions_follow_parts_and_codes_are_deduplicated(self):
        parts = [part("C123", 42), part("C36672940", 20), part("C123", 7)]
        with patch.object(rfq, "_catalog_status", side_effect=[
            {"code": "C123", "status": "catalog"},
            {"code": "C36672940", "status": "global_sourcing", "providers": ["ti_ovs"]},
        ]) as status_fn:
            statuses = rfq._part_statuses(parts)
        self.assertEqual([s["code"] for s in statuses], ["C123", "C36672940", "C123"])
        self.assertEqual(status_fn.call_count, 2)  # one live check per distinct code
        self.assertEqual(status_fn.call_args_list[1].args, (self.jlc, "C36672940"))

    def test_one_code_failing_does_not_poison_the_rest(self):
        with patch.object(rfq, "_catalog_status", side_effect=[
            JlcError("HTTP 503, code 200: boom"),
            {"code": "C124", "status": "catalog"},
        ]):
            statuses = rfq._part_statuses([part("C123", 1), part("C124", 2)])
        self.assertEqual(statuses[0], {"code": "C123", "status": "unknown",
                                       "reason": "HTTP 503, code 200: boom"})
        self.assertEqual(statuses[1], {"code": "C124", "status": "catalog"})

    def test_a_dead_session_degrades_every_code_to_unknown_with_the_reason(self):
        # The whole check failing (no usable JLCONE session) must degrade every code to
        # 'unknown' with the reason attached -- never block the preview, never guess.
        reason = "JLCONE is not running with the DevTools port; run `jlc-agent start`."
        for failure in (JlcError(reason), OSError("connection refused")):
            with self.subTest(failure=failure), \
                    patch.object(rfq, "Session", side_effect=failure):
                statuses = rfq._part_statuses([part("C123", 1), part("C124", 2)])
            expected_reason = reason if isinstance(failure, JlcError) else "connection refused"
            self.assertEqual(statuses, [
                {"code": "C123", "status": "unknown", "reason": expected_reason},
                {"code": "C124", "status": "unknown", "reason": expected_reason},
            ])

    def test_empty_parts_check_nothing(self):
        self.assertEqual(rfq._part_statuses([]), [])


class PurchaseSignalsTest(unittest.TestCase):
    """Preview's per-code purchase signals: a confirmed MOQ, an unconfirmed multiple, a reel.

    Values are the live 2026-12-14 read-only diagnosis (SMT catalogue through JLCONE):
    C3656896 carries minPurchaseNum 92 / leastPatchNumber 5 / encapsulationNumber 5000,
    C2675529 31/5/3000 and C2862344 27/0/250. The signals ride the catalogue lookup preview
    already makes: no new calls, no gating, nothing enters the digest, and leastPatchNumber is
    an unconfirmed multiple whose step start is unknown -- a reel is never a step.
    """

    def setUp(self):
        self.jlc = MagicMock()
        self.jlc.__enter__.return_value = self.jlc
        self.session = patch.object(rfq, "Session", return_value=self.jlc)
        self.session.start()
        self.addCleanup(self.session.stop)

    @staticmethod
    def hit(code, **purchase):
        item = {"code": code, "model": "OPN", "package": "", "maker": "TI", "library": "Basic",
                "stock": 20, "unit_price": "0.1", "description": "", "price_tiers": [],
                "attributes": {}}
        item.update(purchase)
        return item

    def check(self, code, hit, quantity):
        page = catalogue_page([hit])
        with patch.object(account, "parts", side_effect=[page]), \
                patch.object(rfq_global, "search_global", side_effect=[gs_result([])]):
            return rfq._catalog_status(self.jlc, code, quantity=quantity)

    def test_c3656896_below_the_confirmed_moq_with_an_unconfirmed_multiple(self):
        result = self.check("C3656896", self.hit("C3656896", minPurchaseNum=92,
                                                 preMinPurchaseNum=92, leastPatchNumber=5,
                                                 encapsulationNumber=5000, lossNumber=0),
                            quantity=40)
        self.assertEqual(result, {"code": "C3656896", "status": "catalog", "purchase": {
            "min_purchase": 92,
            "least_patch": 5,
            "reel_qty": 5000,
            "warnings": ["quantity 40 is below the confirmed minimum purchase quantity 92"],
            "notes": [
                "least_patch 5 is an unconfirmed purchase-multiple signal: the step's starting "
                "point is unknown, so it is reported only, never enforced and never rounded",
                "reel_qty 5000 is the packaging (reel) size, not a step",
            ],
        }})

    def test_c2675529_warns_below_31_with_least_patch_5(self):
        result = self.check("C2675529", self.hit("C2675529", minPurchaseNum=31,
                                                 leastPatchNumber=5, encapsulationNumber=3000),
                            quantity=20)
        purchase = result["purchase"]
        self.assertEqual((purchase["min_purchase"], purchase["least_patch"], purchase["reel_qty"]),
                         (31, 5, 3000))
        self.assertEqual(purchase["warnings"],
                         ["quantity 20 is below the confirmed minimum purchase quantity 31"])

    def test_c2862344_zero_least_patch_is_a_value_not_an_absence(self):
        result = self.check("C2862344", self.hit("C2862344", minPurchaseNum=27,
                                                 leastPatchNumber=0, encapsulationNumber=250),
                            quantity=20)
        purchase = result["purchase"]
        self.assertIs(purchase["least_patch"], 0)  # zero survives; it is not None
        self.assertEqual(purchase["warnings"],
                         ["quantity 20 is below the confirmed minimum purchase quantity 27"])
        self.assertEqual(purchase["notes"],
                         ["reel_qty 250 is the packaging (reel) size, not a step"])

    def test_at_or_above_the_moq_has_no_warning(self):
        result = self.check("C3656896", self.hit("C3656896", minPurchaseNum=92,
                                                 leastPatchNumber=5, encapsulationNumber=5000),
                            quantity=92)
        self.assertNotIn("warnings", result["purchase"])

    def test_no_purchase_fields_is_no_purchase_info(self):
        result = self.check("C123", self.hit("C123"), quantity=42)
        self.assertEqual(result, {"code": "C123", "status": "catalog"})

    def test_catalogue_failure_degrades_to_unknown_without_purchase(self):
        with patch.object(account, "parts", side_effect=JlcError("HTTP 503, code 200: boom")):
            statuses = rfq._part_statuses([part("C3656896", 40)])
        self.assertEqual(statuses, [{"code": "C3656896", "status": "unknown",
                                     "reason": "HTTP 503, code 200: boom"}])

    def test_quantity_unknown_never_warns(self):
        # _stop_route checks a bare code with no quantity: a missing quantity must not
        # produce a below-MOQ warning (that would be a guess).
        result = self.check("C3656896", self.hit("C3656896", minPurchaseNum=92,
                                                 leastPatchNumber=5, encapsulationNumber=5000),
                            quantity=None)
        self.assertNotIn("warnings", result["purchase"])

    def test_global_sourcing_route_has_no_purchase_info(self):
        gs = gs_result([offer("ti_ovs", "C36672940")])
        with patch.object(account, "parts", side_effect=[catalogue_page([])]), \
                patch.object(rfq_global, "search_global", side_effect=[gs]):
            result = rfq._catalog_status(self.jlc, "C36672940", quantity=20)
        self.assertEqual(result, {"code": "C36672940", "status": "global_sourcing",
                                  "providers": ["ti_ovs"]})

    def test_part_statuses_passes_the_first_quantity_by_keyword(self):
        with patch.object(rfq, "_catalog_status",
                          side_effect=[{"code": "C123", "status": "catalog"},
                                       {"code": "C124", "status": "catalog"}]) as status_fn:
            rfq._part_statuses([part("C123", 42), part("C124", 7)])
        self.assertEqual(status_fn.call_args_list[0].args, (self.jlc, "C123"))
        self.assertEqual(status_fn.call_args_list[0].kwargs, {"quantity": 42})
        self.assertEqual(status_fn.call_args_list[1].kwargs, {"quantity": 7})


class PreviewPartStatusTest(unittest.TestCase):
    def setUp(self):
        self.cdp = FakeCdp()
        self.tab = dict(type='page', url=rfq.URL, id='rfq', webSocketDebuggerUrl='fake')
        for target in (rfq, jlc_app):
            patcher = patch.object(target, 'devtools_up', return_value=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.targets = patch.object(jlc_app, 'targets', return_value=[self.tab])
        self.targets.start()
        self.addCleanup(self.targets.stop)
        for target in (rfq, jlc_app):
            patcher = patch.object(target, 'Cdp', return_value=self.cdp)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_preview_reports_statuses_and_still_plans(self):
        # The statuses are a signal, not a gate: a 'global_sourcing' code still plans and still
        # applies -- the model (and the user approving the preview) decide what to do with it.
        statuses = [
            {"code": "C123", "status": "catalog"},
            {"code": "C36672940", "status": "global_sourcing", "providers": ["ti_ovs", "mouser"]},
            {"code": "C999", "status": "not_found"},
        ]
        parts = [part("C123", 42), part("C36672940", 20), part("C999", 1)]
        with patch.object(rfq, "_part_statuses", return_value=statuses):
            plan = rfq.preview(parts)
        self.assertEqual(plan["part_status"], statuses)
        self.assertEqual([s["action"] for s in plan["steps"]], ["fill_empty", "add", "add"])
        report = rfq.apply_draft(parts, plan["digest"])
        self.assertEqual(report["status"], "applied", report)
        self.assertFalse(report["submitted"])

    def test_part_status_is_not_part_of_the_digest(self):
        # Live statuses change between calls; the approved digest must not. Otherwise a re-preview
        # with a flaky catalogue check would invalidate a payload the user already approved.
        parts = [part("C123", 42)]
        with patch.object(rfq, "_part_statuses", return_value=[{"code": "C123", "status": "catalog"}]):
            first = rfq.preview(parts)
        with patch.object(rfq, "_part_statuses",
                          return_value=[{"code": "C123", "status": "unknown", "reason": "offline"}]):
            second = rfq.preview(parts)
        self.assertEqual(first["digest"], second["digest"])
        self.assertNotEqual(first["part_status"], second["part_status"])
        self.assertEqual(rfq.apply_draft(parts, first["digest"])["status"], "applied")

    def test_purchase_signals_are_advisory_outside_the_digest(self):
        # Purchase signals are part_status content: live and changeable between the preview and
        # the apply. They must not move the digest, gate the plan, or break the apply -- the same
        # contract part_status already has.
        parts = [part("C3656896", 40)]
        with_purchase = [{"code": "C3656896", "status": "catalog", "purchase": {
            "min_purchase": 92, "least_patch": 5, "reel_qty": 5000,
            "warnings": ["quantity 40 is below the confirmed minimum purchase quantity 92"],
            "notes": ["least_patch 5 is an unconfirmed purchase-multiple signal: the step's "
                      "starting point is unknown, so it is reported only, never enforced and "
                      "never rounded",
                      "reel_qty 5000 is the packaging (reel) size, not a step"],
        }}]
        with patch.object(rfq, "_part_statuses", return_value=with_purchase):
            first = rfq.preview(parts)
        with patch.object(rfq, "_part_statuses",
                          return_value=[{"code": "C3656896", "status": "catalog"}]):
            second = rfq.preview(parts)
        self.assertEqual(first["digest"], second["digest"])
        self.assertEqual(first["part_status"], with_purchase)
        self.assertEqual([s["action"] for s in first["steps"]], ["fill_empty"])
        report = rfq.apply_draft(parts, first["digest"])
        self.assertEqual(report["status"], "applied", report)
        self.assertFalse(report["submitted"])

    def test_preview_without_parts_has_no_statuses(self):
        self.cdp.rows = [{"code": "C123", "mpn": "C123", "quantity": "42",
                          "target_price": "", "lead_days": ""}]
        plan = rfq.preview(remove_rows=[dict(row=1, code="C123")])
        self.assertEqual(plan["part_status"], [])


if __name__ == "__main__":
    unittest.main()
