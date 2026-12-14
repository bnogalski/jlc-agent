"""Inspect and fill the open Parts Request Quote form, without submitting it."""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation

from .app import Cdp, JlcError, SITE, Session, devtools_up, find_tabs, open_tab

URL = SITE + "/parts/request-quote"
ORDER_GUIDE_URL = SITE + "/parts/componentSearch"
BOM_TOOL_URL = SITE + "/parts/bom-tool"
PAGE_SHORTCUTS = {
    "order_guide": ORDER_GUIDE_URL,
    "request_quote": URL,
    "bom_tool": BOM_TOOL_URL,
}
CODE = re.compile(r"C[0-9]{1,51}")
_PRICE = re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]{1,6})?")
FIELDS = ("code", "mpn", "quantity", "target_price", "lead_days")
_PART_REQUIRED = frozenset(("code", "quantity"))
_PART_ALLOWED = frozenset(("code", "quantity", "target_price", "lead_days"))
MAX_ROWS = 200
MAX_QUANTITY = 9_999_999
MAX_TARGET_PRICE = Decimal("1000000")
MAX_LEAD_DAYS = 365
# The site's part search answers one row's lookup well after 10 s on a large batch (seen
# nondeterministically on ~168-row applies), and the row usually resolves moments after a
# premature stop, so the lookup phase waits far longer than the local DOM edits.
LOOKUP_TIMEOUT = 45.0
# A row's asynchronous part lookup can finish after its quantity edit was already verified,
# and the site's fill rewrites the row, resetting the quantity input to the site default of 1
# (E2E 2026-12-13: five rows of a ~168-row apply ended at quantity 1 with status applied).
# Before declaring applied, the final sweep re-asserts the approved values until a stable
# readback matches the draft, using the same generous deadline class as the lookup phase.
SWEEP_TIMEOUT = 45.0
# E2E 2026-12-14: after a long JLCONE uptime (the RFQ page open overnight) the form's own JS
# can freeze -- the page renders normally, the typed code lands in the row, but the site's part
# lookup never reacts, and a Page.reload of the request-quote tab revives it (the same code then
# applies at once). When the part-lookup wait times out, apply_draft attempts exactly one such
# reload, waits for the form to read back (the readiness contract open_page applies to
# 'request_quote'), replans the approved payload against the reloaded state, and continues.
SELF_HEAL_RENDER_TIMEOUT = 25.0

# Keep the observation and the precondition for a DOM edit in the same JS turn.
# No persistent helpers, navigation, generic button names, or network calls.
FORM = r"""((url, action, expected, row, value) => {
  const fail = error => ({error});
  if (location.href !== url) return fail('RFQ page URL changed');
  const visible = el => el.getClientRects().length > 0 &&
    getComputedStyle(el).visibility === 'visible';
  const all = (root, selector) => [...root.querySelectorAll(selector)].filter(visible);
  const buttons = label => all(document, 'button').filter(el => el.innerText.trim() === label);
  const add = buttons('+ Add Part');
  if (add.length !== 1 || buttons('Submit Quote').length !== 1)
    return fail('Unsupported RFQ layout: expected one + Add Part and one Submit Quote');
  // The support chat has a visible tooltip even with no RFQ selector open.
  const otherBlocked = all(document, '.el-dialog__wrapper, .el-message-box__wrapper, .el-select-dropdown, ' +
    '.el-autocomplete-suggestion, .el-popper:not(.chat-icon-popover[role="tooltip"]), ' +
    '[role="listbox"], [aria-expanded="true"][role="combobox"]');
  if (otherBlocked.length) return fail('RFQ has an open selector or dialog; resolve it manually');
  const expanded = all(document, 'td.el-table__expanded-cell');
  const focused = document.activeElement;
  const off = el => !el || el.matches(':disabled, [readonly], [aria-disabled="true"], .is-disabled');
  if (action === 'select_expanded') {
    if (expected.document !== performance.timeOrigin)
      return fail('RFQ changed before the next edit');
    if (expanded.length !== 1)
      return fail('RFQ expanded selector is missing or ambiguous; resolve it manually');
    const exp = expanded[0];
    const expTr = exp.closest('tr');
    const mainRows = all(document, 'tr.el-table__row').filter(tr => !tr.closest('td.el-table__expanded-cell'));
    if (new Set(mainRows.map(tr => tr.closest('table'))).size !== 1 ||
        mainRows.length !== expected.rows.length ||
        !mainRows[row] || mainRows[row].nextElementSibling !== expTr)
      return fail(`Expanded selector does not match RFQ row ${row + 1}; resolve it manually`);
    const innerTables = all(exp, '.el-table');
    if (innerTables.length !== 1)
      return fail(`Unsupported expanded selector in RFQ row ${row + 1}`);
    const data = innerTables[0].__vue__?.data;
    if (!Array.isArray(data) || !data.length)
      return {pending: true};
    const matches = [];
    for (let k = 0; k < data.length; k++) {
      if (data[k]?.componentCode === value) matches.push(k);
    }
    if (matches.length !== 1)
      return fail(`RFQ lookup for ${value} in row ${row + 1} had ${matches.length} exact matches in selector; resolve it manually`);
    const fixedBtns = all(exp, '.el-table__fixed-right button.search-select-btn')
      .filter(b => b.innerText.trim() === 'Select');
    const selectBtns = fixedBtns.length ? fixedBtns :
      all(exp, 'button.search-select-btn').filter(b => b.innerText.trim() === 'Select');
    if (!selectBtns.length) return {pending: true};
    if (selectBtns.length !== data.length)
      return fail(`Expanded selector buttons (${selectBtns.length}) did not match candidates (${data.length}) in row ${row + 1}`);
    const btn = selectBtns[matches[0]];
    if (off(btn) || focused?.matches('input, textarea, select, [contenteditable]'))
      return fail(`Cannot select ${value} in RFQ row ${row + 1}: button disabled or input focused`);
    btn.click();
    return {selected: true};
  }
  if (expanded.length) return fail('RFQ has an open expanded selector; resolve it manually');
  const trs = all(document, 'tr.el-table__row');
  if (new Set(trs.map(tr => tr.closest('table'))).size > 1)
    return fail('Unsupported RFQ layout: multiple visible row tables');
  const controls = [];
  const rows = [];
  for (const [i, tr] of trs.entries()) {
    const cells = tr.cells;
    const mpn = all(tr, 'input[maxlength="52"]');
    if (cells.length < 9 || mpn.length !== 1 || !['text', 'search'].includes(mpn[0].type))
      return fail(`Unsupported RFQ layout in row ${i + 1}: expected cells and one MPN input`);
    const [qty, price, lead] = [6, 7, 8].map(n => all(cells[n], 'input'));
    if ([qty, price, lead].some(list => list.length > 1 || list.includes(mpn[0])))
      return fail(`Unsupported RFQ layout: ambiguous input in row ${i + 1}`);
    const rawRemove = cells.length > 9
      ? all(cells[9], 'svg.cursor-pointer, [name="remove_icon_default"], button, i')
      : [];
    const remove = rawRemove.filter(el => !rawRemove.some(other => other !== el && other.contains(el)));
    if (remove.length > 1)
      return fail(`Unsupported RFQ layout: ambiguous remove control in row ${i + 1}`);
    controls.push({mpn: mpn[0], quantity: qty[0], target_price: price[0], lead_days: lead[0],
      remove: remove[0] || null});
    rows.push({code: cells[3].innerText.trim(), mpn: mpn[0].value,
      quantity: qty[0]?.value ?? null, target_price: price[0]?.value ?? null,
      lead_days: lead[0]?.value ?? null});
  }
  const state = {document: performance.timeOrigin, rows};
  if (action === 'read') return state;
  const same = expected.document === state.document && expected.rows.length === rows.length &&
    rows.every((r, i) => Object.keys(r).every(k => r[k] === expected.rows[i][k]));
  if (!same) return fail('RFQ changed before the next edit');
  if (action === 'add') {
    if (add[0].form && add[0].type !== 'button')
      return fail('Unsupported RFQ layout: + Add Part is not a non-submitting form button');
    if (focused?.matches('input, textarea, select, [contenteditable]') || off(add[0]))
      return fail('Cannot add an RFQ row: input is focused or + Add Part is disabled');
    add[0].click();
  } else if (['mpn', 'quantity', 'target_price', 'lead_days'].includes(action)) {
    const input = controls[row]?.[action];
    if (off(input) || !['text', 'search', 'number', 'tel'].includes(input.type) ||
        (focused !== input && focused?.matches('input, textarea, select, [contenteditable]')))
      return fail(`Cannot edit RFQ row ${row + 1} ${action}: disabled, missing or another input is focused`);
    input.focus();
    if (document.activeElement !== input || !input.isConnected || location.href !== url)
      return fail(`RFQ row ${row + 1} ${action} could not be focused`);
    if (!document.hasFocus())
      input.dispatchEvent(new FocusEvent('focus', {bubbles: false}));
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, value);
    input.dispatchEvent(new Event('input', {bubbles: true}));
    input.blur();
    if (!document.hasFocus())
      input.dispatchEvent(new FocusEvent('blur', {bubbles: false}));
  } else if (action === 'remove') {
    const btn = controls[row]?.remove;
    if (off(btn) || focused?.matches('input, textarea, select, [contenteditable]'))
      return fail(`Cannot remove RFQ row ${row + 1}: control is missing, disabled or an input is focused`);
    if (typeof btn.click === 'function') btn.click();
    else btn.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}));
  } else {
    return fail('Unknown RFQ operation');
  }
  return {edited: true};
})"""


