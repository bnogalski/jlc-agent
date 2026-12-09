"""Read public JLC Order Guide values in an explicitly opened component-search tab."""

from contextlib import contextmanager
import datetime
import json
import re
import time
from urllib.parse import urlencode, urlsplit

from .app import Cdp, JlcError, devtools_up, targets
from .rfq import CODE

URL = 'https://jlcpcb.com/parts/componentSearch'
_SIDES = ('Single-Sided', 'Double-Sided')
MAX_ITEMS = 5
_ITEM_FIELDS = frozenset(('code', 'mpn', 'boards', 'per_board', 'side'))

# Check the search URL in the same evaluation as every UI action. Only the exact
# row's calculator and the verified calculator's controls can be clicked.
_GUIDE = r'''(url, code, side, boards, perBoard, action) => {
  if (location.href !== url) return {error: 'component-search URL changed'};
  const visible = e => e.getClientRects().length && getComputedStyle(e).visibility === 'visible';
  const text = e => (e.innerText || '').trim().replace(/\s+/g, ' ');
  const live = (root, selector) => [...root.querySelectorAll(selector)].filter(visible);
  const dialogs = live(document, '.parts-calculator-dialog');
  const headers = ['Assembly Side', 'PCBA Qty', 'Part Qty per PCB', 'Attrition Qty',
                   'Min. assembly Qty', 'Rec. Order Qty'];
  const numeric = /^(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)$/;

  if (action === 'open') {
    if (dialogs.length) return {error: 'a calculator was already open'};
    const rows = live(document, 'tr').filter(r => text(r).split(' ').includes(code));
    if (rows.length > 1) return {error: 'ambiguous exact-code rows'};
    if (rows.length === 1) {
      const icons = live(rows[0], 'i.icon-calculate');
      if (icons.length > 1) return {error: 'ambiguous exact-code calculator controls'};
      if (icons.length === 1) { icons[0].click(); return {opened: true}; }
      return null;
    }
    // These are signs that a results view rendered, not proof of catalogue absence.
    const empty = live(document, '.el-table__empty-text').some(e =>
      /^(?:No Data|No Results(?: Found)?)\.?$/i.test(text(e)));
    return empty || live(document, 'tr i.icon-calculate').length ? {missing: true} : null;
  }
  if (!dialogs.length) return null;
  if (dialogs.length !== 1) return {error: 'ambiguous visible calculators'};
  const dialog = dialogs[0];
  const title = code + ' Order Guide';
  if (!live(dialog, '*').some(e => text(e) === title)) {
    return {error: 'visible Order Guide title does not match the exact part code'};
  }
  const inputs = live(dialog, 'input');
  if (inputs.length !== 3) return null;
  const select = inputs[0].closest('.el-select');
  if (!select || !dialog.contains(select)) return {error: 'unexpected Assembly Side control'};
  if (action === 'side_open') {
    if (inputs[0].value === side) return {selected: true};
    if (live(document, '.el-select-dropdown__item').length) {
      return {error: 'a dropdown was already visible before selecting Assembly Side'};
    }
    select.click();
    return {opened: true};
  }
  if (action === 'side_choose') {
    if (inputs[0].value === side) return {selected: true};
    const options = live(document, '.el-select-dropdown__item').filter(e => text(e) === side);
    if (options.length !== 1) return null;
    options[0].click();
    return {selected: true};
  }
  if (inputs[0].value !== side) return null;
  if (action === 'fill') {
    const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    for (const [i, value] of [[1, boards], [2, perBoard]]) {
      set.call(inputs[i], value);
      inputs[i].dispatchEvent(new Event('input', {bubbles: true}));
      inputs[i].dispatchEvent(new Event('change', {bubbles: true}));
    }
    return {filled: true};
  }
  if (inputs[1].value !== boards || inputs[2].value !== perBoard) return null;
  if (action === 'calculate') {
    const buttons = live(dialog, 'button').filter(e => text(e) === 'Calculate' && !e.disabled);
    if (buttons.length !== 1) return null;
    buttons[0].click();
    return {calculated: true};
  }
  if (action === 'read') {
    const rows = live(dialog, 'tr').map(r => [...r.cells]);
    if (rows.length !== 2) return null;
    const [heading, body] = rows;
    // The public calculator has a blank action heading after the six data columns.
    if (heading.length !== headers.length + 1 || body.length !== headers.length ||
        text(heading[headers.length]) !== '' || !body.every(visible) ||
        !headers.every((name, i) => visible(heading[i]) && text(heading[i]) === name)) return null;
    // The first three body cells display inputs, not text. Bind the already
    // verified values to their labelled columns by DOM node identity.
    if (!inputs.every((input, i) => {
      const nested = live(body[i], 'input');
      return nested.length === 1 && nested[0] === input;
    })) return null;
    const results = body.slice(3).map(text);
    // During the calculation the recommendation can temporarily display '/'.
    if (!numeric.test(results[2]) || !results.slice(0, 2).every(v => v === '/' || numeric.test(v))) return null;
    return {cells: results};
  }
  return {error: 'unexpected Order Guide action'};
}'''


