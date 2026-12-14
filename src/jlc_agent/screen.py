"""Read the active JLCONE card's DOM and click its visible controls, for pages the named tools
do not cover.

One read (`read`, the jlc_screen_read tool) dumps the active card's URL, title, interactive
elements, headings and truncated text. One click (`click`, the jlc_ui_click tool) addresses a
visible element by text, CSS selector, or role+name and returns the post-click state, so the
model sees the effect at once. Both run through the same DevTools session machinery as the RFQ
form tools (app.Cdp over JLCONE's jlcpcb.com tabs); no new connection mechanism.

Clicks that would lead to a transaction -- checkout, payment, pay, add/save to cart, order
placement, the Parts Request Quote form's submit -- are refused in code, before any connection
and again before the click itself, whatever the arguments: the same refuse-always idea as
app.BLOCKED for API calls. A person finishes those in the JLCONE window.
"""
from __future__ import annotations

import json
import re
from typing import Any

from .app import Cdp, JlcError, SITE, devtools_up, find_tabs

MAX_ELEMENTS = 200      # elements listed in one screen read
MAX_TEXT = 4000         # characters of page text in one screen read
MAX_ADDRESS = 300       # characters in one click address (text, selector, role, name)

# Transactional markers, matched on letters-only lowercase text so 'Save to Cart', 'save-to-cart'
# and 'saveToCart' are alike. Checked on the requested address (before connecting), on the element
# it resolves to (text, href, form action, name, value), and on the active card's URL. 'Order
# Guide' (orderguide) and the order-listing URLs match none of these, so navigating to them stays
# clickable; a submit button of any name does not.
TRANSACTIONAL = re.compile(
    r"pay|checkout|placeorder|createorder|ordernow|ordertrade|submit|sendrfq|buy|"
    r"(?:add|save|remove)(?:all)?(?:to|from)?cart|cart|purchase|jpay|recharge|withdraw|refund")

# The Parts Request Quote form's submit control is additionally refused by URL and control shape,
# not only by its label, so a renamed or icon-only submit button is still caught.
RFQ_URL_MARK = "/parts/request-quote"

# The focused card among the open jlcpcb.com cards: a cheap probe per card, then the focused one.
FOCUS = ("(() => ({url: location.href, title: document.title, "
         "focused: document.hasFocus() && document.visibilityState === 'visible'}))()")

# One JS turn over the card's DOM: interactive elements (top maxElements of elements_total),
# visible headings, and the page's own text truncated to maxText. Read-only: no writes, no
# network, no persistent helpers. Password-like inputs never expose their value.
READ = r"""((maxElements, maxText) => {
  const clean = t => (t || '').replace(/\s+/g, ' ').trim();
  const visible = el => {
    if (!el.getClientRects().length) return false;
    const s = getComputedStyle(el);
    return s.visibility !== 'hidden' && s.display !== 'none';
  };
  const labelOf = el => {
    let text = el.innerText || '';
    if (!text && (el.tagName === 'INPUT' || el.tagName === 'SELECT' || el.tagName === 'TEXTAREA')) {
      text = el.value || el.placeholder || '';
    }
    const aria = clean(el.getAttribute('aria-label') || el.title || '');
    return clean(text).slice(0, 120) || aria;
  };
  const sensitive = el => el.matches(
    'input[type="password"], input[autocomplete="one-time-code"], input[autocomplete^="cc-"]');
  const interactive = 'button, a[href], input, select, textarea, summary, [role="button"], ' +
    '[role="tab"], [role="link"], [role="menuitem"], [role="option"], [role="checkbox"], [role="switch"]';
  const elements = [];
  let total = 0;
  for (const el of document.querySelectorAll(interactive)) {
    if (!visible(el) || el.closest('[inert]')) continue;
    total += 1;
    if (elements.length >= maxElements) continue;
    const entry = {tag: el.tagName.toLowerCase(), role: el.getAttribute('role') || null, text: labelOf(el)};
    if (el.tagName === 'A' && el.getAttribute('href') != null) entry.href = el.getAttribute('href').slice(0, 200);
    if (el.tagName === 'INPUT') {
      entry.type = el.type;
      if (!sensitive(el)) {
        if (el.placeholder) entry.placeholder = clean(el.placeholder).slice(0, 60);
        if (el.value) entry.value = String(el.value).slice(0, 60);
      }
    }
    if (el.tagName === 'BUTTON' && el.getAttribute('type')) entry.type = el.getAttribute('type');
    if (el.id) entry.id = el.id;
    if (el.getAttribute('name')) entry.name = el.getAttribute('name');
    if (el.matches(':disabled, [aria-disabled="true"], .is-disabled')) entry.disabled = true;
    elements.push(entry);
  }
  const headings = [];
  for (const el of document.querySelectorAll(
      'h1, h2, h3, h4, h5, h6, [role="heading"], .el-dialog__title, .el-message-box__title')) {
    if (headings.length >= 30) break;
    if (!visible(el)) continue;
    const text = clean(el.innerText).slice(0, 80);
    if (text) headings.push({tag: el.tagName.toLowerCase(), text: text});
  }
  const body = document.body ? document.body.innerText : '';
  return {url: location.href, title: document.title,
    focused: document.visibilityState === 'visible' && document.hasFocus(),
    elements: elements, elements_total: total, elements_truncated: total > elements.length,
    headings: headings, text: clean(body).slice(0, maxText)};
})"""

