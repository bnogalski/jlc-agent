"""The one-shot page-reload self-heal for a frozen RFQ part lookup (E2E 2026-12-14).

E2E 2026-12-14: apply_draft stopped 3/3 in the part lookup phase for codes the preview itself
reported as 'catalog' (e.g. C16360, the model catalogue code). The form's own JS had frozen
after ~12 h of JLCONE uptime with the RFQ page open overnight: the page rendered normally, the
typed code landed in the row as free text, but the site's part lookup never reacted. A
Page.reload of the request-quote tab revived the form and the same code applied immediately.

apply_draft now attempts exactly one such reload when the part-lookup wait times out, waits
for the reloaded form to read back, replans the approved payload against the actual state (the
reload wipes the stop row's unresolved free text; rows the apply already resolved come back
from the server), and continues from there. The stop hint no longer blames the SMT catalogue
for a code the catalogue contains: its cause follows the code's catalogue route.
"""
import itertools
import unittest
from unittest.mock import patch

from jlc_agent import app as jlc_app, rfq
from jlc_agent.app import JlcError
from tests.test_rfq import FakeCdp, part, row


class RowLosingReloadCdp(FakeCdp):
    """The server did not return a row the apply had already verified after the reload."""

    def send(self, method, params):
        if method == 'Page.reload':
            result = super().send(method, params)
            del self.rows[0]  # the verified row is gone; the plan must adapt, not guess
            return result
        return super().send(method, params)


class PersistingReloadCdp(FakeCdp):
    """A reload that leaves the stop row's free text in place, so the page stays unplannable."""

    def send(self, method, params):
        if method == 'Page.reload':
            self.reloads.append(dict(params))
            self.document += 1
            self.pending = None
            self.expanded_open = False
            if self.revive_on_reload:
                self.stale_js = False
            self.rendering = self.reload_render_pumps
            return {}  # no free-text wipe: the row comes back still unresolved
        return super().send(method, params)


