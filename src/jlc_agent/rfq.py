"""Inspect and fill the open Parts Request Quote form, without submitting it."""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation

from .app import Cdp, JlcError, SITE, devtools_up, targets

URL = SITE + "/parts/request-quote"
ORDER_GUIDE_URL = SITE + "/parts/componentSearch"
RFQ_PAGES = {"order_guide": ORDER_GUIDE_URL, "request_quote": URL}
CODE = re.compile(r"C[0-9]{1,51}")
_PRICE = re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]{1,6})?")
FIELDS = ("code", "mpn", "quantity", "target_price", "lead_days")
_PART_REQUIRED = frozenset(("code", "quantity"))
_PART_ALLOWED = frozenset(("code", "quantity", "target_price", "lead_days"))
MAX_ROWS = 200
MAX_QUANTITY = 9_999_999
MAX_TARGET_PRICE = Decimal("1000000")
MAX_LEAD_DAYS = 365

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
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, value);
    input.dispatchEvent(new Event('input', {bubbles: true}));
    input.blur();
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


def _target() -> dict:
    if not devtools_up():
        raise JlcError("JLCONE is not running with the DevTools port; open the RFQ page manually.")
    try:
        matches = [t for t in targets() if t.get("type") in ("page", "webview") and t.get("url") == URL]
    except OSError:
        raise JlcError("Could not list JLCONE tabs.") from None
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

    def wait(self, check, what: str) -> dict:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if state := check():
                return state
            self.cdp.pump(0.25)
        raise JlcError(f"RFQ timed out waiting for {what}.")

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
            remove_rows: list[dict] | None = None) -> tuple[list[dict], list[dict], list[dict]]:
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
    if not raw_parts and not removals:
        raise JlcError("RFQ requires a nonempty list of parts or remove_rows.")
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
        if (not isinstance(item, dict) or set(item) != {"row", "code"} or not _code(item["code"])
                or type(item["row"]) is not int or item["row"] < 1 or item["code"] not in seen):
            raise JlcError("Each owned row needs a positive 1-based row number and an exact desired C-code.")
        if item["row"] in listed:
            raise JlcError(f"Duplicate owned RFQ row {item['row']}.")
        listed.add(item["row"])
    remove_row_nums = set()
    remove_codes = set()
    for item in removals:
        if (not isinstance(item, dict) or set(item) != {"row", "code"} or not _code(item["code"])
                or type(item["row"]) is not int or item["row"] < 1):
            raise JlcError("Each remove_rows entry needs a positive 1-based row number and an exact uppercase C-code.")
        if item["row"] in remove_row_nums:
            raise JlcError(f"Duplicate remove_rows row {item['row']}.")
        if item["code"] in remove_codes:
            raise JlcError(f"Duplicate remove_rows code {item['code']}.")
        if item["row"] in listed:
            raise JlcError(f"RFQ row {item['row']} cannot be in both owned_rows and remove_rows.")
        if item["code"] in seen:
            raise JlcError(f"RFQ code {item['code']} cannot be in both parts and remove_rows.")
        remove_row_nums.add(item["row"])
        remove_codes.add(item["code"])
    return normalized_parts, owned, removals


def _plan(state: dict, parts: list[dict], owned: list[dict], removals: list[dict] | None = None) -> dict:
    removals = removals or []
    rows = state["rows"]
    codes = {}
    blanks = []
    for i, row in enumerate(rows, 1):
        code = row["code"]
        if _blank(row):
            blanks.append(i)
        elif not _code(code) or (_code(row["mpn"]) and row["mpn"] != code):
            raise JlcError(f"RFQ row {i} is unresolved or has an unsupported code: {code!r}.")
        elif code in codes:
            raise JlcError(f"Duplicate existing RFQ code {code} in rows {codes[code]} and {i}.")
        elif row["quantity"] is None:
            raise JlcError(f"Unsupported RFQ layout: resolved row {i} has no quantity field.")
        else:
            codes[code] = i
    ownership = {item["row"]: item["code"] for item in owned}
    for i, code in ownership.items():
        if codes.get(code) != i:
            raise JlcError(f"Declared owned RFQ row {i} does not contain exact code {code}.")
    for item in removals:
        i, code = item["row"], item["code"]
        if codes.get(code) != i:
            raise JlcError(f"Declared remove_rows row {i} does not contain exact code {code}.")
    steps = []
    last = len(rows)
    for part in parts:
        code, qty = part["code"], part["quantity"]
        tp = part.get("target_price")
        ld = part.get("lead_days")
        if code in codes:
            i = codes[code]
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
    return dict(preview, digest=_digest(dict(preview, version=1)))


def _public(state: dict) -> dict:
    return {"url": state["url"], "target": state["target"], "fingerprint": _digest(state),
            "rows": [dict(row, row=i) for i, row in enumerate(state["rows"], 1)]}


def read() -> dict:
    with _draft() as draft:
        return _public(draft.snapshot())


def preview(parts: list[dict] | None = None, owned_rows: list[dict] | None = None,
            remove_rows: list[dict] | None = None) -> dict:
    parts, owned, removals = _inputs(parts, owned_rows, remove_rows)
    with _draft() as draft:
        return _plan(draft.snapshot(), parts, owned, removals)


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