def _public_search(url):
    try:
        parsed = urlsplit(url)
    except (TypeError, ValueError):
        return False
    return (parsed.scheme, parsed.netloc, parsed.path, parsed.fragment) == (
        'https', 'jlcpcb.com', '/parts/componentSearch', '') and (
        url == URL or url.startswith(URL + '?'))


def _tab():
    matches = [t for t in targets() if t.get('type') in ('page', 'webview')
               and _public_search(t.get('url', ''))]
    if len(matches) != 1 or not all(matches[0].get(key) for key in ('id', 'webSocketDebuggerUrl')):
        raise JlcError(f'Open exactly one dedicated {URL} tab in JLCONE before reading Order Guide.')
    return matches[0]


def _wait(poll, seconds):
    deadline = time.monotonic() + seconds
    while (remaining := deadline - time.monotonic()) > 0:
        if value := poll(remaining):
            return value
        time.sleep(min(0.2, max(0, deadline - time.monotonic())))
    return None


def _count(value):
    if value == '/':
        return None
    if not isinstance(value, str) or not re.fullmatch(r'(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)', value):
        raise JlcError('Order Guide returned an invalid displayed count.')
    return int(value.replace(',', ''))


class _Collector:
    def __init__(self, cdp, tab):
        self._cdp = cdp
        self._identity = (tab['id'], tab['webSocketDebuggerUrl'])
        self._url = tab['url']

    def _check_tab(self):
        tab = _tab()
        if (tab['id'], tab['webSocketDebuggerUrl']) != self._identity:
            raise JlcError('Dedicated Order Guide tab identity changed.')
        if tab['url'] != self._url or self._cdp.evaluate('location.href', timeout=4) != self._url:
            raise JlcError('Dedicated Order Guide tab URL changed.')

    def _navigate(self, url):
        self._check_tab()
        result = self._cdp.send('Page.navigate', {'url': url}, timeout=8)
        if result.get('errorText') or result.get('isDownload') or not result.get('frameId'):
            raise JlcError('Could not navigate the dedicated Order Guide tab to its public search.')
        # Same-document navigation has no loaderId. Otherwise require a committed
        # navigation, even if a repeated lookup has the exact same destination URL.
        loader = result.get('loaderId')

        def committed(left):
            frame = self._cdp.send('Page.getFrameTree', timeout=min(left, 4))['frameTree']['frame']
            if frame.get('id') != result['frameId']:
                raise JlcError('Dedicated Order Guide main frame changed.')
            return frame.get('url') == url and (not loader or frame.get('loaderId') == loader)

        if not _wait(committed, 8):
            raise JlcError('Public Order Guide search URL did not commit before timeout.')
        self._url = url

    def read(self, code: str, mpn: str, boards: int, per_board: int, side: str) -> dict:
        """Return displayed counts; raise on unverified UI or transport failures.

        The caller must supply a reconciled code/MPN pair: only the code has a
        proven exact row/title check. MPN is a search term and input provenance.
        """
        if not isinstance(code, str) or not re.fullmatch(r'C[0-9]+', code):
            raise ValueError('code must be an exact JLC C-code')
        if not isinstance(mpn, str) or not mpn.strip():
            raise ValueError('mpn must be a nonempty string')
        if any(type(q) is not int or q <= 0 for q in (boards, per_board)):
            raise ValueError('boards and per_board must be positive integers')
        if side not in _SIDES:
            raise ValueError('side must be Single-Sided or Double-Sided')

        provenance = dict(code=code, mpn=mpn, boards=boards, per_board=per_board, side=side)
        uncertain = False
        for query in dict.fromkeys((mpn, code)):
            url = URL + '?' + urlencode({'searchTxt': query})
            self._navigate(url)

            def act(action, left):
                args = json.dumps([url, code, side, str(boards), str(per_board), action])
                result = self._cdp.evaluate(f'({_GUIDE})(...{args})', timeout=min(left, 4))
                if result and result.get('error'):
                    raise JlcError(result['error'])
                return result

            # A rendered search can populate incrementally. Give the exact row
            # the full window instead of falling back on the first nonmatch.
            rendered = False

            def open_exact(left):
                nonlocal rendered
                state = act('open', left)
                rendered = bool(state and state.get('missing'))
                return state and state.get('opened')

            if not _wait(open_exact, 8):
                uncertain |= not rendered
                continue

            def require(action, seconds=5):
                result = _wait(lambda left: act(action, left), seconds)
                if result is None:
                    raise JlcError(f'Order Guide {action} could not be verified for {code} before timeout.')
                return result

            if require('side_open').get('opened'):
                require('side_choose')
            require('fill')
            require('calculate')
            cells = require('read', 8).get('cells')
            if not isinstance(cells, list) or len(cells) != 3:
                raise JlcError('Order Guide did not return exactly three displayed result cells.')
            attrition, minimum, recommendation = map(_count, cells)
            if recommendation is None:
                raise JlcError('Order Guide did not return a numeric displayed recommendation.')
            return dict(**provenance, status='partial' if None in (attrition, minimum) else 'observed',
                        attrition=attrition, min_assembly=minimum,
                        displayed_recommendation=recommendation, url=url)
        if uncertain:
            raise JlcError(f'Public search results or exact Order Guide control could not be verified for {code}.')
        return dict(**provenance, status='not_found', attrition=None, min_assembly=None,
                    displayed_recommendation=None, url=url)