# Find and click one visible, enabled element in the same deterministic pool order. action 'find'
# resolves the address and returns the element (or the candidates to choose from); action 'click'
# re-resolves it, verifies it still matches the description the caller approved (same shape as the
# RFQ form's state check: the precondition and the edit share one JS turn), then clicks. No writes
# other than the click itself; no network; no persistent helpers.
CLICK = r"""((mode, primary, secondary, action, expected) => {
  const clean = t => (t || '').replace(/\s+/g, ' ').trim();
  const lower = t => clean(t).toLowerCase();
  const visible = el => {
    if (!el.getClientRects().length) return false;
    const s = getComputedStyle(el);
    return s.visibility !== 'hidden' && s.display !== 'none';
  };
  const labelOf = el => {
    let text = el.innerText || '';
    if (!text && (el.tagName === 'INPUT' || el.tagName === 'SELECT' || el.tagName === 'TEXTAREA')) {
      text = el.value || el.placeholder || '';
    }
    const aria = clean(el.getAttribute('aria-label') || el.title || '');
    return clean(text).slice(0, 120) || aria;
  };
  const implicitRole = el => {
    switch (el.tagName) {
      case 'A': return 'link';
      case 'BUTTON': case 'SUMMARY': return 'button';
      case 'SELECT': return 'combobox';
      case 'TEXTAREA': return 'textbox';
      case 'INPUT': return ['button', 'submit', 'reset'].includes(el.type) ? 'button'
        : el.type === 'checkbox' ? 'checkbox' : el.type === 'radio' ? 'radio' : 'textbox';
      default: return null;
    }
  };
  const interactive = 'button, a[href], input, select, textarea, summary, [role="button"], ' +
    '[role="tab"], [role="link"], [role="menuitem"], [role="option"], [role="checkbox"], [role="switch"]';
  const off = el => el.matches(':disabled, [aria-disabled="true"], .is-disabled') || el.closest('[inert]');
  const pool = [];
  for (const el of document.querySelectorAll(interactive)) {
    if (!visible(el) || off(el)) continue;
    pool.push(el);
  }
  const describe = (el, index) => {
    const entry = {index: index, tag: el.tagName.toLowerCase(),
      role: el.getAttribute('role') || implicitRole(el), text: labelOf(el)};
    if (el.tagName === 'A' && el.getAttribute('href') != null) entry.href = el.getAttribute('href').slice(0, 200);
    if ((el.tagName === 'INPUT' || el.tagName === 'BUTTON') && el.getAttribute('type'))
      entry.type = el.getAttribute('type');
    if (el.getAttribute('name')) entry.name = el.getAttribute('name');
    if (el.id) entry.id = el.id;
    const target = el.getAttribute('formaction') ||
      (el.closest('form') ? el.closest('form').getAttribute('action') : null);
    if (target) entry.action = target.slice(0, 160);
    return entry;
  };
  const nearest = reference => {
    const scored = [];
    for (const pair of pool.entries()) {
      const i = pair[0];
      const text = lower(labelOf(pool[i]));
      let prefix = 0;
      while (prefix < Math.min(text.length, reference.length) && text[prefix] === reference[prefix]) prefix++;
      const share = reference && (text.includes(reference) || reference.includes(text)) ? 0.5 : 0;
      scored.push({i: i, score: share + prefix / Math.max(1, Math.max(text.length, reference.length))});
    }
    scored.sort((a, b) => b.score - a.score || a.i - b.i);
    return scored.slice(0, 20).map(s => describe(pool[s.i], s.i));
  };
  const resolve = () => {
    if (mode === 'selector') {
      let base;
      try { base = Array.from(document.querySelectorAll(primary)); }
      catch (e) { return {error: 'The CSS selector is not valid.'}; }
      const hits = base.filter(visible);
      if (hits.length === 1) {
        const index = base.indexOf(hits[0]);
        return {base: base, picked: index, matches: [describe(hits[0], index)]};
      }
      if (hits.length > 1) {
        return {base: base, picked: null, matches: [], reason: 'ambiguous',
          candidates: hits.slice(0, 20).map(el => describe(el, base.indexOf(el)))};
      }
      return {base: base, picked: null, matches: [], reason: 'not_found', candidates: nearest(primary)};
    }
    const reference = lower(mode === 'role' ? secondary : primary);
    const roleWanted = mode === 'role' ? lower(primary) : null;
    const ranked = [];
    for (const pair of pool.entries()) {
      const i = pair[0];
      const text = lower(labelOf(pool[i]));
      if (!text) continue;
      if (roleWanted) {
        const role = lower(pool[i].getAttribute('role') || implicitRole(pool[i]) || '');
        if (role !== roleWanted) continue;
        if (text === reference) ranked.push({i: i, rank: 0});
        else if (text.startsWith(reference)) ranked.push({i: i, rank: 1});
        else if (text.includes(reference)) ranked.push({i: i, rank: 2});
      } else {
        if (text === reference) ranked.push({i: i, rank: 0});
        else if (text.startsWith(reference)) ranked.push({i: i, rank: 1});
        else if (text.includes(reference)) ranked.push({i: i, rank: 2});
        else if (reference.includes(text) && text.length >= 3) ranked.push({i: i, rank: 3});
      }
    }
    if (ranked.length) {
      let best = 9;
      for (const r of ranked) if (r.rank < best) best = r.rank;
      const top = ranked.filter(r => r.rank === best);
      if (top.length === 1) {
        const pick = top[0];
        return {base: pool, picked: pick.i, matches: [describe(pool[pick.i], pick.i)]};
      }
      return {base: pool, picked: null, matches: [], reason: 'ambiguous',
        candidates: top.slice(0, 20).map(r => describe(pool[r.i], r.i))};
    }
    return {base: pool, picked: null, matches: [], reason: 'not_found', candidates: nearest(reference)};
  };
  const resolved = resolve();
  const head = {url: location.href, title: document.title};
  if (action === 'find') {
    if (resolved.error) return Object.assign(head, {error: resolved.error});
    if (resolved.picked !== null && resolved.picked !== undefined)
      return Object.assign(head, {found: resolved.matches[0]});
    return Object.assign(head, {reason: resolved.reason || 'not_found', candidates: resolved.candidates || []});
  }
  if (resolved.error) return {error: resolved.error};
  if (resolved.picked === null || resolved.picked === undefined)
    return {error: 'The element no longer matches uniquely; read the screen and try again.'};
  const el = resolved.base[resolved.picked];
  if (!el || !el.isConnected)
    return {error: 'The element left the page before the click; read the screen and try again.'};
  const now = describe(el, resolved.picked);
  const same = (a, b) => String(a === undefined ? null : a) === String(b === undefined ? null : b);
  for (const key of Object.keys(expected || {})) {
    if (!same(now[key], expected[key]))
      return {error: 'The page changed before the click; read the screen and try again.'};
  }
  try {
    if (typeof el.click === 'function') el.click();
    else el.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true, view: window}));
  } catch (e) {
    return {error: 'The element could not be clicked: ' +
      (e && e.message ? String(e.message).slice(0, 120) : 'error')};
  }
  return {clicked: true, element: now};
})"""


