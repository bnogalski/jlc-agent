"""The recovery contract for the clean20 E2E deadlock (2026-12-13, Nogal).

E2E evidence: a 45-part apply stopped at row 25 with "RFQ timed out waiting for exact code
C36672940 and its quantity input in row 25" (C36672940 is a Global Sourcing componentCode with
no JLCPCB SMT catalogue entry, so the site's part lookup never answers for it). The stopped row
kept the typed code as free text (mpn="C36672940", code="", quantity=null), and every recovery
preview was then rejected with "RFQ row 25 is unresolved or has an unsupported code: ''" --
including a preview whose only change was remove_rows for that same row (calls #67, #68, #69).

This file began as the red baseline pinning that deadlock; after the fix the assertions express
the desired behaviour: the stop report names the row, the code and the recovery payloads;
remove_rows reaches an unresolved row by number (empty code) or by its typed free text;
clear_rows blanks it for a replacement code; and the recovered applies reach 'applied'. A delta
that ignores the unresolved row is still refused -- but with instructions, so the model decides
what to do with the row instead of being locked out of the form.
"""
import itertools
import unittest
from unittest.mock import patch

from jlc_agent import app as jlc_app, rfq
from jlc_agent.app import JlcError
from tests.test_rfq import FakeCdp, part, row


class UnansweringCatalogCdp(FakeCdp):
    """The site's part lookup answers catalogue codes but never resolves a code the SMT
    catalogue does not contain: no candidate appears, the row keeps the typed text,
    and the code cell (cells[3]) stays empty -- exactly the E2E row-25 shape."""

    def __init__(self):
        super().__init__()
        self.never_resolve = set()  # codes with no SMT catalogue entry

    def pump(self, seconds):
        if self.pending and self.pending[1] in self.never_resolve:
            return  # no candidate ever appears; the lookup stays pending forever
        super().pump(seconds)


