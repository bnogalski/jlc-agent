import asyncio
import copy
import importlib.util
import itertools
import json
import unittest
from typing import cast
from unittest.mock import patch

from jlc_agent import app as jlc_app, rfq
from jlc_agent.app import JlcError


def row(code='', mpn='', quantity=None, target_price=None, lead_days=None):
    return dict(code=code, mpn=mpn, quantity=quantity, target_price=target_price, lead_days=lead_days)


def part(code='C123', quantity=42):
    return dict(code=code, quantity=quantity)


class FakeCdp:
    def __init__(self):
        self.rows = [row()]
        self.edits = []
        self.url = rfq.URL
        self.document = 1
        self.customer = 'customer-id'
        self.error = None
        self.lookup = None
        self.stock = 'available'
        self.drop_quantity = False
        self.collateral = False
        self.pending = None
        self.expanded_open = False
        self.expanded_error = None
        self.resolved_mpn = None
        self.lookup_pumps = 0
        self.late_fill = None
        self.skip_late_fill_read = False
        self.quantity_edit_count = 0
        # E2E 2026-12-14: the form's own JS frozen after a long uptime. The page renders and
        # edits land, but the site's part lookup never reacts; a Page.reload revives it.
        self.stale_js = False
        self.revive_on_reload = True
        self.freeze_after_resolves = None  # freeze once this many lookups have resolved
        self.resolved_count = 0
        self.froze_once = False  # freeze_after_resolves fires a single time, mid-apply
        self.reloads = []  # every Page.reload this fake received
        self.rendering = 0
        self.reload_render_pumps = 2  # reads fail for this many pumps after a reload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def send(self, method, params):
        if method == 'Page.reload':
            assert params == {'ignoreCache': True}
            self.reloads.append(dict(params))
            # The fresh document: new timeOrigin, no pending lookup, no open selector, and
            # the stop row's unresolved free text (never sent to the server) wiped clean.
            self.document += 1
            self.pending = None
            self.expanded_open = False
            for r in self.rows:
                if not r['code'] and r['mpn']:
                    r['mpn'] = ''
            if self.revive_on_reload:
                self.stale_js = False
            self.rendering = self.reload_render_pumps
            return {}
        assert method == 'Network.getCookies' and params == {'urls': [rfq.URL]}
        return {'cookies': [{'name': 'jlc_session_customer_code', 'value': self.customer}]}

    def pump(self, seconds):
        if self.rendering > 0:
            self.rendering -= 1
            return
        if self.stale_js:
            return  # the frozen form's own lookup never reacts
        if self.pending:
            # A slow part search: the pending lookup resolves only after this many pumped
            # event batches (each pump is one 0.25 s wait tick in the mocked clock).
            if self.lookup_pumps > 0:
                self.lookup_pumps -= 1
                return
            index, code = self.pending
            update = dict(code=code, quantity='', target_price='', lead_days='')
            if self.resolved_mpn is not None:
                update['mpn'] = self.resolved_mpn
                update['quantity'] = '1'
            self.rows[index].update(update)
            self.pending = None
            self.resolved_count += 1
            if (self.freeze_after_resolves is not None and not self.froze_once
                    and self.resolved_count >= self.freeze_after_resolves):
                self.stale_js = True
                self.froze_once = True

    def evaluate(self, expression, timeout):
        script, args = expression.rsplit('(...', 1)
        assert script == rfq.FORM
        url, action, expected, i, value = json.loads(args[:-1])
        if self.url != url:
            return {'error': 'RFQ page URL changed'}
        if self.rendering > 0:
            return {'error': 'RFQ page is still rendering after its reload'}
        if self.error:
            return {'error': self.error}
        if action == 'select_expanded':
            assert self.expanded_open
            assert expected['document'] == self.document
            self.edits.append((action, i, value))
            if self.expanded_error:
                return {'error': self.expanded_error}
            self.expanded_open = False
            self.pending = (i, value)
            return {'selected': True}
        if self.expanded_open:
            return {'error': 'RFQ has an open expanded selector; resolve it manually'}
        # The site can finish a row's part lookup after its quantity edit was already
        # verified: the late fill rewrites the row on a later read, resetting the quantity
        # input to the site default. It only lands once a quantity edit happened in this
        # apply, on a row that already shows a quantity, and never on the readback directly
        # following an edit (time passes between reads).
        if action == 'read':
            skip, self.skip_late_fill_read = self.skip_late_fill_read, False
            if (self.late_fill is not None and not skip and self.quantity_edit_count
                    and self.rows[self.late_fill[0]]['quantity'] not in (None, '')):
                index, quantity, persistent = self.late_fill
                self.rows[index]['quantity'] = quantity
                if not persistent:
                    self.late_fill = None
        state = dict(document=self.document, rows=copy.deepcopy(self.rows))
        if action == 'read':
            return state
        assert state == expected
        self.edits.append((action, i, value))
        if action == 'add':
            self.rows.append(row())
        elif action == 'mpn':
            if value == '':
                # clear_rows: wiping an unresolved row's free text back to the blank state;
                # an empty blur never fires the site's part lookup
                assert not self.rows[i]['code'], 'only an unresolved row can be cleared'
                self.rows[i]['mpn'] = ''
            else:
                assert self.rows[i] == row()
                self.rows[i]['mpn'] = value
                if self.lookup == 'selector':
                    self.error = 'RFQ has an open selector or dialog'
                elif self.lookup == 'expanded':
                    self.expanded_open = True
                else:
                    self.pending = (i, self.lookup or value)
        elif action == 'quantity':
            assert self.rows[i]['code']
            if not self.drop_quantity:
                self.rows[i]['quantity'] = value
            if self.collateral:
                self.rows[i]['target_price'] = '9'
            self.quantity_edit_count += 1
            self.skip_late_fill_read = True
        elif action in ('target_price', 'lead_days'):
            assert self.rows[i]['code']
            self.rows[i][action] = value
        elif action == 'remove':
            assert len(self.rows) > 1, 'remove icon only exists when tableData.length > 1'
            del self.rows[i]
        else:
            raise AssertionError(f'unexpected action {action}')
        return {'edited': True}