def _flat(value: Any) -> str:
    """Letters-only lowercase form, so 'Save to Cart', 'save-to-cart' and 'saveToCart' match alike."""
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    return re.sub(r"[^a-zA-Z]", "", value).lower()


def _refuse_transactional(source: Any, what: str) -> None:
    if TRANSACTIONAL.search(_flat(source)):
        raise JlcError(
            "jlc_ui_click never makes transactional clicks (checkout, payment, cart, order placement, "
            f"RFQ submit): {what}. Finish those in the JLCONE window yourself, or use the semantic "
            "tools (jlc_cart, jlc_quote, jlc_rfq_apply_draft) or ask the account owner.")


def _refuse_rfq_submit(element: dict, url: str) -> None:
    """The RFQ form's submit control, by URL and control shape rather than only by its label."""
    if RFQ_URL_MARK in (url or "") and element.get("type") == "submit":
        raise JlcError(
            "jlc_ui_click never makes transactional clicks (checkout, payment, cart, order placement, "
            "RFQ submit): the active card is the Parts Request Quote form and the matched element is "
            "its submit control. jlc_rfq_apply_draft edits the draft and never submits; the user "
            "reviews and submits manually in JLCONE.")


def _bounds(limit: Any, text_limit: Any) -> tuple[int, int]:
    if type(limit) is not int or not 1 <= limit <= MAX_ELEMENTS:
        raise JlcError(f"limit must be an integer from 1 to {MAX_ELEMENTS}.")
    if type(text_limit) is not int or not 1 <= text_limit <= MAX_TEXT:
        raise JlcError(f"text_limit must be an integer from 1 to {MAX_TEXT}.")
    return limit, text_limit


