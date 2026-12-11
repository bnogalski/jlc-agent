import json
import shutil
import subprocess
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from jlc_agent import app as jlc_app, rfq_attrition as guide
from jlc_agent.app import JlcError


ARGS = ('C123', 'OEM + A/1', 37, 8, 'Double-Sided')


class Transport:
    def __init__(self):
        self.url = guide.URL + '?existing=1'
        self.loader = 'before'
        self.previous = None
        self.actions = []
        self.queries = []
        self.exact: str | None = 'C123'
        self.miss: dict | None = {'missing': True}
        self.cells = ['1,234', '/', '296']
        self.fail = None
        self.closed = False
        self.tab = dict(type='page', id='one', webSocketDebuggerUrl='fixture')

    def targets(self):
        return [dict(self.tab, url=self.url), dict(self.tab, url='https://jlcpcb.com/parts/request-quote')]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True

    def send(self, method, params=None, *, timeout):
        assert 0 < timeout <= 8
        if method == 'Page.navigate':
            assert params is not None
            self.previous = self.url, self.loader
            self.url = params['url']
            query, = parse_qs(urlsplit(self.url).query)['searchTxt']
            assert self.url.startswith(guide.URL + '?searchTxt=')
            self.queries.append(query)
            self.loader = str(len(self.queries))
            return dict(frameId='frame', loaderId=self.loader)
        assert method == 'Page.getFrameTree'
        url, loader = self.previous or (self.url, self.loader)
        self.previous = None
        return dict(frameTree={'frame': dict(id='frame', url=url, loaderId=loader)})

    def evaluate(self, expression, *, timeout):
        assert 0 < timeout <= 4
        if expression == 'location.href':
            return self.url
        assert self.previous is None
        script, args = expression.rsplit('(...', 1)
        assert script == '(' + guide._GUIDE + ')'
        url, code, side, boards, qty, action = json.loads(args[:-1])
        assert (url, code, side, boards, qty) == (self.url, 'C123', 'Double-Sided', '37', '8')
        self.actions.append(action)
        if self.fail and action == self.fail[0]:
            result = self.fail[1]
            if isinstance(result, Exception):
                raise result
            return result
        if action == 'open' and self.queries[-1] != self.exact:
            return self.miss
        return {'open': {'opened': True}, 'side_open': {'opened': True}, 'side_choose': {'selected': True},
                'fill': {'filled': True}, 'calculate': {'calculated': True}, 'read': {'cells': self.cells}}[action]