@contextmanager
def order_guide():
    """Attach to one existing dedicated public search tab; disconnect without closing it."""
    if not devtools_up():
        raise JlcError('Order Guide requires an already-running JLCONE DevTools session.')
    tab = _tab()
    with Cdp(tab['webSocketDebuggerUrl']) as cdp:
        collector = _Collector(cdp, tab)
        collector._check_tab()
        yield collector


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _validate_item(item: dict) -> tuple[str, str, int, int, str]:
    if not isinstance(item, dict) or set(item) != _ITEM_FIELDS:
        raise JlcError('Each Order Guide item must have exact keys {code, mpn, boards, per_board, side}.')
    code, mpn = item['code'], item['mpn']
    boards, per_board, side = item['boards'], item['per_board'], item['side']
    if not isinstance(code, str) or not CODE.fullmatch(code):
        raise JlcError('Order Guide code must be an exact uppercase C-code.')
    if not isinstance(mpn, str) or not mpn.strip():
        raise JlcError(f'{code}: Order Guide mpn must be a nonblank string.')
    if type(boards) is not int or boards <= 0 or type(per_board) is not int or per_board <= 0:
        raise JlcError(f'{code}: Order Guide boards and per_board must be positive integers.')
    if not isinstance(side, str) or side not in _SIDES:
        raise JlcError(f"{code}: Order Guide side must be 'Single-Sided' or 'Double-Sided'.")
    return code, mpn, boards, per_board, side


def read_order_guide(items: list[dict]) -> dict:
    """Read 1 to 5 Order Guide items sequentially in one dedicated component-search tab."""
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        raise JlcError(f'Order Guide requires a list of 1 to {MAX_ITEMS} items.')
    validated = [_validate_item(item) for item in items]
    with order_guide() as collector:
        observed = [collector.read(code, mpn, boards, per_board, side)
                    for code, mpn, boards, per_board, side in validated]
    return {'observed_at_utc': _utc_now(), 'items': observed}