def _digest(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class _WaitTimeout(JlcError):
    """Draft.wait's own deadline passed; the message is the usual RFQ timeout text."""


def _target() -> dict:
    if not devtools_up():
        raise JlcError("JLCONE is not running with the DevTools port; open the RFQ page manually.")
    matches = find_tabs(lambda t: t.get("url") == URL, strict=True)
    if len(matches) != 1:
        raise JlcError(f"Expected exactly one open JLCONE tab at {URL}; found {len(matches)}.")
    if not matches[0].get("id") or not matches[0].get("webSocketDebuggerUrl"):
        raise JlcError("The RFQ tab has no usable DevTools target.")
    return matches[0]


class Draft:
    def __init__(self, target: dict, cdp: Cdp):
        self.target = target
        self.cdp = cdp

    def account(self) -> str:
        cookies = self.cdp.send("Network.getCookies", {"urls": [URL]}).get("cookies", [])
        values = {c["value"] for c in cookies if c.get("name") == "jlc_session_customer_code" and c.get("value")}
        if len(values) != 1:
            raise JlcError("RFQ needs one unambiguous logged-in account in the open JLCONE tab.")
        return _digest({"account": values.pop()})

    def form(self, action: str = "read", state: dict | None = None, index: int | None = None,
             value: str | None = None) -> dict:
        args = [URL, action, state, index, value]
        result = self.cdp.evaluate(f"{FORM}(...{json.dumps(args)})", timeout=10)
        if not isinstance(result, dict):
            raise JlcError("RFQ form did not return a result.")
        if "error" in result:
            raise JlcError(result["error"])
        return result

    def snapshot(self) -> dict:
        target = _target()
        if (target["id"], target["webSocketDebuggerUrl"]) != (self.target["id"], self.target["webSocketDebuggerUrl"]):
            raise JlcError("The open RFQ tab changed.")
        return {"target": target["id"], "url": URL, "account": self.account(), **self.form()}

    def edit(self, action: str, state: dict, index: int | None = None, value: str | None = None) -> None:
        if self.snapshot() != state:
            raise JlcError("RFQ changed before the next edit.")
        expected = {k: state[k] for k in ("document", "rows")}
        if self.form(action, expected, index, value) != {"edited": True}:
            raise JlcError("RFQ edit did not return an acknowledgement.")

    def wait(self, check, what: str, timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if state := check():
                return state
            self.cdp.pump(0.25)
        raise _WaitTimeout(f"RFQ timed out waiting for {what}.")

    def settle(self) -> None:
        self.cdp.pump(0.25)


@contextmanager
def _draft():
    target = _target()
    with Cdp(target["webSocketDebuggerUrl"]) as cdp:
        yield Draft(target, cdp)


def _blank(row: dict) -> bool:
    return all(row[k] in ("", None) for k in FIELDS)


def _code(value) -> bool:
    return isinstance(value, str) and CODE.fullmatch(value) is not None


def _target_price(code: str, value) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        if not _PRICE.fullmatch(value):
            raise JlcError(f"{code}: RFQ target_price must be a positive decimal up to 1000000 "
                           "(at most 6 decimal places).")
        amount = Decimal(value)
        if not 0 < amount <= MAX_TARGET_PRICE:
            raise JlcError(f"{code}: RFQ target_price must be greater than 0 and at most 1000000.")
        return value
    if type(value) in (int, float):
        if isinstance(value, float) and not math.isfinite(value):
            raise JlcError(f"{code}: RFQ target_price must be a finite positive number up to 1000000.")
        try:
            amount = Decimal(str(value))
        except InvalidOperation:
            raise JlcError(f"{code}: RFQ target_price must be a valid positive number.") from None
        if not 0 < amount <= MAX_TARGET_PRICE:
            raise JlcError(f"{code}: RFQ target_price must be greater than 0 and at most 1000000.")
        formatted = format(amount.normalize(), "f")
        if not _PRICE.fullmatch(formatted):
            raise JlcError(f"{code}: RFQ target_price supports at most 6 decimal places.")
        return formatted
    raise JlcError(f"{code}: RFQ target_price must be a positive number or clean decimal string.")


def _lead_days(code: str, value) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 1 <= value <= MAX_LEAD_DAYS:
        raise JlcError(f"{code}: RFQ lead_days must be an integer from 1 to {MAX_LEAD_DAYS}.")
    return value


def _inputs(parts: list[dict] | None, owned_rows: list[dict] | None,
            remove_rows: list[dict] | None = None,
            clear_rows: list[dict] | None = None) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    if parts is None:
        raw_parts = []
    elif isinstance(parts, list):
        raw_parts = parts
    else:
        raise JlcError("RFQ parts must be a list of {code, quantity} objects.")
    if remove_rows is None:
        removals = []
    elif isinstance(remove_rows, list):
        removals = remove_rows
    else:
        raise JlcError("remove_rows must be a list of {row, code}.")
    if clear_rows is None:
        clears = []
    elif isinstance(clear_rows, list):
        clears = clear_rows
    else:
        raise JlcError("clear_rows must be a list of {row}.")
    if not raw_parts and not removals and not clears:
        raise JlcError("RFQ requires a nonempty list of parts, remove_rows, or clear_rows.")
    if len(raw_parts) > MAX_ROWS:
        raise JlcError(f"An RFQ draft supports at most {MAX_ROWS} rows.")
    seen = set()
    normalized_parts = []
    for item in raw_parts:
        if (not isinstance(item, dict) or not _PART_REQUIRED.issubset(item)
                or not set(item).issubset(_PART_ALLOWED) or not _code(item["code"])):
            raise JlcError("Each RFQ part needs an exact uppercase C-code and a quantity, "
                           "with optional target_price and lead_days only.")
        code, qty = item["code"], item["quantity"]
        if type(qty) is not int or not 1 <= qty <= MAX_QUANTITY:
            raise JlcError(f"{code}: RFQ quantity must be a positive integer up to {MAX_QUANTITY}.")
        if code in seen:
            raise JlcError(f"Duplicate desired RFQ code {code}.")
        tp = _target_price(code, item.get("target_price"))
        ld = _lead_days(code, item.get("lead_days"))
        seen.add(code)
        entry: dict = {"code": code, "quantity": qty}
        if tp is not None:
            entry["target_price"] = tp
        if ld is not None:
            entry["lead_days"] = ld
        normalized_parts.append(entry)
    owned = [] if owned_rows is None else owned_rows
    if not isinstance(owned, list):
        raise JlcError("owned_rows must be a list of {row, code}.")
    listed = set()
    for item in owned:
        # An owned row only declares an existing form row to keep; its code need not reappear
        # in parts (delta-only adds are valid). _plan checks the code against the open form.
        if (not isinstance(item, dict) or set(item) != {"row", "code"} or not _code(item["code"])
                or type(item["row"]) is not int or item["row"] < 1):
            raise JlcError("Each owned row needs a positive 1-based row number and an exact uppercase C-code.")
        if item["row"] in listed:
            raise JlcError(f"Duplicate owned RFQ row {item['row']}.")
        listed.add(item["row"])
    remove_row_nums = set()
    remove_codes = set()
    for item in removals:
        # The code may be empty: an unresolved row has no code cell, so the row number is its
        # only address (E2E 2026-12-13: remove_rows could not even express "drop that row").
        if (not isinstance(item, dict) or set(item) != {"row", "code"} or not isinstance(item["code"], str)
                or (item["code"] and not _code(item["code"]))
                or type(item["row"]) is not int or item["row"] < 1):
            raise JlcError("Each remove_rows entry needs a positive 1-based row number and an exact "
                           "uppercase C-code; an empty code targets the row by number alone.")
        if item["row"] in remove_row_nums:
            raise JlcError(f"Duplicate remove_rows row {item['row']}.")
        if item["code"] and item["code"] in remove_codes:
            raise JlcError(f"Duplicate remove_rows code {item['code']}.")
        if item["row"] in listed:
            raise JlcError(f"RFQ row {item['row']} cannot be in both owned_rows and remove_rows.")
        if item["code"] and item["code"] in seen:
            raise JlcError(f"RFQ code {item['code']} cannot be in both parts and remove_rows.")
        remove_row_nums.add(item["row"])
        if item["code"]:
            remove_codes.add(item["code"])
    cleared = set()
    for item in clears:
        if (not isinstance(item, dict) or set(item) != {"row"}
                or type(item["row"]) is not int or item["row"] < 1):
            raise JlcError("Each clear_rows entry needs a positive 1-based row number.")
        if item["row"] in remove_row_nums:
            raise JlcError(f"RFQ row {item['row']} cannot be in both remove_rows and clear_rows.")
        if item["row"] in listed:
            raise JlcError(f"RFQ row {item['row']} cannot be in both owned_rows and clear_rows.")
        if item["row"] in cleared:
            raise JlcError(f"Duplicate clear_rows row {item['row']}.")
        cleared.add(item["row"])
    return normalized_parts, owned, removals, clears


def _plan(state: dict, parts: list[dict], owned: list[dict], removals: list[dict] | None = None,
          clears: list[dict] | None = None) -> dict:
    removals = removals or []
    clears = clears or []
    rows = state["rows"]
    removal_rows = {item["row"] for item in removals}
    clear_set = {item["row"] for item in clears}
    codes = {}
    blanks = []
    for i, row in enumerate(rows, 1):
        code = row["code"]
        if i in clear_set:
            # Clearing is the in-place recovery for an unresolved row: it must have free text
            # to lose, and after the clear the row is blank, so it joins the reusable blanks.
            if _blank(row):
                raise JlcError(f"RFQ row {i} is already blank; clear_rows has nothing to clear.")
            if _code(code):
                raise JlcError(f"RFQ row {i} is resolved to {code}; clear_rows only resets unresolved "
                               f"rows -- remove_rows can drop it, owned_rows can keep it.")
            blanks.append(i)
            continue
        if _blank(row):
            if i not in removal_rows:
                blanks.append(i)  # a blank row being removed is not a fill target
            continue
        if i in removal_rows and not (_code(code) and not (_code(row["mpn"]) and row["mpn"] != code)):
            # An unresolved or free-text row declared for removal: the removal is its cleanup,
            # so the scan does not gate on it (E2E 2026-12-13: this raise bricked every
            # recovery preview, including removal-only ones).
            continue
        if not _code(code) or (_code(row["mpn"]) and row["mpn"] != code):
            raise JlcError(f"RFQ row {i} is unresolved or has an unsupported code: {code!r}. "
                           f"Declare the row in remove_rows (an empty code targets it by number) "
                           f"or clear_rows (blanks it for a replacement code) to keep the draft "
                           f"plannable.")
        if code in codes:
            raise JlcError(f"Duplicate existing RFQ code {code} in rows {codes[code]} and {i}.")
        if row["quantity"] is None:
            raise JlcError(f"Unsupported RFQ layout: resolved row {i} has no quantity field.")
        codes[code] = i
    ownership = {item["row"]: item["code"] for item in owned}
    for i, code in ownership.items():
        if codes.get(code) != i:
            raise JlcError(f"Declared owned RFQ row {i} does not contain exact code {code}.")
    for item in removals:
        i, code = item["row"], item["code"]
        if not 1 <= i <= len(rows):
            raise JlcError(f"Declared remove_rows row {i} is outside the form's {len(rows)} rows.")
        if not code:
            continue  # an empty code addresses the row by number alone, whatever it holds
        if codes.get(code) == i:
            continue
        if not rows[i - 1]["code"] and rows[i - 1]["mpn"] == code:
            continue  # the unresolved row still shows the typed code as free text (E2E #69 shape)
        raise JlcError(f"Declared remove_rows row {i} does not contain exact code {code}.")
    for item in clears:
        if not 1 <= item["row"] <= len(rows):
            raise JlcError(f"Declared clear_rows row {item['row']} is outside the form's {len(rows)} rows.")
    steps = []
    for item in sorted(clears, key=lambda entry: entry["row"]):
        i = item["row"]
        steps.append({"code": rows[i - 1]["mpn"], "row": i, "action": "clear",
                      "previous_quantity": rows[i - 1]["quantity"]})
    last = len(rows)
    for part in parts:
        code, qty = part["code"], part["quantity"]
        tp = part.get("target_price")
        ld = part.get("lead_days")
        existing = codes.get(code)
        if existing is not None and existing not in removal_rows:
            i = existing
            if ownership.get(i) != code:
                raise JlcError(f"RFQ code {code} already exists in row {i}; caller did not declare it owned.")
            existing_row = rows[i - 1]
            if tp is not None and existing_row["target_price"] is None:
                raise JlcError(f"Unsupported RFQ layout: resolved row {i} has no target_price field.")
            if ld is not None and existing_row["lead_days"] is None:
                raise JlcError(f"Unsupported RFQ layout: resolved row {i} has no lead_days field.")
            before = existing_row["quantity"]
            qty_changed = before != str(qty)
            tp_changed = tp is not None and existing_row["target_price"] != tp
            ld_changed = ld is not None and existing_row["lead_days"] != str(ld)
            if not (qty_changed or tp_changed or ld_changed):
                action = "keep"
            elif tp_changed or ld_changed:
                action = "update"
            else:
                action = "update_quantity"
        elif blanks:
            i, action, before = blanks.pop(0), "fill_empty", None
        else:
            last += 1
            i, action, before = last, "add", None
        steps.append(dict(part, row=i, action=action, previous_quantity=before))
    if last > MAX_ROWS:
        raise JlcError(f"The requested changes would exceed {MAX_ROWS} RFQ rows, including existing rows.")
    for item in sorted(removals, key=lambda entry: entry["row"], reverse=True):
        i, code = item["row"], item["code"]
        steps.append({"code": code, "row": i, "action": "remove", "previous_quantity": rows[i - 1]["quantity"]})
    preview = {"fingerprint": _digest(state), "parts": parts, "owned_rows": owned, "steps": steps}
    if removals:
        preview["remove_rows"] = removals
    if clears:
        preview["clear_rows"] = clears
    return dict(preview, digest=_digest(dict(preview, version=1)))


def _public(state: dict) -> dict:
    return {"url": state["url"], "target": state["target"], "fingerprint": _digest(state),
            "rows": [dict(row, row=i) for i, row in enumerate(state["rows"], 1)]}


def read() -> dict:
    with _draft() as draft:
        return _public(draft.snapshot())


def _purchase_info(item: dict, quantity: int | None) -> dict | None:
    """Advisory purchase-quantity signals for one catalogue hit; never a gate.

    minPurchaseNum is the catalogue's confirmed minimum purchase quantity -- the purchase
    start point -- so a planned quantity below it gets a warning. leastPatchNumber is an
    unconfirmed purchase-multiple signal whose step start is unknown: it is reported as a
    value only (0 included, since zero is a value, not an absence), never checked against
    the quantity, never rounded. encapsulationNumber is the packaging (reel) size -- a reel
    is not a step. No field, no signal; nothing is guessed. (Live 2026-12-14 read-only
    check: C3656896 92/5/5000, C2675529 31/5/3000, C2862344 27/0/250.)
    """
    def raw_int(field: str) -> int | None:
        value = item.get(field)
        return value if type(value) is int else None

    min_purchase = raw_int("minPurchaseNum")
    least_patch = raw_int("leastPatchNumber")
    reel_qty = raw_int("encapsulationNumber")
    if min_purchase is None and least_patch is None and reel_qty is None:
        return None
    info: dict = {}
    if min_purchase is not None:
        info["min_purchase"] = min_purchase
        if quantity is not None and quantity < min_purchase:
            info["warnings"] = [f"quantity {quantity} is below the confirmed minimum "
                                f"purchase quantity {min_purchase}"]
    if least_patch is not None:
        info["least_patch"] = least_patch
        if least_patch > 0:
            info.setdefault("notes", []).append(
                f"least_patch {least_patch} is an unconfirmed purchase-multiple signal: the "
                f"step's starting point is unknown, so it is reported only, never enforced "
                f"and never rounded")
    if reel_qty is not None:
        info["reel_qty"] = reel_qty
        info.setdefault("notes", []).append(
            f"reel_qty {reel_qty} is the packaging (reel) size, not a step")
    return info


def _catalog_status(jlc: Session, code: str, quantity: int | None = None) -> dict:
    """One part code's route, from the exact live calls jlc_parts and jlc_global_search make.

    The RFQ form resolves only codes that exist in JLCPCB's SMT catalogue -- the same index
    jlc_parts searches. A Global Sourcing componentCode (what jlc_global_search returns in
    offer.code) has no guaranteed catalogue entry, so the form's own lookup never answers for
    it (E2E 2026-12-13: row 25 waited the full 45 s for C36672940).

    A catalogue hit already carries the part's purchase-quantity fields, so a known
    `quantity` adds the part's advisory purchase signals (confirmed MOQ warning, the
    unconfirmed multiple, the reel size) from this very lookup -- no extra call.
    """
    from .account import parts as catalogue_search
    from .rfq_global import search_global
    page = catalogue_search(jlc, code, 5)
    match = next((entry for entry in page["parts"] if entry.get("code") == code), None)
    if match is not None:
        result = {"code": code, "status": "catalog"}
        purchase = _purchase_info(match, quantity)
        if purchase is not None:
            result["purchase"] = purchase
        return result
    offers = search_global(jlc, code, limit=5).get("parts") or []
    providers = sorted({offer.get("provider") for entry in offers
                        for offer in (entry.get("offers") or [])
                        if offer.get("code") == code})
    if providers:
        return {"code": code, "status": "global_sourcing", "providers": providers}
    if page["total"]:
        return {"code": code, "status": "not_in_smt_catalog"}
    return {"code": code, "status": "not_found"}


def _part_statuses(parts: list[dict]) -> list[dict]:
    """Per-part catalogue resolution signals, aligned with parts' positions.

    Advisory only: the plan never depends on these, a risky status is never a gate -- the
    model (and the user approving the preview) decide what to do with a code the form cannot
    resolve. A failed check is reported as status 'unknown' with the reason, never guessed.
    A catalogue hit also carries its advisory purchase signals, computed from the same
    lookup against the part's quantity (a code checked without a quantity -- the stop-route
    shape -- reports the fields but never a below-MOQ warning, which would be a guess).
    """
    if not parts:
        return []
    ordered = list(dict.fromkeys(part["code"] for part in parts))
    quantities: dict[str, int | None] = {}
    for part in parts:
        quantities.setdefault(part["code"], part.get("quantity"))
    statuses: dict[str, dict] = {}
    try:
        with Session() as jlc:
            for code in ordered:
                try:
                    statuses[code] = _catalog_status(jlc, code, quantity=quantities.get(code))
                except JlcError as error:
                    statuses[code] = {"code": code, "status": "unknown", "reason": str(error)}
    except (JlcError, OSError) as error:
        reason = str(error) or type(error).__name__
        for code in ordered:
            statuses[code] = {"code": code, "status": "unknown", "reason": reason}
    return [statuses[part["code"]] for part in parts]


def _recovery_hint(step: dict, route: dict | None = None, reloaded: bool = False,
                   free_text: bool = True) -> str:
    """The actionable message for a part the form's own lookup never resolved.

    Which cause the message names comes from the code's catalogue route: a code the
    catalogue confirms (status 'catalog') is fillable, so an unresolved lookup points at
    the page's own form JS going stale after a long uptime -- the page still renders
    normally while its lookup never reacts, and a Page.reload revives it (E2E 2026-12-14)
    -- while a code outside the catalogue (the Global Sourcing namespace) simply never
    resolves there. The message never blames the catalogue for a code it contains.
    """
    code, row = step["code"], step["row"]
    status = (route or {}).get("status")
    if status == "catalog":
        head = (f"Row {row} never resolved code {code}, which the SMT catalogue does contain "
                f"(part_status route: catalog), so the code itself is fillable: the likeliest "
                f"cause is the form's own JS frozen after a long JLCONE uptime -- the page "
                f"renders normally with no dialog open, yet its part lookup never reacts "
                f"(E2E 2026-12-14). ")
        if reloaded:
            head += ("This apply already reloaded the page once (self_heal) and the lookup "
                     "still did not resolve: reopen the RFQ page in JLCONE, re-run "
                     "jlc_rfq_preview for a fresh digest, and apply again. ")
        else:
            head += ("Reload the RFQ page, re-run jlc_rfq_preview for a fresh digest, and "
                     "apply again. ")
    elif status in ("global_sourcing", "not_in_smt_catalog", "not_found"):
        head = (f"Row {row} never resolved code {code}: the RFQ form only fills codes that "
                f"exist in JLCPCB's SMT catalogue (the index jlc_parts searches), and {code} "
                f"has no exact match there -- Global Sourcing componentCodes "
                f"(jlc_global_search offers) never resolve. ")
    else:
        reason = f" ({route['reason']})" if route and route.get("reason") else ""
        head = (f"Row {row} never resolved code {code} and its catalogue route could not be "
                f"verified{reason}, so both causes are open: either {code} has no exact match "
                f"in JLCPCB's SMT catalogue (Global Sourcing componentCodes never resolve "
                f"there) or the form's own JS froze after a long uptime (E2E 2026-12-14: a "
                f"page reload revived it). Check the code with jlc_parts, then reload the "
                f"page and re-run jlc_rfq_preview for a fresh digest. ")
    if free_text:
        tail = (f"The row now holds unresolved free text that blocks every later preview until "
                f"it is addressed. Recover with remove_rows=[{{row: {row}, code: ''}}] (drop the "
                f"row), clear_rows=[{{row: {row}}}] followed by a catalogue code (swap it), or a "
                f"removal plus dropping the part from parts (skip the position); then re-run "
                f"jlc_rfq_preview, whose part_status flags such codes before an apply.")
    else:
        tail = ("The reload already wiped the row's free text, so nothing blocks a fresh "
                "preview: re-run jlc_rfq_preview for a fresh digest and apply again.")
    return head + tail


def _stop_route(code: str) -> dict | None:
    """The stopped code's catalogue route for the recovery hint, or None when unknown.

    The same live check jlc_rfq_preview's part_status makes, so the hint names the cause
    the catalogue actually supports. A failed check is None -- never guessed.
    """
    try:
        statuses = _part_statuses([{"code": code}])
    except Exception:
        return None
    return statuses[0] if statuses else None


def preview(parts: list[dict] | None = None, owned_rows: list[dict] | None = None,
            remove_rows: list[dict] | None = None, clear_rows: list[dict] | None = None) -> dict:
    parts, owned, removals, clears = _inputs(parts, owned_rows, remove_rows, clear_rows)
    statuses = _part_statuses(parts)
    with _draft() as draft:
        plan = _plan(draft.snapshot(), parts, owned, removals, clears)
    # part_status is advisory and deliberately outside the digest: live statuses may change
    # between the preview and the apply without invalidating the approved plan.
    return dict(plan, part_status=statuses)


def _verify(draft: Draft, before: dict, index: int, code: str, phase: str, expected_value: str) -> dict | None:
    after = draft.snapshot()
    old, new = before["rows"], after["rows"]
    if any(after[k] != before[k] for k in before if k != "rows"):
        raise JlcError("RFQ tab, document or account changed during the edit.")
    if phase == "add":
        if new == old:
            return None
        if len(new) == len(old) + 1 and new[:-1] == old and _blank(new[-1]):
            return after
        raise JlcError("+ Add Part did not append exactly one empty row without changing other rows.")
    if phase == "remove":
        if new == old:
            return None
        if new == old[:index] + old[index + 1:]:
            return after
        raise JlcError(f"RFQ row {index + 1} ({code}) removal changed unexpected rows.")
    if len(old) != len(new) or old[:index] != new[:index] or old[index + 1:] != new[index + 1:]:
        raise JlcError("RFQ rows outside the target changed during the edit.")
    previous, row = old[index], new[index]
    if phase == "lookup":
        for field in ("target_price", "lead_days"):
            if row[field] != previous[field] and not (previous[field] is None and row[field] == ""):
                raise JlcError(f"RFQ lookup unexpectedly changed {field} in row {index + 1}.")
        if row["code"] and row["code"] != code:
            raise JlcError(f"RFQ lookup for {code} showed {row['code']!r} in row {index + 1}.")
        return after if row["code"] == code and row["quantity"] is not None else None
    if phase == "clear":
        # clear_rows: the free text leaves the MPN input and the row returns to the blank state,
        # so the plan (and a later fill_empty) can treat it as a fresh empty row.
        if any(row[k] != previous[k] for k in FIELDS if k != "mpn"):
            raise JlcError(f"RFQ clear of row {index + 1} changed another field.")
        if row["mpn"] != "":
            raise JlcError(f"RFQ row {index + 1} still shows mpn {row['mpn']!r} after clearing.")
        return after if _blank(row) else None
    if phase in ("quantity", "target_price", "lead_days"):
        if any(row[k] != previous[k] for k in FIELDS if k != phase):
            raise JlcError(f"RFQ {phase} edit changed another field in row {index + 1}.")
        if row[phase] != expected_value:
            raise JlcError(f"RFQ row {index + 1} ({code}) shows {phase} {row[phase]!r}, expected {expected_value}.")
        return after
    raise JlcError(f"Unknown RFQ verification phase: {phase!r}.")


def _lookup_step(draft: Draft, before: dict, index: int, code: str, qty: str,
                 picked: list[bool]) -> dict | None:
    try:
        return _verify(draft, before, index, code, "lookup", qty)
    except JlcError as error:
        if "open expanded selector" not in str(error):
            raise
        if picked[0]:
            return None
        target = _target()
        if (target["id"], target["webSocketDebuggerUrl"]) != (
            draft.target["id"], draft.target["webSocketDebuggerUrl"]
        ):
            raise JlcError("The open RFQ tab changed.") from None
        if draft.account() != before["account"]:
            raise JlcError("RFQ tab, document or account changed during the edit.") from None
        expected = {k: before[k] for k in ("document", "rows")}
        result = draft.form("select_expanded", expected, index, code)
        if result == {"pending": True}:
            return None
        if result != {"selected": True}:
            raise JlcError(f"RFQ expanded selector for {code} in row {index + 1} did not confirm selection.")
        picked[0] = True
        return None


def _apply_lookup(draft: Draft, state: dict, step: dict) -> dict:
    """Type the step's code into its row and wait for the site's own part lookup to resolve it."""
    code, i = step["code"], step["row"] - 1
    qty = str(step["quantity"])
    draft.edit("mpn", state, i, code)
    picked = [False]
    return draft.wait(lambda: _lookup_step(draft, state, i, code, qty, picked),
                      f"exact code {code} and its quantity input in row {i + 1}",
                      timeout=LOOKUP_TIMEOUT)


def _desired_fields(step: dict) -> set:
    fields = {"quantity"}
    if "target_price" in step:
        fields.add("target_price")
    if "lead_days" in step:
        fields.add("lead_days")
    return fields


def _late_drift_is_reassertable(before: dict, after: dict, steps: list[dict]) -> bool:
    """True when the only drift is on fields the final sweep may re-assert.

    A row's code cell is its identity and the row count must not move, so drift anywhere
    else than an approved step row's tolerated fields stops the apply exactly as before.
    On a step row the site may finish its part fill late -- rewriting the MPN input and
    resetting the quantity (or a field the draft specifies) -- and the sweep re-asserts
    the approved value instead of trusting the earlier verification.
    """
    old, new = before["rows"], after["rows"]
    if len(old) != len(new):
        return False
    tolerated = {step["code"]: {"mpn"} | _desired_fields(step)
                 for step in steps if step["action"] not in ("remove", "clear")}
    for previous, current in zip(old, new):
        if previous["code"] != current["code"]:
            return False
        allowed = tolerated.get(previous["code"])
        if allowed is None:
            if previous != current:
                return False
        elif any(current[field] != previous[field] for field in FIELDS if field not in allowed):
            return False
    return True


def _draft_mismatches(state: dict, steps: list[dict]) -> list[tuple[int, str, str, str]]:
    """Approved field values that drifted, as (row index, code, field, expected)."""
    index = {}
    for i, row in enumerate(state["rows"]):
        if row["code"]:
            if row["code"] in index:
                raise JlcError(f"Duplicate existing RFQ code {row['code']} in rows "
                               f"{index[row['code']] + 1} and {i + 1}.")
            index[row["code"]] = i
    expected = {}
    for step in steps:
        if step["action"] not in ("remove", "clear"):
            values = {"quantity": str(step["quantity"])}
            if "target_price" in step:
                values["target_price"] = step["target_price"]
            if "lead_days" in step:
                values["lead_days"] = str(step["lead_days"])
            expected[step["code"]] = values
    rows = state["rows"]
    mismatches = []
    for code, values in expected.items():
        i = index.get(code)
        if i is None:
            raise JlcError(f"RFQ code {code} is missing from the draft rows after its verified edit.")
        mismatches.extend((i, code, field, value) for field, value in values.items()
                          if rows[i][field] != value)
    return mismatches


def _mismatch_error(mismatches: list[tuple[int, str, str, str]], state: dict) -> str:
    details = "; ".join(f"row {i + 1} ({code}) shows {field} {state['rows'][i][field]!r}, "
                        f"expected {value!r}" for i, code, field, value in mismatches)
    return f"RFQ rows no longer match the approved draft after the final sweep: {details}."


def _final_sweep(draft: Draft, state: dict, steps: list[dict]) -> dict:
    """Re-assert approved field values until a stable readback matches the draft.

    applied is declared only from a readback that still matches every approved step, so
    a site fill that resets a row after its verified edit is re-edited rather than
    trusted, and a drift that cannot be healed stops with the exact row and value.
    """
    deadline = time.monotonic() + SWEEP_TIMEOUT
    while True:
        draft.settle()
        fresh = draft.snapshot()
        if fresh == state:
            return state
        if not _late_drift_is_reassertable(state, fresh, steps):
            raise JlcError("RFQ changed after the last verified edit.")
        if time.monotonic() >= deadline:
            mismatches = _draft_mismatches(fresh, steps)
            raise JlcError(_mismatch_error(mismatches, fresh) if mismatches
                           else "RFQ kept changing after the last verified edit.")
        state = fresh
        mismatches = _draft_mismatches(state, steps)
        if not mismatches:
            continue
        for i, code, field, value in mismatches:
            draft.edit(field, state, i, value)
            draft.settle()
            readback = _verify(draft, state, i, code, field, value)
            assert readback is not None  # field verification either returns a state or raises
            state = readback


def _await_rendered(draft: Draft, after: str, timeout: float = SELF_HEAL_RENDER_TIMEOUT) -> dict:
    """Wait until the reloaded RFQ form reads back with rows, then return the full snapshot.

    The readiness contract is the one open_page waits on for 'request_quote': the form
    script answers a read with at least one row. Reads fail transiently while the reload
    rebuilds the page, so each failure is retried until the deadline instead of being
    treated as a verdict.
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            form = draft.form("read")
        except JlcError:
            form = None
        if form is not None and len(form.get("rows") or []) >= 1:
            return draft.snapshot()
        if time.monotonic() >= deadline:
            raise JlcError(f"RFQ page did not become readable within {int(timeout)} s after {after}; "
                           "inspect the page in JLCONE.")
        draft.cdp.pump(0.25)


def _healed_plan(fresh: dict, parts: list[dict], owned: list[dict], removals: list[dict],
                 clears: list[dict], verified: list[dict]) -> dict:
    """Re-plan the approved payload against the post-reload state.

    The reload wipes the stop row's unresolved free text (it was never sent to the server)
    while the rows the apply already resolved come back from the server, so the remaining
    steps are recomputed from the actual state: rows the apply filled and the server
    returned are declared owned wherever they came back, completed clear and remove steps
    are not repeated, and a row the server lost is simply re-filled by its part. Any real
    inconsistency (a lost owned row, a row that came back unresolved, duplicates) fails
    closed instead of being guessed.
    """
    done = {item["row"] for item in verified if item["action"] in ("clear", "remove")}
    remaining_clears = [item for item in clears if item["row"] not in done]
    remaining_removals = [item for item in removals if item["row"] not in done]
    index = {}
    for i, row in enumerate(fresh["rows"], 1):
        if row["code"]:
            if row["code"] in index:
                raise JlcError(f"Duplicate existing RFQ code {row['code']} in rows "
                               f"{index[row['code']]} and {i} after the recovery reload.")
            index[row["code"]] = i
    healed_owned = list(owned)
    owned_codes = {item["code"] for item in owned}
    for item in verified:
        # A fill the apply already verified comes back resolved: it needs ownership at
        # wherever the server returned it, or the re-plan would refuse the code.
        if item["action"] in ("fill_empty", "add") and item["code"] not in owned_codes:
            i = index.get(item["code"])
            if i is not None:
                healed_owned.append({"row": i, "code": item["code"]})
                owned_codes.add(item["code"])
    return _plan(fresh, parts, healed_owned, remaining_removals, remaining_clears)


def apply_draft(parts: list[dict] | None = None, digest: str = "", owned_rows: list[dict] | None = None,
                remove_rows: list[dict] | None = None, clear_rows: list[dict] | None = None) -> dict:
    """Edit the approved draft without submitting it.

    A part lookup that times out gets exactly one automatic recovery (E2E 2026-12-14): the
    request-quote page is reloaded, the remaining steps are replanned against the reloaded
    state (the reload wipes the stop row's unresolved free text; rows the apply already
    resolved come back from the server), and execution continues from there -- reported
    with recovered: true. A lookup that still never resolves stops with a hint whose cause
    follows the code's catalogue route: a catalogue code points at the frozen page, a code
    outside the catalogue at the Global Sourcing namespace.
    """
    parts, owned, removals, clears = _inputs(parts, owned_rows, remove_rows, clear_rows)
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise JlcError("An exact RFQ preview digest is required.")
    with _draft() as draft:
        state = draft.snapshot()
        try:
            plan = _plan(state, parts, owned, removals, clears)
        except JlcError as error:
            raise JlcError(f"RFQ preview no longer applies: {error} No draft edits made.") from None
        if plan["digest"] != digest:
            raise JlcError("RFQ preview is stale or the payload/ownership changed; no draft edits made.")
        verified = []
        step = None
        phase = "initial state"
        last_edit = None
        self_heal: dict | None = None
        healed_code: str | None = None
        steps = plan["steps"]
        index = 0
        try:
            while index < len(steps):
                step = steps[index]
                index += 1
                code, i = step["code"], step["row"] - 1
                action = step["action"]
                if self_heal is not None and action == "keep" and any(v["code"] == code for v in verified):
                    # The reload returned this code's row already resolved; a keep step for it
                    # would only re-affirm what an earlier pass verified, and the final sweep
                    # still validates its approved values.
                    continue
                if action == "clear":
                    # clear_rows: wipe the unresolved free text so the row returns to blank.
                    phase = "clear unresolved row"
                    last_edit = dict(step, phase=phase)
                    draft.edit("mpn", state, i, "")
                    state = draft.wait(lambda: _verify(draft, state, i, code, "clear", ""),
                                       f"row {i + 1} to return to blank")
                    verified.append(step)
                    continue
                if action == "remove":
                    if len(state["rows"]) == 1:
                        phase = "add blank row before remove"
                        last_edit = dict(step, phase=phase)
                        draft.edit("add", state)
                        state = draft.wait(lambda: _verify(draft, state, len(state["rows"]), code, "add", ""), phase)
                    phase = "remove"
                    last_edit = dict(step, phase=phase)
                    draft.edit("remove", state, i)
                    state = draft.wait(lambda: _verify(draft, state, i, code, "remove", ""),
                                       f"removal of row {i + 1} ({code})")
                    verified.append(step)
                    continue
                qty = str(step["quantity"])
                tp = step.get("target_price")
                ld = str(step["lead_days"]) if step.get("lead_days") is not None else None
                if action == "add":
                    phase = "add empty row"
                    last_edit = dict(step, phase=phase)
                    draft.edit("add", state)
                    state = draft.wait(lambda: _verify(draft, state, i, code, "add", qty), phase)
                if action in ("add", "fill_empty"):
                    phase = "part lookup"
                    if not _blank(state["rows"][i]):
                        raise JlcError(f"RFQ row {i + 1} is no longer empty.")
                    last_edit = dict(step, phase=phase)
                    try:
                        state = _apply_lookup(draft, state, step)
                    except _WaitTimeout:
                        if self_heal is not None:
                            raise  # one recovery per apply, never a loop
                        self_heal = {"action": "page_reload", "recovered": False}
                        healed_code = code
                        draft.cdp.send("Page.reload", {"ignoreCache": True})
                        fresh = _await_rendered(draft, "the self-heal page reload")
                        if fresh["account"] != state["account"]:
                            raise JlcError("The RFQ account changed after the recovery reload; "
                                           "no further draft edits were made.") from None
                        try:
                            plan = _healed_plan(fresh, parts, owned, removals, clears, verified)
                        except JlcError as error:
                            raise JlcError(f"The recovery reload left the draft unplannable: "
                                           f"{error}") from None
                        state, steps, index = fresh, plan["steps"], 0
                        continue
                if action != "keep":
                    if action in ("add", "fill_empty", "update_quantity") or state["rows"][i]["quantity"] != qty:
                        phase = "quantity"
                        last_edit = dict(step, phase=phase)
                        draft.edit("quantity", state, i, qty)
                        draft.settle()
                        readback = _verify(draft, state, i, code, "quantity", qty)
                        assert readback is not None  # quantity verification either returns a state or raises
                        state = readback
                    if tp is not None and state["rows"][i]["target_price"] != tp:
                        phase = "target_price"
                        last_edit = dict(step, phase=phase)
                        draft.edit("target_price", state, i, tp)
                        draft.settle()
                        readback = _verify(draft, state, i, code, "target_price", tp)
                        assert readback is not None
                        state = readback
                    if ld is not None and state["rows"][i]["lead_days"] != ld:
                        phase = "lead_days"
                        last_edit = dict(step, phase=phase)
                        draft.edit("lead_days", state, i, ld)
                        draft.settle()
                        readback = _verify(draft, state, i, code, "lead_days", ld)
                        assert readback is not None
                        state = readback
                verified.append(step)
                if self_heal is not None and not self_heal["recovered"] and code == healed_code:
                    self_heal["recovered"] = True  # the reload revived the page's own lookup
            step, phase = None, "final sweep"
            final = _final_sweep(draft, state, steps)
            report = {"status": "applied", "verified": verified, "draft": _public(final), "submitted": False}
            if self_heal is not None:
                report["recovered"] = self_heal["recovered"]
                report["self_heal"] = dict(self_heal)
            return report
        except Exception as error:
            # Transport can fail after the browser already ran a command. Do not retry or undo it.
            report = {"status": "stopped", "verified": verified, "stopped_at": {"step": step, "phase": phase},
                      "last_edit_attempt": last_edit, "error": str(error) if isinstance(error, JlcError) else
                      f"RFQ operation failed ({type(error).__name__}); inspect the open draft manually.",
                      "submitted": False}
            observed = None
            try:
                observed = draft.snapshot()
            except Exception:
                pass  # e.g. the open selector prevents further safe reads
            if observed is not None and all(observed[k] == state[k] for k in ("target", "account", "document")):
                report["draft"] = _public(observed)
            if self_heal is not None:
                report["self_heal"] = dict(self_heal)
            if phase == "part lookup" and step is not None:
                # The stop an unresolved code causes is recoverable; say exactly how (E2E
                # 2026-12-13: the model had to guess, and every guess was rejected). The
                # cause comes from the code's live catalogue route, never a guess (E2E
                # 2026-12-14: a catalogue code froze the page, and the old text blamed the
                # catalogue for a code it contains).
                free_text = True
                if observed is not None:
                    observed_row = observed["rows"][step["row"] - 1] \
                        if step["row"] <= len(observed["rows"]) else {}
                    free_text = bool(observed_row.get("mpn")) and not _code(observed_row.get("code"))
                report["hint"] = _recovery_hint(step, _stop_route(step["code"]),
                                                reloaded=self_heal is not None, free_text=free_text)
            return report


def _ready_spec(what: str, url: str) -> tuple:
    if what == "request_quote" or url == URL:
        ready_js = (
            f"(() => {{ const r = {FORM}(...{json.dumps([URL, 'read', None, None, None])}); "
            f"return Boolean(r && !r.error && Array.isArray(r.rows) && r.rows.length >= 1); }})()"
        )
        return (lambda u: u == URL), ready_js
    if what == "order_guide" or url == ORDER_GUIDE_URL:
        ready_js = (
            f"document.readyState === 'complete' && "
            f"(location.href === {json.dumps(ORDER_GUIDE_URL)} || "
            f"location.href.startsWith({json.dumps(ORDER_GUIDE_URL + '?')}))"
        )
        return (lambda u: u == ORDER_GUIDE_URL or u.startswith(ORDER_GUIDE_URL + "?")), ready_js
    if what == "bom_tool" or url == BOM_TOOL_URL:
        return (lambda u: "/parts/bom-tool" in u), "document.readyState === 'complete'"
    return (lambda u: u == url), "document.readyState === 'complete'"


def open_page(what: str, *, wait_ready: bool = True) -> dict:
    """Open a named shortcut ('order_guide', 'request_quote', 'bom_tool'), batch W..., or jlcpcb.com URL."""
    if not isinstance(what, str) or not what.strip():
        raise JlcError("what must be a shortcut ('order_guide', 'request_quote', 'bom_tool'), batch number, or URL.")
    cleaned = what.strip()
    if cleaned in PAGE_SHORTCUTS:
        url = PAGE_SHORTCUTS[cleaned]
    elif cleaned.startswith(("http://", "https://")):
        url = cleaned
    else:
        url = f"{SITE}/user-center/orderDetails?batchNum={cleaned}"
    match_url, ready_js = _ready_spec(cleaned, url)
    result = open_tab(url, wait_ready=wait_ready, match_url=match_url, ready_js=ready_js)
    return {"what": cleaned, **result}