def apply_draft(parts: list[dict] | None = None, digest: str = "", owned_rows: list[dict] | None = None,
                remove_rows: list[dict] | None = None) -> dict:
    """Edit the approved draft without submitting it."""
    parts, owned, removals = _inputs(parts, owned_rows, remove_rows)
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise JlcError("An exact RFQ preview digest is required.")
    with _draft() as draft:
        state = draft.snapshot()
        try:
            plan = _plan(state, parts, owned, removals)
        except JlcError as error:
            raise JlcError(f"RFQ preview no longer applies: {error} No draft edits made.") from None
        if plan["digest"] != digest:
            raise JlcError("RFQ preview is stale or the payload/ownership changed; no draft edits made.")
        verified = []
        step = None
        phase = "initial state"
        last_edit = None
        try:
            for step in plan["steps"]:
                code, i = step["code"], step["row"] - 1
                action = step["action"]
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
                    draft.edit("mpn", state, i, code)
                    picked = [False]
                    state = draft.wait(lambda: _lookup_step(draft, state, i, code, qty, picked),
                                       f"exact code {code} and its quantity input in row {i + 1}")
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
            step, phase = None, "final readback"
            final = draft.snapshot()
            if final != state:
                raise JlcError("RFQ changed after the last verified edit.")
            return {"status": "applied", "verified": verified, "draft": _public(final), "submitted": False}
        except Exception as error:
            # Transport can fail after the browser already ran a command. Do not retry or undo it.
            report = {"status": "stopped", "verified": verified, "stopped_at": {"step": step, "phase": phase},
                      "last_edit_attempt": last_edit, "error": str(error) if isinstance(error, JlcError) else
                      f"RFQ operation failed ({type(error).__name__}); inspect the open draft manually.",
                      "submitted": False}
            try:
                observed = draft.snapshot()
                if all(observed[k] == state[k] for k in ("target", "account", "document")):
                    report["draft"] = _public(observed)
            except Exception:
                pass  # e.g. the open selector prevents further safe reads
            return report


def _matches_rfq_page(page: str, target_url: str) -> bool:
    if page == "request_quote":
        return target_url == URL
    if page == "order_guide":
        return target_url == ORDER_GUIDE_URL or target_url.startswith(ORDER_GUIDE_URL + "?")
    return False


def _wait_page_ready(page: str, deadline: float) -> tuple[bool, bool]:
    """Poll targets() until a matching tab appears and its SPA finishes mounting."""
    found_tab = False
    while time.monotonic() < deadline:
        try:
            now = targets()
        except OSError:
            now = []
        matched = next(
            (t for t in now
             if t.get("type") in ("page", "webview")
             and _matches_rfq_page(page, t.get("url", ""))
             and t.get("id") and t.get("webSocketDebuggerUrl")),
            None,
        )
        if matched is not None:
            found_tab = True
            try:
                with Cdp(matched["webSocketDebuggerUrl"]) as tab_cdp:
                    while time.monotonic() < deadline:
                        timeout = min(4.0, max(1.0, deadline - time.monotonic()))
                        if page == "request_quote":
                            res = tab_cdp.evaluate(
                                f"{FORM}(...{json.dumps([URL, 'read', None, None, None])})",
                                timeout=timeout,
                            )
                            if isinstance(res, dict) and "error" not in res and isinstance(res.get("rows"), list) and len(res["rows"]) >= 1:
                                return True, True
                        else:
                            ready = tab_cdp.evaluate(
                                f"document.readyState === 'complete' && "
                                f"(location.href === {json.dumps(ORDER_GUIDE_URL)} || "
                                f"location.href.startsWith({json.dumps(ORDER_GUIDE_URL + '?')}))",
                                timeout=timeout,
                            )
                            if ready is True:
                                return True, True
                        time.sleep(0.25)
            except Exception:
                pass  # tab may be mid-navigation or websocket recycled; retry from targets()
        time.sleep(0.25)
    return found_tab, False


def open_rfq_page(page: str) -> dict:
    """Open the JLC Order Guide or Parts Request Quote page in JLCONE if not already open."""
    if not isinstance(page, str) or page not in RFQ_PAGES:
        raise JlcError("page must be 'order_guide' or 'request_quote'.")
    url = RFQ_PAGES[page]
    if not devtools_up():
        raise JlcError("JLCONE is not running with the DevTools port; start JLCONE first.")
    try:
        current = targets()
    except OSError:
        raise JlcError("Could not list JLCONE tabs.") from None
    if any(
        t.get("type") in ("page", "webview")
        and _matches_rfq_page(page, t.get("url", ""))
        and t.get("id") and t.get("webSocketDebuggerUrl")
        for t in current
    ):
        return {"page": page, "url": url, "opened": False, "already_open": True}
    site_tabs = [
        t for t in current
        if t.get("type") in ("page", "webview")
        and t.get("url", "").startswith(SITE + "/")
        and t.get("webSocketDebuggerUrl")
    ]
    if not site_tabs:
        raise JlcError(f"No open jlcpcb.com tab in JLCONE; open {url} manually in JLCONE.")
    host = next((t for t in site_tabs if "/user-center" in t.get("url", "")), site_tabs[0])
    with Cdp(host["webSocketDebuggerUrl"]) as cdp:
        result = cdp.send(
            "Runtime.evaluate",
            {
                "expression": f"Boolean(window.open({json.dumps(url)}, '_blank'))",
                "userGesture": True,
                "returnByValue": True,
            },
            timeout=10,
        )
        if "exceptionDetails" in result:
            raise JlcError(f"Could not open {url} from JLCONE; please open {url} manually.")
    found_tab, ready = _wait_page_ready(page, time.monotonic() + 12.0)
    if ready:
        return {"page": page, "url": url, "opened": True, "already_open": False}
    if found_tab:
        raise JlcError(f"JLCONE opened {url} but the page did not finish rendering within 12 seconds; "
                       f"check {url} manually in JLCONE.")
    raise JlcError(f"JLCONE did not open a tab at {url} within 12 seconds; please open {url} manually in JLCONE.")