class TestCollector(unittest.TestCase):
    def setUp(self):
        self.transport = Transport()
        self.devtools = self.start_patch('devtools_up', return_value=True, target=jlc_app)
        self.tabs = self.start_patch('targets', side_effect=self.transport.targets, target=jlc_app)
        self.cdp = self.start_patch('Cdp', return_value=self.transport)
        self.start_patch('_wait', side_effect=lambda poll, seconds: poll(seconds) or poll(seconds))

    def start_patch(self, name, target=None, **kwargs):
        stub = patch.object(target or guide, name, **kwargs)
        self.addCleanup(stub.stop)
        return stub.start()

    def collect(self):
        with guide.order_guide() as collector:
            return collector.read(*ARGS)

    def test_fallback_double_sided_partial_and_repeat(self):
        with guide.order_guide() as collector:
            partial = collector.read(*ARGS)
            self.transport.cells[1] = '0'
            self.transport.exact = ARGS[1]
            observed = collector.read(*ARGS)
            # The same URL can be searched repeatedly; this must wait for the new loader.
            self.assertEqual(collector.read(*ARGS), observed)
        self.assertEqual(partial, dict(code='C123', mpn=ARGS[1], boards=37, per_board=8, side=ARGS[4],
                                       status='partial', attrition=1234, min_assembly=None,
                                       displayed_recommendation=296, url=guide.URL + '?searchTxt=C123'))
        self.assertEqual(observed['status'], 'observed')
        self.assertEqual(observed['min_assembly'], 0)
        self.assertEqual(self.transport.queries, [ARGS[1], 'C123', ARGS[1], ARGS[1]])
        self.assertIn('side_choose', self.transport.actions)
        self.assertTrue(self.transport.closed)
        self.cdp.assert_called_once_with('fixture')

    def test_not_found_requires_rendered_results(self):
        self.transport.exact = None
        result = self.collect()
        self.assertEqual(result, dict(code='C123', mpn=ARGS[1], boards=37, per_board=8, side=ARGS[4],
                                      status='not_found', attrition=None, min_assembly=None,
                                      displayed_recommendation=None, url=guide.URL + '?searchTxt=C123'))
        self.transport.miss = None
        with self.assertRaisesRegex(JlcError, 'could not be verified'):
            self.collect()

    def test_wrong_tab_no_attachment(self):
        correct = self.transport.targets()[0]
        for url in (guide.URL + '/', guide.URL + '#x', guide.URL.replace('https:', 'http:'),
                    guide.URL.replace('jlcpcb.com', 'jlcpcb.com.evil'),
                    guide.URL.replace('jlcpcb.com', 'name@jlcpcb.com'),
                    guide.URL.replace('componentSearch', 'request-quote')):
            self.tabs.side_effect = None
            self.tabs.return_value = [dict(correct, url=url)]
            with self.subTest(url=url), self.assertRaisesRegex(JlcError, 'exactly one'):
                self.collect()
        self.tabs.return_value = [correct, dict(correct, id='two')]
        with self.assertRaisesRegex(JlcError, 'exactly one'):
            self.collect()
        self.devtools.return_value = False
        with self.assertRaisesRegex(JlcError, 'already-running'):
            self.collect()
        self.cdp.assert_not_called()

    def test_identity_change_stops_before_navigation(self):
        with guide.order_guide() as collector:
            self.transport.tab['id'] = 'replacement'
            with self.assertRaisesRegex(JlcError, 'identity changed'):
                collector.read(*ARGS)
        self.assertFalse(self.transport.queries)

    def test_read_timeout_transport_and_invalid_display_are_not_not_found(self):
        for bad, error in ((None, 'read could not be verified'), (JlcError('disconnected'), 'disconnected'),
                           ({'cells': ['12,34', '/', '4']}, 'invalid displayed count')):
            self.transport.fail = 'read', bad
            with self.subTest(bad=bad), self.assertRaisesRegex(JlcError, error):
                self.collect()

    def test_input_validation_before_navigation(self):
        with guide.order_guide() as collector:
            for i, wrong in enumerate((' C123', ' ', True, 0, 'Top')):
                args = list(ARGS)
                args[i] = wrong
                with self.subTest(index=i), self.assertRaises(ValueError):
                    collector.read(*args)
        self.assertFalse(self.transport.queries)

    def test_read_order_guide_batch_shape_and_single_context(self):
        item = {'code': 'C123', 'mpn': ARGS[1], 'boards': 37, 'per_board': 8, 'side': 'Double-Sided'}
        self.transport.cells = ['10', '5', '306']
        result = guide.read_order_guide([item, item])
        self.assertEqual(set(result), {'observed_at_utc', 'items'})
        self.assertRegex(result['observed_at_utc'], r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$')
        self.assertEqual(len(result['items']), 2)
        expected_record = {
            'code': 'C123',
            'mpn': ARGS[1],
            'boards': 37,
            'per_board': 8,
            'side': 'Double-Sided',
            'status': 'observed',
            'attrition': 10,
            'min_assembly': 5,
            'displayed_recommendation': 306,
            'url': guide.URL + '?searchTxt=C123',
        }
        self.assertEqual(result['items'], [expected_record, expected_record])
        self.cdp.assert_called_once_with('fixture')
        self.assertTrue(self.transport.closed)

    def test_read_order_guide_validation_rejects_before_connecting(self):
        valid = {'code': 'C123', 'mpn': 'OPN', 'boards': 10, 'per_board': 2, 'side': 'Single-Sided'}
        bad_batches = [
            [],
            'not-a-list',
            [valid] * 6,
            [{**valid, 'extra': 1}],
            [{k: v for k, v in valid.items() if k != 'side'}],
            [{**valid, 'code': 'c123'}],
            [{**valid, 'code': 'C' + '1' * 52}],
            [{**valid, 'mpn': '   '}],
            [{**valid, 'boards': 0}],
            [{**valid, 'boards': True}],
            [{**valid, 'per_board': -2}],
            [{**valid, 'side': 'Top'}],
        ]
        for batch in bad_batches:
            with self.subTest(batch=batch), self.assertRaises(JlcError):
                guide.read_order_guide(batch)  # type: ignore[arg-type]
        self.cdp.assert_not_called()


# Exercise the real injected script in a local DOM fixture without starting Chrome.
_DOM = r'''
const assert = require('node:assert/strict');
const location = {href: 'https://jlcpcb.com/parts/componentSearch?searchTxt=fixture'};
const getComputedStyle = e => ({visibility: e.hidden ? 'hidden' : 'visible'});
const Event = class { constructor(type) { this.type = type; } };
const element = (innerText = '', children = {}) => ({innerText,
  querySelectorAll: s => children[s] || [], getClientRects: () => [true]});
const clicks = [];
const click = (e, label, effect = () => {}) => {
  e.click = () => { clicks.push(label); effect(); };
  return e;
};
class HTMLInputElement {
  get value() { return this._value; }
  set value(v) { this._value = v; }
  getClientRects() { return [true]; }
  dispatchEvent(event) { clicks.push(event.type); }
  closest(selector) { return selector === '.el-select' ? select : null; }
}
const [side, boards, qty] = Array.from({length: 3}, () => new HTMLInputElement());
side.value = 'Single-Sided';
let options = [];
const select = click(element(), 'side', () => { options = [option]; });
const option = click(element('Double-Sided'), 'option', () => { side.value = 'Double-Sided'; options = []; });
const title = element('C123 Order Guide');
const header = ['Assembly Side', 'PCBA Qty', 'Part Qty per PCB', 'Attrition Qty', 'Min. assembly Qty', 'Rec. Order Qty', ''];
const row = labels => Object.assign(element(), {cells: labels.map(s => element(s))});
const result = row(['', '', '', '/', '0', '/']);
const inputCell = input => element('', {input: [input]});
result.cells.splice(0, 3, ...[side, boards, qty].map(inputCell));
const calculate = click(element('Calculate'), 'calculate');
const forbidden = click(element('Add to My Part Lib'), 'FORBIDDEN');
const dialog = Object.assign(element('', {'*': [title], input: [side, boards, qty],
  button: [forbidden, calculate], tr: [row(header), result]}), {contains: e => e === select});
const hidden = Object.assign(element(), {hidden: true});
let dialogs = [hidden];
const exact = click(element(), 'exact', () => { dialogs = [hidden, dialog]; });
const similar = click(element(), 'FORBIDDEN');
const document = {querySelectorAll: s => ({'.parts-calculator-dialog': dialogs,
  tr: [element('C1234 OEM', {'i.icon-calculate': [similar]}), element('C123 OEM', {'i.icon-calculate': [exact]})],
  '.el-select-dropdown__item': options})[s] || []};
function exercise(script) {
  const act = (name, url = location.href) => script(url, 'C123', 'Double-Sided', '1037', '8', name);
  assert.match(act('open', 'https://jlcpcb.com/parts/request-quote').error, /URL changed/);
  assert.deepEqual(act('open'), {opened: true});
  title.innerText = 'C123 Order Guide Extra';
  assert.match(act('side_open').error, /title does not match/);
  title.innerText = 'C123 Order Guide';
  assert.deepEqual(act('side_open'), {opened: true});
  assert.deepEqual(act('side_choose'), {selected: true});
  assert.deepEqual(act('fill'), {filled: true});
  assert.deepEqual(act('calculate'), {calculated: true});
  assert.equal(act('read'), null); // Recommendation has not finished calculating.
  result.cells[5].innerText = '8,296';
  assert.deepEqual(act('read'), {cells: ['/', '0', '8,296']});
  side.value = 'Single-Sided';
  assert.equal(act('read'), null);
  side.value = 'Double-Sided';
  [result.cells[1], result.cells[2]] = [result.cells[2], result.cells[1]];
  assert.equal(act('read'), null);
  [result.cells[1], result.cells[2]] = [result.cells[2], result.cells[1]];
  boards.value = '1038';
  assert.equal(act('read'), null);
  assert.deepEqual(clicks, ['exact','side','option','input','change','input','change','calculate']);
}
'''


@unittest.skipUnless(shutil.which('node'), 'needs Node for the local DOM fixture')
class TestGuideScript(unittest.TestCase):
    def test_calculator_dom(self):
        result = subprocess.run(['node', '-'], input=_DOM + '\nexercise(' + guide._GUIDE + ');',
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