class RfqSelfHealTest(unittest.TestCase):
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
        # The live catalogue check has its own tests; these form tests stay offline and the
        # per-test routes are patched where the hint must name a specific cause.
        patcher = patch.object(rfq, '_part_statuses', return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    # --- (a) a frozen lookup recovers with exactly one reload and the apply finishes ---------

    def test_a_frozen_part_lookup_recovers_with_one_page_reload(self):
        # E2E replay: the frozen page never reacts to the typed code; Page.reload revives the
        # form, the same step is retried, and the apply reports what happened.
        self.cdp.stale_js = True
        parts = [part('C16360', 5)]
        plan = rfq.preview(parts)
        with patch.object(rfq.time, 'monotonic', side_effect=itertools.count(0, 0.25)):
            report = rfq.apply_draft(parts, plan['digest'])
        self.assertEqual(report['status'], 'applied', report)
        self.assertIs(report['recovered'], True)
        self.assertEqual(report['self_heal'], {'action': 'page_reload', 'recovered': True})
        self.assertEqual(report['verified'], plan['steps'])
        self.assertFalse(report['submitted'])
        self.assertEqual(self.cdp.reloads, [{'ignoreCache': True}])
        self.assertEqual(rfq.read()['rows'], [dict(row('C16360', 'C16360', '5', '', ''), row=1)])
        # The frozen page typed the code once, the reloaded page typed it again.
        self.assertEqual(self.cdp.edits, [('mpn', 0, 'C16360'), ('mpn', 0, 'C16360'),
                                          ('quantity', 0, '5')])

    def test_verified_rows_survive_the_reload_and_the_plan_continues(self):
        # The freeze hits mid-apply: row 1 is already verified, row 2's lookup freezes. The
        # reload returns the verified row from the server and wipes row 2's free text, so the
        # replanned steps continue instead of restarting the whole apply.
        self.cdp.freeze_after_resolves = 1
        parts = [part('C123', 42), part('C124', 7)]
        plan = rfq.preview(parts)
        with patch.object(rfq.time, 'monotonic', side_effect=itertools.count(0, 0.25)):
            report = rfq.apply_draft(parts, plan['digest'])
        self.assertEqual(report['status'], 'applied', report)
        self.assertIs(report['recovered'], True)
        self.assertEqual(report['self_heal'], {'action': 'page_reload', 'recovered': True})
        self.assertEqual(self.cdp.reloads, [{'ignoreCache': True}])
        # Row 1 came back resolved from the server; row 2 was refilled by the retried step.
        self.assertEqual(rfq.read()['rows'], [
            dict(row('C123', 'C123', '42', '', ''), row=1),
            dict(row('C124', 'C124', '7', '', ''), row=2),
        ])
        # The pass-one fill of row 1 is not re-executed: only the frozen step is retried.
        self.assertEqual(self.cdp.edits, [('mpn', 0, 'C123'), ('quantity', 0, '42'),
                                          ('add', None, None), ('mpn', 1, 'C124'),
                                          ('mpn', 1, 'C124'), ('quantity', 1, '7')])
        self.assertEqual([(s['code'], s['row']) for s in report['verified']],
                         [('C123', 1), ('C124', 2)])

    def test_a_row_the_server_did_not_return_is_refilled_by_the_healed_plan(self):
        # The reload dropped a verified row: the replan maps the remaining work against the
        # actual state, so the part is simply filled again rather than the apply bricking.
        self.cdp = RowLosingReloadCdp()
        for target in (rfq, jlc_app):
            patcher = patch.object(target, 'Cdp', return_value=self.cdp)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.cdp.freeze_after_resolves = 1
        parts = [part('C123', 42), part('C124', 7)]
        plan = rfq.preview(parts)
        with patch.object(rfq.time, 'monotonic', side_effect=itertools.count(0, 0.25)):
            report = rfq.apply_draft(parts, plan['digest'])
        self.assertEqual(report['status'], 'applied', report)
        self.assertIs(report['recovered'], True)
        self.assertEqual([r['code'] for r in rfq.read()['rows']], ['C123', 'C124'])

    def test_a_reload_that_leaves_the_row_unresolved_fails_closed(self):
        # The reloaded page must be plannable before anything is retried: a row that comes
        # back still unresolved stops the apply with the replan's own reason, fail-closed.
        self.cdp = PersistingReloadCdp()
        for target in (rfq, jlc_app):
            patcher = patch.object(target, 'Cdp', return_value=self.cdp)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.cdp.stale_js = True
        parts = [part('C16360', 5)]
        plan = rfq.preview(parts)
        with patch.object(rfq.time, 'monotonic', side_effect=itertools.count(0, 0.25)):
            report = rfq.apply_draft(parts, plan['digest'])
        self.assertEqual(report['status'], 'stopped', report)
        self.assertIn('recovery reload left the draft unplannable', report['error'])
        self.assertIn("row 1 is unresolved", report['error'])
        self.assertEqual(report['self_heal'], {'action': 'page_reload', 'recovered': False})
        self.assertEqual(self.cdp.reloads, [{'ignoreCache': True}])
        # Nothing was retried after the failed reload.
        self.assertEqual(self.cdp.edits, [('mpn', 0, 'C16360')])

    # --- (b) a freeze that survives the reload stops with the stale-page hint ----------------

    def test_frozen_lookup_that_survives_the_reload_stops_with_the_stale_page_hint(self):
        # The reload revives nothing: the stop keeps the exact timeout error and the hint
        # blames the frozen page -- never the catalogue -- for a code the catalogue contains.
        self.cdp.stale_js = True
        self.cdp.revive_on_reload = False
        parts = [part('C16360', 5)]
        plan = rfq.preview(parts)
        route = {'code': 'C16360', 'status': 'catalog'}
        with patch.object(rfq.time, 'monotonic', side_effect=itertools.count(0, 0.25)), \
                patch.object(rfq, '_part_statuses', return_value=[route]):
            report = rfq.apply_draft(parts, plan['digest'])
        self.assertEqual(report['status'], 'stopped', report)
        self.assertIn('RFQ timed out waiting for exact code C16360 and its quantity input in row 1',
                      report['error'])
        self.assertEqual(report['stopped_at']['phase'], 'part lookup')
        self.assertFalse(report['submitted'])
        self.assertEqual(report['self_heal'], {'action': 'page_reload', 'recovered': False})
        self.assertNotIn('recovered', report)
        self.assertEqual(len(self.cdp.reloads), 1)
        hint = report['hint']
        self.assertIn('Row 1', hint)
        self.assertIn('C16360', hint)
        self.assertIn('catalog', hint)
        self.assertIn('frozen', hint)
        self.assertIn('already reloaded the page once', hint)  # the failed self-heal is named
        self.assertNotIn('has no exact match', hint)  # no false accusation against the catalogue
        self.assertIn("remove_rows=[{row: 1, code: ''}]", hint)  # the free-text cleanup stays
        # The retry left the typed code as free text again, so the row is still recoverable.
        self.assertEqual(rfq.read()['rows'][0]['mpn'], 'C16360')
        self.assertEqual(rfq.read()['rows'][0]['code'], '')

    # --- (c) a Global Sourcing code keeps the Global Sourcing hint ---------------------------

    def test_global_sourcing_stop_keeps_the_global_sourcing_hint(self):
        # A code outside the catalogue never resolves, reload or not: the hint keeps blaming
        # the namespace, never the page, and the self-heal attempt stays visible.
        self.cdp.stale_js = True
        self.cdp.revive_on_reload = False
        parts = [part('C36672940', 20)]
        plan = rfq.preview(parts)
        route = {'code': 'C36672940', 'status': 'global_sourcing', 'providers': ['ti_ovs', 'mouser']}
        with patch.object(rfq.time, 'monotonic', side_effect=itertools.count(0, 0.25)), \
                patch.object(rfq, '_part_statuses', return_value=[route]):
            report = rfq.apply_draft(parts, plan['digest'])
        self.assertEqual(report['status'], 'stopped', report)
        self.assertEqual(report['stopped_at']['phase'], 'part lookup')
        self.assertEqual(report['self_heal'], {'action': 'page_reload', 'recovered': False})
        self.assertEqual(len(self.cdp.reloads), 1)
        hint = report['hint']
        self.assertIn('Row 1', hint)
        self.assertIn('C36672940', hint)
        self.assertIn('SMT catalogue', hint)
        self.assertIn('has no exact match', hint)
        self.assertIn('Global Sourcing componentCodes', hint)
        self.assertIn("remove_rows=[{row: 1, code: ''}]", hint)
        self.assertNotIn('frozen', hint)  # the page is not blamed for a code outside the catalogue

    # --- (d) every other stop reason leaves the page alone -----------------------------------

    def test_a_stale_digest_stops_without_a_reload(self):
        # Even with the page's JS frozen, a stop that is not a part-lookup timeout never
        # reloads: a stale digest refuses before any edit is made.
        self.cdp.stale_js = True
        wanted = [part()]
        plan = rfq.preview(wanted)
        self.cdp.rows[0]['mpn'] = 'user typed'
        with self.assertRaisesRegex(JlcError, 'no longer applies'):
            rfq.apply_draft(wanted, plan['digest'])
        self.assertEqual(self.cdp.reloads, [])

    def test_a_quantity_mismatch_stop_does_not_self_heal(self):
        # A stop in the quantity phase (a readback mismatch) is not a frozen lookup.
        self.cdp.drop_quantity = True
        wanted = [part()]
        report = rfq.apply_draft(wanted, rfq.preview(wanted)['digest'])
        self.assertEqual(report['status'], 'stopped', report)
        self.assertEqual(report['stopped_at']['phase'], 'quantity')
        self.assertNotIn('self_heal', report)
        self.assertNotIn('recovered', report)
        self.assertEqual(self.cdp.reloads, [])

    def test_an_answered_wrong_lookup_stop_does_not_self_heal(self):
        # The lookup answered with a different code: the page is alive, so no reload happens
        # even though the stop sits in the part lookup phase.
        self.cdp.lookup = 'C999'
        wanted = [part()]
        report = rfq.apply_draft(wanted, rfq.preview(wanted)['digest'])
        self.assertEqual(report['status'], 'stopped', report)
        self.assertEqual(report['stopped_at']['phase'], 'part lookup')
        self.assertIn('showed', report['error'])
        self.assertNotIn('self_heal', report)
        self.assertNotIn('recovered', report)
        self.assertEqual(self.cdp.reloads, [])

    # --- (e) the recovery is one shot per apply ----------------------------------------------

    def test_self_heal_is_attempted_at_most_once(self):
        # Two lookup timeouts hit the same apply (the freeze, then the still-frozen retry):
        # exactly one reload serves both, and the second timeout stops immediately.
        self.cdp.stale_js = True
        self.cdp.revive_on_reload = False
        parts = [part('C16360', 5), part('C124', 6)]
        plan = rfq.preview(parts)
        with patch.object(rfq.time, 'monotonic', side_effect=itertools.count(0, 0.25)):
            report = rfq.apply_draft(parts, plan['digest'])
        self.assertEqual(report['status'], 'stopped', report)
        self.assertEqual(report['self_heal'], {'action': 'page_reload', 'recovered': False})
        self.assertEqual(report['stopped_at']['step']['code'], 'C16360')
        self.assertEqual(len(self.cdp.reloads), 1)
        # The step was attempted twice (before and after the reload); only one reload ran.
        self.assertEqual(self.cdp.edits.count(('mpn', 0, 'C16360')), 2)
        # The second part was never reached.
        self.assertNotIn(('mpn', 1, 'C124'), self.cdp.edits)

    # --- the hint names the cause the catalogue route supports -------------------------------

    def test_the_hint_separates_a_stale_page_from_a_missing_catalogue_entry(self):
        step = {'code': 'C16360', 'row': 1}
        catalog = rfq._recovery_hint(step, {'code': 'C16360', 'status': 'catalog'}, reloaded=True)
        missing = rfq._recovery_hint(step, {'code': 'C36672940', 'status': 'global_sourcing'},
                                     reloaded=True)
        unknown = rfq._recovery_hint(step, None, reloaded=True)
        self.assertIn('frozen', catalog)
        self.assertNotIn('has no exact match', catalog)
        self.assertIn('has no exact match', missing)
        self.assertNotIn('frozen', missing)
        self.assertNotEqual(catalog, missing)
        # An unverifiable route stays honest: both causes are named, neither is asserted.
        self.assertIn('could not be verified', unknown)
        self.assertIn('SMT catalogue', unknown)
        self.assertIn('froze', unknown)
        # A reload that already wiped the free text changes the cleanup advice.
        self.assertIn('already wiped', rfq._recovery_hint(step, None, reloaded=True, free_text=False))


if __name__ == '__main__':
    unittest.main()