def _address(text: Any, selector: Any, role: Any, name: Any) -> tuple[str, str, str | None]:
    """Exactly one way to address the element: text, CSS selector, or role plus its name."""
    values = {"text": text, "selector": selector, "role": role}
    for key, value in values.items():
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip():
            raise JlcError(f"{key} must be a nonempty string.")
        if len(value) > MAX_ADDRESS:
            raise JlcError(f"{key} is longer than {MAX_ADDRESS} characters.")
    given = [key for key, value in values.items() if isinstance(value, str) and value.strip()]
    if len(given) != 1:
        listed = ", ".join(given) if given else "none"
        raise JlcError(
            f"jlc_ui_click takes exactly one of text, selector, or role (role also needs name); got {listed}.")
    key = given[0]
    if name is not None and key != "role":
        raise JlcError("name only pairs with role; address the element by text or selector alone.")
    if key == "role":
        if not isinstance(name, str) or not name.strip():
            raise JlcError("role needs name: the element's visible text, as a nonempty string.")
        if len(name) > MAX_ADDRESS:
            raise JlcError(f"name is longer than {MAX_ADDRESS} characters.")
        return "role", values["role"].strip(), name.strip()
    return key, values[key].strip(), None


def _tabs() -> list[dict]:
    if not devtools_up():
        raise JlcError("JLCONE is not running with the DevTools port; run jlc_start first.")
    tabs = find_tabs(lambda t: (t.get("url") or "").startswith(SITE + "/"), require_ws=True)
    if not tabs:
        raise JlcError("No open jlcpcb.com tab in JLCONE; run jlc_start or open one with jlc_open, then retry.")
    return tabs


def _states(tabs: list[dict]) -> list[tuple[dict, dict]]:
    """A cheap probe of every open card: (tab, {url, title, focused}) pairs for the cards that
    answered. The target list is a snapshot and JLCONE recycles renderers, so a card whose
    connection is refused or times out is skipped, exactly like _wait_tab_ready skips a
    mid-navigation tab; when no card answers at all the caller hears that loudly."""
    pairs = []
    for tab in tabs:
        try:
            with Cdp(tab["webSocketDebuggerUrl"]) as cdp:
                result = cdp.evaluate(FOCUS, timeout=5)
        except (OSError, JlcError):
            continue
        if not isinstance(result, dict):
            continue
        pairs.append((tab, result))
    if not pairs:
        raise JlcError("No JLCONE card answered its state probe; run jlc_status and retry.")
    return pairs


def _active(pairs: list[tuple[dict, dict]]) -> int:
    """The focused card, or the first card when none reports focus (the window may be unfocused)."""
    for index, (tab, state) in enumerate(pairs):
        if state.get("focused"):
            return index
    return 0