class TestRfq(unittest.TestCase):
    def setUp(self):
        self.cdp = FakeCdp()
        self.tab = dict(type='page', url=rfq.URL, id='rfq', webSocketDebuggerUrl='fake')
        self.mock_patch('devtools_up', True)
        self.mock_patch('devtools_up', True, target=jlc_app)
        self.targets = self.mock_patch('targets', [self.tab], target=jlc_app)
        self.Cdp = self.mock_patch('Cdp', self.cdp)
        self.app_Cdp = self.mock_patch('Cdp', self.cdp, target=jlc_app)
        # The live catalogue check has its own tests (tests/test_rfq_preview_validation.py);
        # these form tests stay offline and deterministic.
        self.mock_patch('_part_statuses', [])

    def mock_patch(self, name, value, target=None):
        patcher = patch.object(target or rfq, name, return_value=value)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_read_and_preview_stable_no_edits(self):
        before = rfq.read()
        self.assertEqual(before['rows'], [dict(row(), row=1)])
        plan = rfq.preview([part()])
        self.cdp.stock = 'out of stock'
        self.assertEqual(rfq.preview([part()]), plan)
        self.assertEqual(before['fingerprint'], plan['fingerprint'])
        self.assertNotIn('customer-id', repr(before))
        self.assertEqual(self.cdp.edits, [])

    def test_exact_open_tab_only(self):
        for tabs in ([], [dict(self.tab, url=rfq.URL + '?x=1')], [self.tab, dict(self.tab, id='second')]):
            with self.subTest(tabs=tabs):
                self.targets.return_value = tabs
                with self.assertRaisesRegex(JlcError, 'exactly one'):
                    rfq.read()
        self.Cdp.assert_not_called()
        self.targets.return_value = [self.tab]
        self.cdp.url += '/'
        with self.assertRaisesRegex(JlcError, 'URL changed'):
            rfq.read()

    def test_requires_login_and_known_layout(self):
        self.cdp.customer = ''
        with self.assertRaisesRegex(JlcError, 'logged-in'):
            rfq.read()
        self.cdp.customer = 'customer-id'
        self.cdp.error = 'Unsupported RFQ layout'
        with self.assertRaisesRegex(JlcError, 'layout'):
            rfq.preview([part()])
        self.assertEqual(self.cdp.edits, [])

    def test_inputs_not_coerced(self):
        for qty in (0, -1, '2', 2.0, True, 2**53):
            with self.subTest(qty=qty), self.assertRaisesRegex(JlcError, 'positive integer'):
                rfq.preview([part(quantity=qty)])
        for code in ('c123', 'C123 ', 'C１２３', 'C123\n'):
            with self.subTest(code=code), self.assertRaisesRegex(JlcError, 'exact uppercase'):
                rfq.preview([part(code=code)])
        with self.assertRaisesRegex(JlcError, 'Duplicate desired'):
            rfq.preview([part(), part()])
        self.Cdp.assert_not_called()

    def test_form_limits_are_checked_before_connecting(self):
        with self.assertRaisesRegex(JlcError, '9999999'):
            rfq.preview([part(quantity=10_000_000)])
        with self.assertRaisesRegex(JlcError, '200'):
            rfq.preview([part(f'C{i}') for i in range(1, 202)])
        self.Cdp.assert_not_called()

    def test_preview_counts_unrelated_rows_against_form_limit(self):
        self.cdp.rows = [row(f'C{i}', f'OEM{i}', '1') for i in range(1, 201)]
        with self.assertRaisesRegex(JlcError, '200'):
            rfq.preview([part('C201')])
        self.assertEqual(self.cdp.edits, [])

    def test_stale_state_or_payload_never_edits(self):
        wanted = [part()]
        baseline = rfq.preview(wanted)
        for name, value in [('document', 2), ('customer', 'other'), ('rows', [row(), row()])]:
            previous = getattr(self.cdp, name)
            setattr(self.cdp, name, value)
            with self.subTest(name=name), self.assertRaisesRegex(JlcError, 'stale'):
                rfq.apply_draft(wanted, baseline['digest'])
            setattr(self.cdp, name, previous)
        for field in ('mpn', 'quantity', 'target_price', 'lead_days'):
            self.cdp.rows[0][field] = '1'
            changed = rfq.read()
            self.assertNotEqual(changed['fingerprint'], baseline['fingerprint'])
            with self.assertRaisesRegex(JlcError, 'no longer applies'):
                rfq.apply_draft(wanted, baseline['digest'])
            self.cdp.rows = [row()]
        with self.assertRaisesRegex(JlcError, 'payload'):
            rfq.apply_draft([part(quantity=43)], baseline['digest'])
        self.assertEqual(self.cdp.edits, [])

    def test_collisions_duplicates_unresolved_and_exact_ownership(self):
        existing = row('C123', 'OEM123', '42', '0.10', '5')
        self.cdp.rows = [existing, row()]
        with self.assertRaisesRegex(JlcError, 'not declare it owned'):
            rfq.preview([part()])
        with self.assertRaisesRegex(JlcError, 'does not contain'):
            rfq.preview([part()], [dict(row=2, code='C123')])
        owned = [dict(row=1, code='C123')]
        plan = rfq.preview([part()], owned)
        self.assertEqual(plan['steps'][0]['action'], 'keep')
        with self.assertRaisesRegex(JlcError, 'no longer applies'):
            rfq.apply_draft([part()], plan['digest'])
        self.assertEqual(rfq.apply_draft([part()], plan['digest'], owned)['status'], 'applied')
        self.cdp.rows[1] = existing.copy()
        with self.assertRaisesRegex(JlcError, 'Duplicate existing'):
            rfq.preview([part()], owned)
        self.cdp.rows[1] = row(mpn='user typed')
        with self.assertRaisesRegex(JlcError, 'unresolved'):
            rfq.preview([part()], owned)
        self.assertEqual(self.cdp.edits, [])

    def test_owned_rows_delta_only_parts_are_accepted(self):
        # E2E 2026-12-13: preview rejected owned_rows + parts holding only new codes (the owned
        # codes not repeated in parts) with the row-format error, forcing the full-list recipe.
        # owned_rows marks existing rows to keep; parts may overlap them (update) or not (delta).
        existing = row('C123', 'OEM123', '42', '0.10', '5')
        self.cdp.rows = [existing.copy(), row()]
        owned = [dict(row=1, code='C123')]
        delta = [part('C124', 7)]
        plan = rfq.preview(delta, owned)
        self.assertEqual([(s['action'], s['row']) for s in plan['steps']], [('fill_empty', 2)])
        self.assertEqual(plan['owned_rows'], owned)
        result = rfq.apply_draft(delta, plan['digest'], owned)
        self.assertEqual(result['status'], 'applied', result)
        self.assertEqual(result['verified'], plan['steps'])
        self.assertEqual(self.cdp.rows[0], existing)
        self.assertEqual(self.cdp.rows[1], row('C124', 'C124', '7', '', ''))
        self.assertEqual(self.cdp.edits, [('mpn', 1, 'C124'), ('quantity', 1, '7')])

    def test_owned_rows_format_error_tells_the_real_condition(self):
        # The old message blamed the row format while _inputs actually also required every
        # owned code to reappear in parts; the message must describe only the format check.
        for bad in (dict(row=0, code='C123'), dict(row='1', code='C123'), dict(row=1, code='c123'),
                    dict(row=1), dict(code='C123'), dict(row=1, code='C123', quantity=2)):
            with self.subTest(bad=bad), self.assertRaisesRegex(JlcError, '1-based row number'):
                rfq.preview([part()], [bad])
        # An owned code absent from parts is checked against the open form, not rejected upfront.
        self.cdp.rows = [row('C123', 'OEM123', '42', '', '')]
        with self.assertRaisesRegex(JlcError, 'does not contain exact code'):
            rfq.preview([part('C124')], [dict(row=1, code='C999')])
        self.assertEqual(self.cdp.edits, [])

    def test_verified_mixed_changes_no_submit(self):
        untouched = row('C999', 'OEM999', '83', '2.15', '21')
        existing = row('C123', 'OEM123', '1', '0.10', '5')
        self.cdp.rows = [untouched.copy(), row(), existing.copy()]
        parts = [part('C124'), part('C123'), part('C125', 21)]
        owned = [dict(row=3, code='C123')]
        plan = rfq.preview(parts, owned)
        result = rfq.apply_draft(parts, plan['digest'], owned)
        self.assertEqual(result['status'], 'applied', result)
        self.assertEqual(result['verified'], plan['steps'])
        self.assertEqual(result['draft'], rfq.read())
        self.assertEqual(self.cdp.rows[0], untouched)
        self.assertEqual(self.cdp.rows[2], dict(existing, quantity='42'))
        self.assertFalse(result['submitted'])
        self.assertEqual(self.cdp.edits, [('mpn', 1, 'C124'), ('quantity', 1, '42'), ('quantity', 2, '42'),
                                          ('add', None, None), ('mpn', 3, 'C125'), ('quantity', 3, '21')])

    def test_ambiguous_lookup_and_mismatch_stop_after_partial_edit(self):
        for lookup, error in [('selector', 'open selector'), ('C999', 'showed')]:
            with self.subTest(lookup=lookup):
                self.cdp.__init__()
                self.cdp.lookup = lookup
                self.cdp.rows = [row('C123', 'OEM123', '1', '', ''), row()]
                parts = [part(), part('C124'), part('C125')]
                owned = [dict(row=1, code='C123')]
                plan = rfq.preview(parts, owned)
                report = rfq.apply_draft(parts, plan['digest'], owned)
                self.assertEqual(report['status'], 'stopped')
                self.assertIn(error, report['error'])
                self.assertEqual(report['verified'], plan['steps'][:1])
                self.assertEqual(report['stopped_at']['phase'], 'part lookup')
                self.assertFalse(report['submitted'])
                self.assertEqual(self.cdp.edits, [('quantity', 0, '42'), ('mpn', 1, 'C124')])

    def test_quantity_requires_exact_readback_and_no_collateral(self):
        for flag, error in [('drop_quantity', 'expected 42'), ('collateral', 'another field')]:
            with self.subTest(flag=flag):
                self.cdp.__init__()
                setattr(self.cdp, flag, True)
                wanted = [part()]
                report = rfq.apply_draft(wanted, rfq.preview(wanted)['digest'])
                self.assertEqual(report['status'], 'stopped')
                self.assertEqual(report['verified'], [])
                self.assertIn(error, report['error'])
                self.assertEqual(report['draft'], rfq.read())

    def test_target_price_and_lead_days_validation(self):
        for bad_tp in (0, -1, True, False, float('nan'), float('inf'), 1_000_001, 0.0000001,
                       '0', '0.00', '-0.5', '1e-3', '0.1234567', ' 0.5', '00.5', '.5', []):
            with self.subTest(target_price=bad_tp), self.assertRaisesRegex(JlcError, 'target_price'):
                rfq.preview([{'code': 'C123', 'quantity': 10, 'target_price': bad_tp}])
        for bad_ld in (0, -5, 366, True, False, 1.5, '7'):
            with self.subTest(lead_days=bad_ld), self.assertRaisesRegex(JlcError, 'lead_days'):
                rfq.preview([{'code': 'C123', 'quantity': 10, 'lead_days': bad_ld}])
        with self.assertRaisesRegex(JlcError, 'exact uppercase'):
            rfq.preview([{'code': 'C123', 'quantity': 10, 'extra': 1}])
        self.Cdp.assert_not_called()

    def test_target_price_and_lead_days_preview_and_apply(self):
        existing = row('C200', 'OEM200', '50', '0.05', '10')
        self.cdp.rows = [row(), existing.copy()]
        wanted = [
            {'code': 'C123', 'quantity': 100, 'target_price': 0.00001, 'lead_days': 14},
            {'code': 'C200', 'quantity': 50, 'target_price': '0.045', 'lead_days': 10},
        ]
        owned = [{'row': 2, 'code': 'C200'}]
        plan = rfq.preview(wanted, owned)
        self.assertEqual(plan['parts'][0]['target_price'], '0.00001')
        self.assertEqual([s['action'] for s in plan['steps']], ['fill_empty', 'update'])
        result = rfq.apply_draft(wanted, plan['digest'], owned)
        self.assertEqual(result['status'], 'applied', result)
        self.assertFalse(result['submitted'])
        self.assertEqual(self.cdp.rows[0]['target_price'], '0.00001')
        self.assertEqual(self.cdp.rows[0]['lead_days'], '14')
        self.assertEqual(self.cdp.rows[1]['target_price'], '0.045')
        self.assertEqual(self.cdp.rows[1]['lead_days'], '10')
        # For row 2, quantity and lead_days already matched, so only target_price was edited.
        self.assertEqual(self.cdp.edits, [
            ('mpn', 0, 'C123'), ('quantity', 0, '100'), ('target_price', 0, '0.00001'), ('lead_days', 0, '14'),
            ('target_price', 1, '0.045'),
        ])
        # Re-previewing identical values plans 'keep' with zero edits.
        self.cdp.edits.clear()
        keep_plan = rfq.preview(wanted, [{'row': 1, 'code': 'C123'}, {'row': 2, 'code': 'C200'}])
        self.assertEqual([s['action'] for s in keep_plan['steps']], ['keep', 'keep'])
        keep_res = rfq.apply_draft(wanted, keep_plan['digest'], [{'row': 1, 'code': 'C123'}, {'row': 2, 'code': 'C200'}])
        self.assertEqual(keep_res['status'], 'applied')
        self.assertEqual(self.cdp.edits, [])

    def test_remove_rows_validation_and_descending_order(self):
        self.cdp.rows = [
            row('C100', 'OEM100', '10', '', ''),
            row('C200', 'OEM200', '20', '', ''),
            row('C300', 'OEM300', '30', '', ''),
        ]
        with self.assertRaisesRegex(JlcError, 'nonempty list'):
            rfq.preview([], None, [])
        with self.assertRaisesRegex(JlcError, 'Duplicate remove_rows row'):
            rfq.preview(remove_rows=[{'row': 1, 'code': 'C100'}, {'row': 1, 'code': 'C200'}])
        with self.assertRaisesRegex(JlcError, 'both owned_rows and remove_rows'):
            rfq.preview([part('C100')], [{'row': 1, 'code': 'C100'}], [{'row': 1, 'code': 'C200'}])
        with self.assertRaisesRegex(JlcError, 'both parts and remove_rows'):
            rfq.preview([part('C100')], remove_rows=[{'row': 2, 'code': 'C100'}])
        self.Cdp.assert_not_called()

        with self.assertRaisesRegex(JlcError, 'does not contain exact code'):
            rfq.preview(remove_rows=[{'row': 1, 'code': 'C999'}])

        # Mixed update (row 2), add (C400), and remove (rows 1 and 3 in ascending input order).
        wanted = [part('C200', 25), part('C400', 40)]
        owned = [{'row': 2, 'code': 'C200'}]
        removals = [{'row': 1, 'code': 'C100'}, {'row': 3, 'code': 'C300'}]
        plan = rfq.preview(wanted, owned, removals)
        self.assertEqual(plan['remove_rows'], removals)
        self.assertEqual(
            [(s['action'], s['row'], s['code']) for s in plan['steps']],
            [('update_quantity', 2, 'C200'), ('add', 4, 'C400'), ('remove', 3, 'C300'), ('remove', 1, 'C100')],
        )
        result = rfq.apply_draft(wanted, plan['digest'], owned, removals)
        self.assertEqual(result['status'], 'applied', result)
        self.assertFalse(result['submitted'])
        self.assertEqual([r['code'] for r in self.cdp.rows], ['C200', 'C400'])
        self.assertEqual(self.cdp.rows[0]['quantity'], '25')
        self.assertEqual(self.cdp.edits, [
            ('quantity', 1, '25'), ('add', None, None), ('mpn', 3, 'C400'), ('quantity', 3, '40'),
            ('remove', 2, None), ('remove', 0, None),
        ])

    def test_remove_last_remaining_row_adds_blank_first(self):
        self.cdp.rows = [row('C123', 'OEM123', '10', '', '')]
        removals = [{'row': 1, 'code': 'C123'}]
        plan = rfq.preview(remove_rows=removals)
        self.assertEqual(plan['steps'], [{'code': 'C123', 'row': 1, 'action': 'remove', 'previous_quantity': '10'}])
        result = rfq.apply_draft(digest=plan['digest'], remove_rows=removals)
        self.assertEqual(result['status'], 'applied', result)
        self.assertFalse(result['submitted'])
        self.assertEqual(self.cdp.rows, [row()])
        self.assertEqual(self.cdp.edits, [('add', None, None), ('remove', 0, None)])

    def test_open_page(self):
        with self.assertRaisesRegex(JlcError, 'order_guide'):
            rfq.open_page('   ')
        self.app_Cdp.assert_not_called()

        # Already open: exact request_quote, query-bearing order_guide, and bom_tool.
        self.assertEqual(
            rfq.open_page('request_quote'),
            {'what': 'request_quote', 'url': rfq.URL, 'opened': False, 'already_open': True},
        )
        guide_tab = dict(type='page', url=rfq.ORDER_GUIDE_URL + '?searchTxt=C123', id='og', webSocketDebuggerUrl='og-ws')
        self.targets.return_value = [guide_tab]
        self.assertEqual(
            rfq.open_page('order_guide'),
            {'what': 'order_guide', 'url': rfq.ORDER_GUIDE_URL, 'opened': False, 'already_open': True},
        )
        bom_tab = dict(type='page', url='https://jlcpcb.com/parts/bom-tool-res/?fileAccessId=b1', id='bt', webSocketDebuggerUrl='bt-ws')
        self.targets.return_value = [bom_tab]
        self.assertEqual(
            rfq.open_page('bom_tool'),
            {'what': 'bom_tool', 'url': rfq.BOM_TOOL_URL, 'opened': False, 'already_open': True},
        )
        self.app_Cdp.assert_not_called()

        # Opens via user-center tab using window.open with userGesture=True and waits for SPA readiness.
        uc_tab = dict(type='page', url='https://jlcpcb.com/user-center/orders', id='uc', webSocketDebuggerUrl='uc-ws')
        other_tab = dict(type='page', url='https://jlcpcb.com/parts', id='p', webSocketDebuggerUrl='p-ws')
        open_cdp = unittest.mock.MagicMock()
        open_cdp.__enter__.return_value = open_cdp
        open_cdp.send.return_value = {'result': {'type': 'boolean', 'value': True}}
        ready_cdp = unittest.mock.MagicMock()
        ready_cdp.__enter__.return_value = ready_cdp
        ready_cdp.evaluate.side_effect = [False, False, True]
        self.app_Cdp.side_effect = [open_cdp, ready_cdp]
        self.targets.side_effect = [[other_tab, uc_tab], [other_tab, uc_tab], [other_tab, uc_tab, self.tab]]
        with patch.object(jlc_app.time, 'sleep'):
            opened = rfq.open_page('request_quote')
        self.assertEqual(opened, {'what': 'request_quote', 'url': rfq.URL, 'opened': True, 'already_open': False})
        self.assertEqual(self.app_Cdp.call_args_list, [unittest.mock.call('uc-ws'), unittest.mock.call('fake')])
        open_cdp.send.assert_called_once_with(
            'Runtime.evaluate',
            {
                'expression': f"Boolean(window.open({json.dumps(rfq.URL)}, '_blank'))",
                'userGesture': True,
                'returnByValue': True,
            },
            timeout=10,
        )
        self.assertEqual(ready_cdp.evaluate.call_count, 3)

        # order_guide waits for document.readyState === 'complete' on the componentSearch URL.
        og_ready_cdp = unittest.mock.MagicMock()
        og_ready_cdp.__enter__.return_value = og_ready_cdp
        og_ready_cdp.evaluate.side_effect = [False, True]
        self.app_Cdp.side_effect = [open_cdp, og_ready_cdp]
        self.targets.side_effect = [[uc_tab], [uc_tab, guide_tab]]
        with patch.object(jlc_app.time, 'sleep'):
            og_opened = rfq.open_page('order_guide')
        self.assertEqual(og_opened, {'what': 'order_guide', 'url': rfq.ORDER_GUIDE_URL, 'opened': True, 'already_open': False})
        self.assertEqual(og_ready_cdp.evaluate.call_count, 2)

        # Tab appears but SPA never finishes rendering -> clear rendering timeout error.
        stuck_cdp = unittest.mock.MagicMock()
        stuck_cdp.__enter__.return_value = stuck_cdp
        stuck_cdp.evaluate.return_value = False
        self.app_Cdp.side_effect = [open_cdp, stuck_cdp]
        self.targets.side_effect = [[uc_tab], [uc_tab, self.tab]]
        with patch.object(jlc_app.time, 'monotonic', side_effect=[0.0, 1.0, 2.0, 3.0, 26.0, 26.0]), \
                patch.object(jlc_app.time, 'sleep'):
            with self.assertRaisesRegex(JlcError, 'did not finish rendering'):
                rfq.open_page('request_quote')

        # Tab never appears -> clear manual-open instruction.
        self.app_Cdp.side_effect = None
        self.app_Cdp.return_value = open_cdp
        self.targets.side_effect = None
        self.targets.return_value = [uc_tab]
        with patch.object(jlc_app.time, 'monotonic', side_effect=[0.0, 1.0, 26.0]), patch.object(jlc_app.time, 'sleep'):
            with self.assertRaisesRegex(JlcError, 'manually'):
                rfq.open_page('request_quote')

    def test_expanded_selector_resolves_unique_exact_match(self):
        self.cdp.lookup = 'expanded'
        self.cdp.resolved_mpn = 'CL05B104KO5NNNC'
        wanted = [{'code': 'C1525', 'quantity': 25, 'target_price': '0.002', 'lead_days': 7}]
        plan = rfq.preview(wanted)
        result = rfq.apply_draft(wanted, plan['digest'])
        self.assertEqual(result['status'], 'applied', result)
        self.assertFalse(result['submitted'])
        self.assertEqual(self.cdp.rows[0], row('C1525', 'CL05B104KO5NNNC', '25', '0.002', '7'))
        self.assertEqual(self.cdp.edits, [
            ('mpn', 0, 'C1525'),
            ('select_expanded', 0, 'C1525'),
            ('quantity', 0, '25'),
            ('target_price', 0, '0.002'),
            ('lead_days', 0, '7'),
        ])

    def test_expanded_selector_ambiguous_or_preexisting_fails_closed(self):
        # Pre-existing expanded selector blocks read and preview.
        self.cdp.expanded_open = True
        with self.assertRaisesRegex(JlcError, 'open expanded selector'):
            rfq.read()
        with self.assertRaisesRegex(JlcError, 'open expanded selector'):
            rfq.preview([part('C1525')])

        # Ambiguous expanded selector during lookup stops cleanly without submitting.
        self.cdp.__init__()
        self.cdp.lookup = 'expanded'
        self.cdp.expanded_error = 'RFQ lookup for C1525 in row 1 had 0 exact matches in selector; resolve it manually'
        wanted = [part('C1525', 25)]
        plan = rfq.preview(wanted)
        report = rfq.apply_draft(wanted, plan['digest'])
        self.assertEqual(report['status'], 'stopped')
        self.assertEqual(report['stopped_at']['phase'], 'part lookup')
        self.assertIn('0 exact matches', report['error'])
        self.assertFalse(report['submitted'])
        self.assertEqual(self.cdp.edits, [('mpn', 0, 'C1525'), ('select_expanded', 0, 'C1525')])

    def test_slow_part_lookup_outlasts_the_tight_edit_deadline(self):
        # E2E 2026-12-13: a ~168-row batch stopped nondeterministically (rows 3/116/136) in the
        # "part lookup" phase; the named row resolved right after the tool gave up on it. The
        # site's part search answers some lookups seconds past 10 s, so the lookup phase needs
        # a far longer deadline than the local DOM edits.
        self.cdp.lookup_pumps = 48  # the pending lookup resolves after ~12 s of wait ticks
        wanted = [part()]
        plan = rfq.preview(wanted)
        with patch.object(rfq.time, 'monotonic', side_effect=itertools.count(0, 0.25)):
            result = rfq.apply_draft(wanted, plan['digest'])
        self.assertEqual(result['status'], 'applied', result)
        self.assertEqual(result['verified'], plan['steps'])
        self.assertEqual(self.cdp.rows[0], row('C123', 'C123', '42', '', ''))
        self.assertFalse(result['submitted'])

    def test_unresolved_part_lookup_stops_with_the_same_timeout_error(self):
        # The longer deadline is still a deadline: a lookup the site never answers stops with
        # the same phase and error shape the tool always reported.
        self.cdp.lookup_pumps = 10 ** 9
        wanted = [part()]
        plan = rfq.preview(wanted)
        with patch.object(rfq.time, 'monotonic', side_effect=itertools.count(0, 0.25)):
            report = rfq.apply_draft(wanted, plan['digest'])
        self.assertEqual(report['status'], 'stopped')
        self.assertIn('RFQ timed out waiting for exact code C123 and its quantity input in row 1',
                      report['error'])
        self.assertEqual(report['stopped_at']['phase'], 'part lookup')
        self.assertEqual(report['verified'], [])
        self.assertFalse(report['submitted'])

    def test_late_site_quantity_fill_is_swept_back_to_the_draft(self):
        # E2E 2026-12-13: rows whose part lookup finished asynchronously after the verified
        # quantity edit landed with the site's default quantity 1, while apply still reported
        # applied. The final sweep must re-assert the approved quantity before any success.
        self.cdp.late_fill = (0, '1', False)
        wanted = [part()]
        plan = rfq.preview(wanted)
        result = rfq.apply_draft(wanted, plan['digest'])
        self.assertEqual(result['status'], 'applied', result)
        self.assertEqual(result['verified'], plan['steps'])
        self.assertEqual(self.cdp.rows[0], row('C123', 'C123', '42', '', ''))
        self.assertFalse(result['submitted'])
        self.assertEqual(self.cdp.edits, [('mpn', 0, 'C123'), ('quantity', 0, '42'),
                                          ('quantity', 0, '42')])

    def test_unhealed_quantity_drift_stops_instead_of_declaring_applied(self):
        # The minimum guarantee: applied/verified may never be declared while a row's
        # quantity differs from the approved draft, so a drift the sweep cannot heal stops
        # with the exact row, field and expected value instead of a false success.
        self.cdp.late_fill = (0, '1', True)
        wanted = [part()]
        plan = rfq.preview(wanted)
        with patch.object(rfq.time, 'monotonic', side_effect=itertools.count(0, 0.25)):
            report = rfq.apply_draft(wanted, plan['digest'])
        self.assertEqual(report['status'], 'stopped')
        self.assertEqual(report['verified'], plan['steps'])
        self.assertIn("row 1 (C123) shows quantity '1', expected '42'", report['error'])
        self.assertEqual(report['stopped_at']['phase'], 'final sweep')
        self.assertFalse(report['submitted'])
        self.assertEqual(self.cdp.rows[0]['quantity'], '1')

    def test_late_fill_outside_the_draft_stops_instead_of_being_masked(self):
        # The sweep may only re-assert rows the approved draft owns: a late fill hitting a
        # row outside the steps is unexpected drift and stops with the same guard the old
        # final readback had, instead of silently accepting the site's default quantity.
        self.cdp.rows = [row('C123', 'OEM123', '42', '', ''), row()]
        self.cdp.late_fill = (0, '1', False)
        delta = [part('C124', 7)]
        owned = [dict(row=1, code='C123')]
        plan = rfq.preview(delta, owned)
        report = rfq.apply_draft(delta, plan['digest'], owned)
        self.assertEqual(report['status'], 'stopped')
        self.assertIn('changed after the last verified edit', report['error'])
        self.assertEqual(report['stopped_at']['phase'], 'final sweep')
        self.assertFalse(report['submitted'])
        self.assertEqual(rfq.read()['rows'][0]['quantity'], '1')

    def test_draft_wait_keeps_tight_default_deadline(self):
        # Only the part-lookup phase is loosened; every other wait stays on the 10 s deadline.
        draft = rfq.Draft(self.tab, cast(rfq.Cdp, self.cdp))
        with patch.object(rfq.time, 'monotonic', side_effect=itertools.count(0, 0.25)):
            with self.assertRaisesRegex(JlcError, 'timed out waiting for nothing'):
                draft.wait(lambda: None, 'nothing')

    @unittest.skipUnless(importlib.util.find_spec('mcp'), 'needs the mcp extra')
    def test_mcp_registration_annotations(self):
        from jlc_agent.mcp_server import server

        tools = {tool.name: tool for tool in asyncio.run(server.list_tools()) if tool.name.startswith('jlc_rfq_')}
        self.assertEqual(set(tools), {
            'jlc_rfq_order_guide',
            'jlc_rfq_read',
            'jlc_rfq_preview',
            'jlc_rfq_apply_draft',
            'jlc_rfq_history',
        })
        annotations = {name: tool.model_dump(by_alias=True)['annotations'] for name, tool in tools.items()}
        for name in ('jlc_rfq_order_guide', 'jlc_rfq_read', 'jlc_rfq_preview', 'jlc_rfq_history'):
            self.assertIs(annotations[name]['readOnlyHint'], True)
            self.assertIs(annotations[name]['openWorldHint'], True)
        self.assertEqual(set(tools['jlc_rfq_order_guide'].model_dump(by_alias=True)['inputSchema']['required']),
                         {'items'})
        self.assertEqual(set(tools['jlc_rfq_preview'].model_dump(by_alias=True)['inputSchema'].get('required', [])),
                         set())
        self.assertEqual(set(tools['jlc_rfq_apply_draft'].model_dump(by_alias=True)['inputSchema'].get('required', [])),
                         set())
        self.assertIs(annotations['jlc_rfq_apply_draft']['readOnlyHint'], False)
        self.assertIs(annotations['jlc_rfq_apply_draft']['destructiveHint'], False)
        self.assertIs(annotations['jlc_rfq_apply_draft']['openWorldHint'], True)