class TestRfqRecoveryDeadlock(unittest.TestCase):
    def setUp(self):
        self.cdp = UnansweringCatalogCdp()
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
        # The live catalogue check has its own tests; these stay offline.
        patcher = patch.object(rfq, '_part_statuses', return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def _stop_apply(self, parts):
        plan = rfq.preview(parts)
        with patch.object(rfq.time, 'monotonic', side_effect=itertools.count(0, 0.25)):
            report = rfq.apply_draft(parts, plan['digest'])
        self.assertEqual(report['status'], 'stopped')
        self.assertEqual(report['stopped_at']['phase'], 'part lookup')
        self.assertFalse(report['submitted'])
        return report

    # --- An apply stop leaves the row recoverable, with the recovery spelled out ------------

    def test_apply_stop_report_names_the_row_code_and_recovery_payloads(self):
        # E2E replay: part 1 resolves from the catalogue, part 2 (a Global Sourcing-only
        # code) never resolves, and the apply stops on it after LOOKUP_TIMEOUT.
        self.cdp.never_resolve = {'C36672940'}
        parts = [part('C123', 42), part('C36672940', 20), part('C9900167681', 20)]
        plan = rfq.preview(parts)
        report = self._stop_apply(parts)
        self.assertEqual(report['verified'], plan['steps'][:1])
        self.assertEqual(report['error'],
                         'RFQ timed out waiting for exact code C36672940 and its quantity input in row 2.')
        # The stopped row keeps the typed code as free text; code cell and quantity stay empty
        # (E2E readback #66 row 25: {"code": "", "mpn": "C36672940", "quantity": null, ...}).
        self.assertEqual(rfq.read()['rows'], [
            dict(row('C123', 'C123', '42', '', ''), row=1),
            dict(row(mpn='C36672940'), row=2),
        ])
        # The stop report is actionable: which row, which code, why it never resolved, and the
        # exact payloads that recover the session (E2E calls #67-#69 were blind guessing).
        hint = report['hint']
        self.assertIn('Row 2', hint)
        self.assertIn('C36672940', hint)
        self.assertIn('SMT catalogue', hint)
        self.assertIn("remove_rows=[{row: 2, code: ''}]", hint)
        self.assertIn('clear_rows=[{row: 2}]', hint)
        self.assertIn('part_status', hint)

    def test_recovery_previews_and_applies_after_a_stop(self):
        self.cdp.never_resolve = {'C36672940'}
        self._stop_apply([part('C123', 42), part('C36672940', 20)])
        stuck = rfq.read()['rows'][1]
        self.assertEqual((stuck['code'], stuck['mpn']), ('', 'C36672940'))
        stopped_edits = list(self.cdp.edits)

        # A delta that ignores the unresolved row is still refused -- but the refusal now says
        # how to address the row, instead of bricking every preview (E2E #67/#68).
        delta = [part('C9900167681', 20)]
        owned = [dict(row=1, code='C123')]
        with self.assertRaisesRegex(JlcError, r"RFQ row 2 is unresolved.*remove_rows.*clear_rows"):
            rfq.preview(delta, owned)
        self.assertEqual(self.cdp.edits, stopped_edits)  # fail-closed: a refusal edits nothing

        # E2E #69: remove_rows reaches the row through its typed free text.
        removal = [dict(row=2, code='C36672940')]
        recovery = rfq.preview(delta, owned, removal)
        self.assertEqual(recovery['remove_rows'], removal)
        self.assertEqual([(s['action'], s['row'], s['code']) for s in recovery['steps']],
                         [('add', 3, 'C9900167681'), ('remove', 2, 'C36672940')])
        report = rfq.apply_draft(delta, recovery['digest'], owned, removal)
        self.assertEqual(report['status'], 'applied', report)
        self.assertEqual(report['verified'], recovery['steps'])
        self.assertEqual([r['code'] for r in rfq.read()['rows']], ['C123', 'C9900167681'])
        self.assertEqual(self.cdp.edits, stopped_edits + [
            ('add', None, None), ('mpn', 2, 'C9900167681'), ('quantity', 2, '20'),
            ('remove', 1, None),
        ])

    def test_remove_rows_empty_code_recovers_a_stuck_row(self):
        # Lock 1 of the old deadlock: no payload could address a row whose code cell is empty.
        # The empty code now targets the row by number alone, in any state.
        self.cdp.never_resolve = {'C36672940'}
        self._stop_apply([part('C123', 42), part('C36672940', 20)])
        stopped_edits = list(self.cdp.edits)

        by_number = rfq.preview(remove_rows=[dict(row=2, code='')])
        self.assertEqual(by_number['steps'],
                         [{'code': '', 'row': 2, 'action': 'remove', 'previous_quantity': None}])
        report = rfq.apply_draft(digest=by_number['digest'], remove_rows=[dict(row=2, code='')])
        self.assertEqual(report['status'], 'applied', report)
        self.assertEqual(report['verified'], by_number['steps'])
        self.assertEqual(rfq.read()['rows'], [dict(row('C123', 'C123', '42', '', ''), row=1)])
        self.assertEqual(self.cdp.edits, stopped_edits + [('remove', 1, None)])

    def test_clear_row_swaps_the_code_in_place(self):
        # The cheaper recovery: clear_rows blanks the unresolved row and the same preview
        # refills it with a catalogue code -- "swap the code" as one payload.
        self.cdp.never_resolve = {'C36672940'}
        self._stop_apply([part('C123', 42), part('C36672940', 20)])
        stopped_edits = list(self.cdp.edits)

        swap = rfq.preview([part('C9900167681', 20)], clear_rows=[dict(row=2)])
        self.assertEqual(swap['clear_rows'], [dict(row=2)])
        self.assertEqual([(s['action'], s['row']) for s in swap['steps']],
                         [('clear', 2), ('fill_empty', 2)])
        report = rfq.apply_draft([part('C9900167681', 20)], swap['digest'], clear_rows=[dict(row=2)])
        self.assertEqual(report['status'], 'applied', report)
        self.assertEqual(report['verified'], swap['steps'])
        self.assertEqual(rfq.read()['rows'], [
            dict(row('C123', 'C123', '42', '', ''), row=1),
            dict(row('C9900167681', 'C9900167681', '20', '', ''), row=2),
        ])
        self.assertEqual(self.cdp.edits, stopped_edits + [
            ('mpn', 1, ''), ('mpn', 1, 'C9900167681'), ('quantity', 1, '20'),
        ])

    # --- Payloads can target an unresolved row (the old double lock) ------------------------

    def test_payloads_can_target_an_unresolved_row(self):
        # A stuck row (E2E readback shape): code cell empty, typed code as free text.
        self.cdp.rows = [row('C123', 'C123', '42', '', ''), row(mpn='C36672940')]
        for code in ('', 'C36672940'):
            with self.subTest(code=code):
                plan = rfq.preview(remove_rows=[dict(row=2, code=code)])
                self.assertEqual([(s['action'], s['row'], s['code']) for s in plan['steps']],
                                 [('remove', 2, code)])
        # clear_rows reaches the same row: the scan no longer dies on it.
        plan = rfq.preview(clear_rows=[dict(row=2)])
        self.assertEqual([(s['action'], s['row']) for s in plan['steps']], [('clear', 2)])
        self.assertEqual(self.cdp.edits, [])
        # The code field still refuses non-C-code strings (fail-closed on payload shape).
        with self.assertRaisesRegex(JlcError, '1-based row number'):
            rfq.preview(remove_rows=[dict(row=2, code=123)])

    def test_remove_and_clear_refuse_rows_that_do_not_match_their_claim(self):
        # A remove_rows code that is neither in the row's code cell nor its typed text is a
        # mismatch (fail-closed): read the row, then remove it by its real code or by number.
        self.cdp.rows = [row('C123', 'C123', '42', '', ''), row('C9900167681', 'C9900167681', '20', '', '')]
        with self.assertRaisesRegex(JlcError, 'Declared remove_rows row 2 does not contain exact code C36672940'):
            rfq.preview(remove_rows=[dict(row=2, code='C36672940')])
        # A code that lives in another row does not address this row.
        self.cdp.rows = [row('C123', 'C123', '42', '', ''), row()]
        with self.assertRaisesRegex(JlcError, 'Declared remove_rows row 2 does not contain exact code C123'):
            rfq.preview(remove_rows=[dict(row=2, code='C123')])
        # Row numbers outside the form are refused, not wrapped around.
        self.cdp.rows = [row('C123', 'C123', '42', '', '')]
        with self.assertRaisesRegex(JlcError, 'outside'):
            rfq.preview(remove_rows=[dict(row=5, code='')])
        with self.assertRaisesRegex(JlcError, 'outside'):
            rfq.preview(clear_rows=[dict(row=5)])
        # clear_rows has a narrower contract: only unresolved rows with free text to clear.
        self.cdp.rows = [row('C123', 'C123', '42', '', ''), row()]
        with self.assertRaisesRegex(JlcError, 'already blank'):
            rfq.preview(clear_rows=[dict(row=2)])
        self.cdp.rows = [row('C123', 'C123', '42', '', '')]
        with self.assertRaisesRegex(JlcError, 'is resolved'):
            rfq.preview(clear_rows=[dict(row=1)])
        # Format and exclusivity errors stay.
        for bad in (dict(row=0), dict(row='1'), dict(code='C123'), dict(row=1, code='C123')):
            with self.subTest(bad=bad), self.assertRaisesRegex(JlcError, '1-based row number'):
                rfq.preview(clear_rows=[bad])
        with self.assertRaisesRegex(JlcError, 'both remove_rows and clear_rows'):
            rfq.preview(remove_rows=[dict(row=1, code='')], clear_rows=[dict(row=1)])
        with self.assertRaisesRegex(JlcError, 'both owned_rows and clear_rows'):
            rfq.preview([part()], owned_rows=[dict(row=1, code='C123')], clear_rows=[dict(row=1)])
        self.assertEqual(self.cdp.edits, [])

    # --- The stop leaves the form readable; the state is inspectable -------------------------

    def test_stopped_form_stays_readable_and_is_recoverable(self):
        # jlc_rfq_read keeps working (the row is inert free text), so an operator can see the
        # state -- and after the fix the same state is plannable (E2E #66 read vs #67-#69).
        self.cdp.never_resolve = {'C36672940'}
        self._stop_apply([part('C123', 42), part('C36672940', 20)])
        first = rfq.read()
        self.assertEqual(first['rows'][1]['mpn'], 'C36672940')
        self.assertEqual(first['rows'][1]['code'], '')
        self.assertEqual(rfq.read(), first)  # a read does not change the fingerprint
        recovery = rfq.preview(remove_rows=[dict(row=2, code='')])
        result = rfq.apply_draft(digest=recovery['digest'], remove_rows=[dict(row=2, code='')])
        self.assertEqual(result['status'], 'applied', result)
        self.assertEqual([r['code'] for r in rfq.read()['rows']], ['C123'])


if __name__ == '__main__':
    unittest.main()