def _post_state(cdp: Cdp) -> dict:
    """A mini screen read after the click; the card may be mid-navigation, so retry briefly."""
    for _ in range(3):
        try:
            view = cdp.evaluate(f"{READ}(...{json.dumps([10, 300])})", timeout=10)
        except JlcError:
            cdp.pump(0.5)
            continue
        if isinstance(view, dict):
            return {"url": view.get("url"), "title": view.get("title"),
                    "elements": view.get("elements") or [],
                    "headings": view.get("headings") or [],
                    "text": view.get("text") or ""}
        cdp.pump(0.5)
    return {"error": "The card is still loading or navigating; call jlc_screen_read to see the result."}


def read(limit: int = 40, text_limit: int = 800) -> dict:
    """Dump the active JLCONE card: URL, title, interactive elements, headings, truncated text."""
    limit, text_limit = _bounds(limit, text_limit)
    tabs = _tabs()
    pairs = _states(tabs)
    active = _active(pairs)
    tab, state = pairs[active]
    with Cdp(tab["webSocketDebuggerUrl"]) as cdp:
        view = cdp.evaluate(f"{READ}(...{json.dumps([limit, text_limit])})", timeout=10)
    if not isinstance(view, dict):
        raise JlcError("The JLCONE card did not return a screen read.")
    return {
        "url": view.get("url"),
        "title": view.get("title"),
        "focused": bool(view.get("focused")),
        "tabs": [pair_state.get("url") for index, (pair_tab, pair_state) in enumerate(pairs)
                 if index != active],
        "elements": view.get("elements") or [],
        "elements_total": view.get("elements_total"),
        "elements_truncated": bool(view.get("elements_truncated")),
        "headings": view.get("headings") or [],
        "text": view.get("text") or "",
    }


def click(text: str | None = None, selector: str | None = None, role: str | None = None,
          name: str | None = None) -> dict:
    """Click one visible element of the active JLCONE card; transactional targets are refused."""
    mode, primary, secondary = _address(text, selector, role, name)
    described = f"the requested {mode} {primary!r}" + (f" / {secondary!r}" if secondary else "")
    _refuse_transactional(" ".join(v for v in (primary, secondary) if v), described)
    tabs = _tabs()
    pairs = _states(tabs)
    active = _active(pairs)
    tab, state = pairs[active]
    url = state.get("url") or ""
    _refuse_transactional(url, f"the active card is at {url}")
    with Cdp(tab["webSocketDebuggerUrl"]) as cdp:
        found = cdp.evaluate(f"{CLICK}(...{json.dumps([mode, primary, secondary, 'find', None])})",
                             timeout=10)
        if not isinstance(found, dict):
            raise JlcError("The JLCONE card did not return a result.")
        if found.get("error"):
            raise JlcError(str(found["error"]))
        if "found" not in found:
            return {
                "clicked": False,
                "reason": found.get("reason") or "not_found",
                "url": found.get("url") or url,
                "title": found.get("title"),
                "candidates": found.get("candidates") or [],
                "hint": ("No unique element matched. Call jlc_screen_read to see the card, then pass "
                         "one candidate's exact text (text=...), its role and name, or a CSS selector "
                         "that matches it alone."),
            }
        element = found["found"]
        surface = " ".join(str(element.get(key) or "") for key in ("text", "href", "action", "name", "value"))
        _refuse_transactional(surface, f"the matched element is {element.get('tag')} {element.get('text')!r}")
        _refuse_rfq_submit(element, url)
        expected = {key: element[key] for key in ("index", "tag", "text") if key in element}
        for key in ("role", "href", "type", "name", "id", "action"):
            if key in element:
                expected[key] = element[key]
        ack = cdp.evaluate(f"{CLICK}(...{json.dumps([mode, primary, secondary, 'click', expected])})",
                           timeout=10)
        if not isinstance(ack, dict) or ack.get("error") or ack.get("clicked") is not True:
            reason = ack.get("error") if isinstance(ack, dict) else None
            raise JlcError(str(reason) or "The click was not acknowledged by the page; read the screen and retry.")
        cdp.pump(0.5)
        post = _post_state(cdp)
    return {
        "clicked": True,
        "element": element,
        "url_before": found.get("url") or url,
        "url_after": post.get("url"),
        "title_after": post.get("title"),
        "screen": post,
    }
