"""An MCP server over jlc-agent, so Claude and other agents can work with a JLCPCB account.

    jlc-agent mcp        (or: jlc-agent-mcp)

The tools mirror the command line. Reads are annotated read-only; a tool that changes anything is not,
so a client asks before running it. No tool can pay, check out or create an order: the gate in
`app.classify` refuses those calls for every tool, `jlc_api_write` included.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import os
import sys
from pathlib import Path
from typing import Any, Callable, Literal

try:  # mcp 2.x
    from mcp.server.mcpserver import MCPServer as _Server
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server
    from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from . import account, catalog
from . import watch as watching
from .app import PORT, SITE, JlcError, Session, api_path, classify, gate, open_tab, start, status
from .quote import prepare, summary, trace
from . import orient, preflight, rfq, rfq_attrition, rfq_global, screen

INSTRUCTIONS = """\
Works with the user's JLCPCB account through JLCONE, JLC's desktop app, as the user sees it: orders
with production progress, JLC's messages, parts search and stock, billing, coupons, and quotes.

Start with jlc_status. If JLCONE is not running with its DevTools port, call jlc_start; if it is not
logged in, ask the user to log in in the JLCONE window (never ask for their password). JLC sometimes
logs sessions out on its own; the error then says so, and the user logs in again.

Reads are free. Anything that changes the account (opening a message marks it read; jlc_api_write)
is only for changes the user asked for. Nothing can pay, check out or place an order: prepare it with
jlc_quote and the user finishes it in JLCONE, where the desktop-only prices apply.

For Parts Request Quote (RFQ):
- jlc_open opens 'order_guide', 'request_quote', 'bom_tool', a batch number (W...), or any jlcpcb.com URL.
- jlc_parts searches JLCPCB's SMT catalogue (1-based `page`, returning `price_tiers`, `min_order`,
  `reel_qty`, and `attributes`). The RFQ form resolves ONLY codes from this catalogue.
- jlc_inventory searches My Parts Lib, or with `codes=[...]` (1 to 20 exact uppercase C-codes) reads
  exact stock pools (`privateStockCount`, `overseasStockCount`, `postStockCount`) with account check.
- jlc_rfq_order_guide reads public Order Guide attrition, min assembly, and recommendation (1 to 5 items).
- jlc_rfq_read inspects the open Parts Request Quote draft; jlc_rfq_preview computes an exact diff and
  approval digest without editing (`quantity`, optional `target_price` and `lead_days`, `owned_rows`,
  `remove_rows`, `clear_rows`) and live-checks every part code against the SMT catalogue in
  part_status: 'global_sourcing' or missing codes will never resolve in the form, so swap the code,
  remove the row, or skip the position there, before applying; a catalogue hit also reports advisory
  purchase signals per code: min_purchase warns when the planned quantity is below the catalogue's
  confirmed minimum purchase quantity, least_patch is an unconfirmed purchase-multiple signal (its
  step start is unknown; 0 means no multiple) and reel_qty is the packaging (reel) size, not a step --
  signals, never gates, and never in the digest; jlc_rfq_history reads past submitted
  RFQ quotes.
- Only after explicit user approval of the preview diff, call jlc_rfq_apply_draft with the exact digest,
  parts, owned_rows, remove_rows, and clear_rows. Never submit. A part lookup that times out gets one
  automatic page reload first (a form frozen after long JLCONE uptime revives; the report says
  recovered/self_heal); if it still stops, the hint names the row and code that never resolved plus
  the recovery payloads (remove_rows with an empty code, or clear_rows), blaming the frozen page for
  a catalogue code and the Global Sourcing namespace for the rest.

For Global Sourcing and BOM Tool matching:
- jlc_global_search searches across selected or all distributors (pass `keyword=""` to list providers).
  Every offer carries route "global_sourcing": its componentCode comes from the Global Sourcing
  namespace, not JLCPCB's SMT catalogue, so the RFQ form will not resolve it -- verify with jlc_parts
  or jlc_rfq_preview's part_status before planning such a code into a draft.
- jlc_bom_tool_read inspects matched and unmatched rows for an open or named BOM Tool file (or lists
  uploaded BOM Tool files when `list_files=True` or no BOM tab is open).
- jlc_bom_tool_match (only when the user asks) matches a BOM row to a Global Sourcing offer or JLCPCB
  part, verifies on readback, and refreshes the open BOM Tool tab.

When a JLCONE page the named tools do not cover is what matters, jlc_screen_read dumps the active
card's DOM (URL, title, interactive elements with text and role, headings, truncated text) and
jlc_ui_click clicks one visible element there by text, CSS selector, or role+name, returning the
post-click state; an unmatched or ambiguous address returns candidates to choose from. jlc_ui_click
never clicks transactional controls (checkout, payment, cart, order placement, RFQ submit): it
refuses them before connecting; a person finishes those in JLCONE.

For anything the named tools do not cover, find the call with jlc_endpoints and make it with jlc_api;
jlc_trace shows exactly what a page sends when the user does something once in the app."""

RFQ_INSTRUCTIONS = """\
Focused JLCPCB Parts Request Quote (RFQ), Global Sourcing, and BOM Tool MCP profile through JLCONE.

Start with jlc_status (and jlc_start if needed). Use jlc_open('order_guide' | 'request_quote' | 'bom_tool')
to open JLCONE tabs. Search SMT catalogue parts with jlc_parts (the RFQ form only resolves these
codes); My Parts Lib pools with jlc_inventory(codes=[...]); Global Sourcing distributors and offers
with jlc_global_search (keyword='' lists providers; every offer carries route "global_sourcing", so
its code will not resolve in the RFQ form). Read BOM Tool files and match buckets with
jlc_bom_tool_read and bind rows (with user approval) via jlc_bom_tool_match. For RFQ drafts:
jlc_rfq_order_guide, jlc_rfq_read, then jlc_rfq_preview, which live-checks every part code against
the SMT catalogue in part_status ('catalog' is safe; 'global_sourcing' or missing codes will not
resolve -- swap, remove, or skip them there) -> explicit user approval -> jlc_rfq_apply_draft (never
submits; a frozen part lookup self-heals with one page reload and reports recovered/self_heal, and a
stop names the row, the code, and the recovery payloads), and jlc_rfq_history."""

RFQ_PROFILE_TOOLS = frozenset({
    "jlc_status",
    "jlc_start",
    "jlc_open",
    "jlc_parts",
    "jlc_inventory",
    "jlc_rfq_order_guide",
    "jlc_rfq_read",
    "jlc_rfq_preview",
    "jlc_rfq_apply_draft",
    "jlc_rfq_history",
    "jlc_global_search",
    "jlc_bom_tool_read",
    "jlc_bom_tool_match",
})

PROFILES = ("full", "rfq")

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
LOCAL = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
CHANGE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)

_REGISTERED_TOOLS: list[tuple[str, str, ToolAnnotations, Callable]] = []


def tool(annotations: ToolAnnotations, title: str) -> Callable:
    """Register a function as a tool. Anything it prints is kept off stdout (the protocol), and a
    JlcError reaches the client as a ToolError with its message ("log in again", "use jlc_api_write"),
    which mcp 2.x would otherwise replace with a bare "Error executing tool"."""
    def register(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            with contextlib.redirect_stdout(sys.stderr):
                try:
                    return fn(*args, **kwargs)
                except JlcError as error:
                    raise ToolError(str(error)) from None
        _REGISTERED_TOOLS.append((fn.__name__, title, annotations, wrapped))
        return wrapped
    return register


def build_server(profile: Literal["full", "rfq"] = "full") -> _Server:
    """Build an MCP server instance exposing either all tools ('full') or the focused RFQ set ('rfq')."""
    if profile not in PROFILES:
        raise ValueError(f"Unsupported MCP profile {profile!r}; expected one of {PROFILES}.")
    inst = _Server(
        name="jlc-agent",
        instructions=RFQ_INSTRUCTIONS if profile == "rfq" else INSTRUCTIONS,
    )
    for name, title, annotations, fn in _REGISTERED_TOOLS:
        if profile == "rfq" and name not in RFQ_PROFILE_TOOLS:
            continue
        inst.tool(name=name, title=title, annotations=annotations)(fn)
    return inst


def _with_session(read: Callable[[Session], Any]) -> Any:
    with Session() as jlc:
        return read(jlc)


# --- the app ---------------------------------------------------------------------------------

@tool(READ, "JLCONE status")
def jlc_status() -> dict:
    """Whether JLCONE (JLC's desktop app) is installed, running with the DevTools port, and logged in.
    Call this first."""
    return status()


@tool(ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False),
      "Start JLCONE")
def jlc_start(restart: bool = False) -> str:
    """Open JLCONE with its DevTools port, bound to this machine only, so the other tools can reach it.
    If JLCONE is already open without the port this fails; restart=True then closes it and reopens it
    with the port, losing anything half-done in its windows, so ask the user before restarting."""
    start(restart=restart)
    return f"JLCONE is up with DevTools on 127.0.0.1:{PORT}. If it shows a login page, the user logs in there."


@tool(CHANGE, "Show in JLCONE")
def jlc_open(what: str, wait_ready: bool = True) -> dict:
    """Open a named shortcut ('order_guide', 'request_quote', 'bom_tool'), an order batch (W...),
    or any jlcpcb.com URL in JLCONE. Returns {what, url, opened, already_open}."""
    return rfq.open_page(what, wait_ready=wait_ready)


@tool(READ, "Read the JLCONE screen")
def jlc_screen_read(limit: int = 40, text_limit: int = 800) -> dict:
    """Dump the active JLCONE card's DOM for pages the named tools do not cover: URL, title, every
    visible interactive element (buttons, links, inputs, selects) with its tag, role, text or label,
    href, input type, name and disabled state, the visible headings, and the page's own text
    truncated. `limit` caps the element list (1 to 200, default 40; elements_total and
    elements_truncated say what was cut) and `text_limit` the text (1 to 4000, default 800).
    DOM text only, never pixels; password-like inputs never expose their value. Use this before
    jlc_ui_click to see what is on the card."""
    return screen.read(limit, text_limit)


@tool(CHANGE, "Click in JLCONE")
def jlc_ui_click(text: str | None = None, selector: str | None = None, role: str | None = None,
                 name: str | None = None) -> dict:
    """Click one visible, enabled element of the active JLCONE card: by `text` (its visible label;
    case-insensitive exact match, else the unique nearest containment match), by `selector` (a CSS
    selector that must match exactly one visible element), or by `role` plus its `name` (the
    element's accessible role and label). Returns the element clicked, the card's URL before and
    after, and a mini screen read (URL, title, elements, headings, text) so the effect is visible
    at once. An address that matches nothing or several elements clicks nothing and returns the
    closest candidates to choose from. Transactional controls -- checkout, payment, pay, add or
    save to cart, order placement, the RFQ form's submit -- are refused before any connection or
    click, whatever the arguments: finish those in the JLCONE window, or with the semantic tools
    (jlc_cart, jlc_quote, jlc_rfq_apply_draft) / the account owner."""
    return screen.click(text=text, selector=selector, role=role, name=name)


# --- orders ----------------------------------------------------------------------------------

@tool(READ, "Order batches")
def jlc_orders(limit: int = 10, search: str | None = None) -> list[dict]:
    """Recent order batches, newest first. Each has its batch number (W...), status, total, shipping
    and tracking, flags for unpaid items and supplement payments, and its orders (PCB, PCBA, stencil,
    ...) with their codes, statuses and `waiting_for_you`: what JLC waits on the customer for.
    `search` takes a batch or order number."""
    return _with_session(lambda jlc: account.batches(jlc, limit, search))


@tool(READ, "One order batch")
def jlc_order(batch: str) -> dict:
    """One batch as the order page shows it: every order's production steps with the time each
    finished, progress, ETA, X-ray image count and what JLC waits on, plus the batch timeline in JLC's
    own words (engineering holds show up there, e.g. "is pending. Please check your email")."""
    return _with_session(lambda jlc: account.order(jlc, batch))


@tool(READ, "Shipment tracking")
def jlc_track(batch: str) -> dict:
    """The carrier and tracking events of a shipped batch (or that it has not shipped yet)."""
    return _with_session(lambda jlc: account.track(jlc, batch))


@tool(READ, "Pending confirmations")
def jlc_confirmations(batch: str) -> dict:
    """What JLC has put up for the customer to confirm on each order of a batch (production files,
    placements), as the order page's confirm dialogs show it. Reading it confirms nothing."""
    return _with_session(lambda jlc: account.confirmations(jlc, batch))


@tool(LOCAL, "Save board photos")
def jlc_photos(batch: str) -> dict:
    """Save JLC's finished-board photos and X-ray images of an assembly batch to the local data folder;
    returns the file paths (open them with an image-capable tool to look)."""
    return _with_session(lambda jlc: account.photos(jlc, batch))


@tool(READ, "Assembly parts as charged")
def jlc_bom(batch: str) -> dict:
    """The parts JLC bought and placed for each assembly order in a batch: designators, LCSC code,
    basic or extended, quantity bought, unit price and line total."""
    return _with_session(lambda jlc: account.bom(jlc, batch))


@tool(READ, "Invoice data")
def jlc_invoice(batch: str) -> Any:
    """The commercial invoice data JLC holds for a paid batch."""
    return _with_session(lambda jlc: account.invoice(jlc, batch))


# --- messages and changes --------------------------------------------------------------------

@tool(READ, "Messages")
def jlc_messages(limit: int = 20, unread_only: bool = False) -> dict:
    """JLC's messages to the account (engineering questions, notices), listed without opening them, so
    none is marked read: unread counts, and each message's id, time, order, kind, read flag and title.
    Read one in full with jlc_message."""
    return _with_session(lambda jlc: account.messages(jlc, limit, unread_only))


@tool(ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True),
      "Read one message")
def jlc_message(message_id: str) -> dict:
    """One message in full: title, time, order and text. Opening it marks it read on JLC, as the website
    does."""
    return _with_session(lambda jlc: account.message(jlc, message_id))


@tool(LOCAL, "What changed")
def jlc_changes() -> list[str]:
    """What changed on the account since this tool last ran, as sentences: new batches, status changes,
    production steps finished, new timeline entries, JLC waiting on the customer, supplement payments,
    tracking numbers, new messages. The first call records a baseline. It keeps its own snapshot, so it
    never hides events from the desktop alerts."""
    return watching.check("mcp-watch") or ["nothing changed since the last look"]


@tool(READ, "Recent alerts")
def jlc_alerts_log(limit: int = 50) -> list[str]:
    """The last events the scheduled desktop alerts recorded (when alerts are on), oldest first."""
    return watching.recent(limit)


# --- parts, money ----------------------------------------------------------------------------

@tool(READ, "Parts search")
def jlc_parts(keyword: str, limit: int = 10, page: int = 1) -> dict:
    """Search JLC's assembly parts library by keyword or part number: LCSC code (C...), model, package,
    maker, basic or extended library, stock, unit price, price tiers, min_order, reel_qty, and
    attributes, plus the catalogue's own purchase-quantity fields: minPurchaseNum (the minimum
    purchase quantity, i.e. the purchase start point), preMinPurchaseNum, leastPatchNumber (an
    unconfirmed purchase-multiple signal; 0 means no multiple), encapsulationNumber (the
    packaging/reel size), lossNumber, and shopMinPurchaseNum/shopMaxPurchaseNumber. An int is kept
    as-is -- 0 is a value -- while null or absent means the catalogue sent no data. Supports 1-based
    `page` pagination and returns {total, page, page_size, total_pages, parts}.
    Prefer basic parts: each extended part type adds a feeder fee to an assembly order."""
    return account.parts(None, keyword, limit, page=page)


@tool(READ, "Parts inventory")
def jlc_inventory(search: str = "", limit: int = 50, codes: list[str] | None = None) -> list[dict] | dict:
    """Read My Parts Lib stock held for this account. With no `codes`, searches by free text (`search`,
    `limit` 1 to 200) and returns rows with `in_stock` and pool counts (`private_stock`, `overseas_stock`,
    `post_stock`). With `codes` (1 to 20 unique exact uppercase C-codes), verifies the logged-in account
    does not change mid-batch and returns `{account_fingerprint, observed_at_utc, stock}`."""
    return account.query_inventory(search=search, limit=limit, codes=codes)


@tool(READ, "Parts orders")
def jlc_parts_orders(search: str = "", limit: int = 10) -> list[dict]:
    """Parts orders (parts bought into the account's library): each line's parts, quantities, payment,
    and whether they are in stock at JLC or still being bought, with due dates."""
    return _with_session(lambda jlc: account.parts_orders(jlc, search, limit))


@tool(READ, "Billing")
def jlc_billing(search: str = "", limit: int = 20) -> list[dict]:
    """Every payment by batch: amount, currency, status, date, and the separate payments inside a batch
    (supplements)."""
    return _with_session(lambda jlc: account.billing(jlc, search, limit))


@tool(READ, "Coupons")
def jlc_coupons() -> dict:
    """The account's coupons, and the offers in JLCONE's own coupon list (desktop-only ones included)."""
    return _with_session(account.coupons)


@tool(READ, "Cart")
def jlc_cart() -> list[dict]:
    """What is in the cart right now. Worth checking before an order: an old revision's files can sit
    there."""
    return _with_session(account.cart)


@tool(READ, "Wallet")
def jlc_wallet() -> dict:
    """The JLC wallet (JPay) balance and its movements, if the account has one."""
    return _with_session(account.wallet)


# --- quotes ----------------------------------------------------------------------------------

@tool(CHANGE, "Prepare a quote")
def jlc_quote(spec_path: str) -> dict:
    """Prepare an order in JLCONE's quote pages from an order spec (a JSON file next to the release
    files; see examples/jlc-order.example.json in the jlc-agent repository). Uploads the Gerbers (and
    the BOM and CPL for assembly) to JLC, sets every option the spec names, and reads back JLC's price,
    part matches and shortages and its placement preview, stopping with the reason at the first
    problem. It stops before Save to Cart: nothing is ordered or paid, and the user finishes the order
    in JLCONE. Takes a few minutes."""
    lines: list[str] = []
    report = prepare(Path(spec_path).expanduser().resolve(), log=lines.append)
    return {"summary": summary(report), "log": lines, "report": report}


@tool(READ, "Read JLC public Order Guide")
def jlc_rfq_order_guide(items: list[dict]) -> dict:
    """Read public JLC Order Guide attrition, assembly minimum, and displayed recommendation for 1 to 5
    items sequentially on one open https://jlcpcb.com/parts/componentSearch tab. Each item must have
    {code, mpn, boards, per_board, side} where code is an exact uppercase C-code, mpn is nonblank,
    boards and per_board are positive integers, and side is 'Single-Sided' or 'Double-Sided'.
    Returns {observed_at_utc, items}. Never edits any draft or account."""
    return rfq_attrition.read_order_guide(items)


@tool(READ, "Read an open parts RFQ draft")
def jlc_rfq_read() -> dict:
    """Read the already-open Parts Request Quote form without editing or opening a tab."""
    return rfq.read()


@tool(READ, "Preview parts RFQ draft changes")
def jlc_rfq_preview(parts: list[dict] | None = None, owned_rows: list[dict] | None = None,
                    remove_rows: list[dict] | None = None, clear_rows: list[dict] | None = None) -> dict:
    """Preview parts as [{code, quantity, target_price?, lead_days?}] (exact LCSC C-code, positive
    integer quantity, optional positive target_price up to 1000000 and integer lead_days 1..365)
    and/or remove_rows as [{row, code}] against the open draft. A remove_rows code may be empty:
    that targets the row by number alone, which is how an unresolved row (no code cell, left by a
    stopped apply) is removed. clear_rows as [{row}] blanks an unresolved row in place, making it
    reusable by the same preview's fill. Existing codes are refused unless explicitly declared in
    owned_rows as [{row, code}] using 1-based rows from jlc_rfq_read; an owned row without a parts
    entry is kept unchanged, so parts may be a pure delta of new codes. Every part code is
    live-checked against JLCPCB's SMT catalogue and reported per position in part_status:
    'catalog' (the form should resolve it), 'global_sourcing' (a Global Sourcing componentCode:
    the form will NOT resolve it -- decide: swap the code, remove the row, or skip the position),
    'not_in_smt_catalog' or 'not_found' (no exact catalogue match: same decision), 'unknown'
    (check failed, reason attached). A catalogue hit also carries advisory purchase signals in
    its part_status 'purchase' dict: min_purchase (the catalogue's confirmed minimum purchase
    quantity -- the purchase start point; a warning appears when the planned quantity is below
    it), least_patch (an unconfirmed purchase-multiple signal whose step start is unknown:
    reported only, never a verdict, never rounded; 0 means no multiple) and reel_qty (the
    packaging/reel size, not a step). The signals are advisory and never gate the plan or enter
    the digest. Show the plan and the statuses to the user; this tool edits nothing."""
    return rfq.preview(parts, owned_rows, remove_rows, clear_rows)


@tool(CHANGE, "Apply approved parts RFQ draft changes")
def jlc_rfq_apply_draft(parts: list[dict] | None = None, digest: str = "",
                        owned_rows: list[dict] | None = None,
                        remove_rows: list[dict] | None = None,
                        clear_rows: list[dict] | None = None) -> dict:
    """After user approval, apply the preview digest with identical parts, ownership, remove_rows,
    and clear_rows. May leave partial edits if the form changes or lookup fails. A part lookup that
    times out gets exactly one automatic page reload (E2E 2026-12-14: the form's JS can freeze
    after a long JLCONE uptime while the page still renders normally) and the remaining steps are
    replanned against the reloaded page -- a recovery the report marks recovered: true /
    self_heal. A stop in the part lookup phase still adds a hint naming the exact row and code
    that never resolved plus the recovery payloads (remove_rows with an empty code, or
    clear_rows), and the hint's cause follows the code's catalogue route: a 'catalog' code points
    at the frozen page, a Global Sourcing code at the namespace -- inspect the report instead of
    retrying blindly. Never submits the RFQ. The user reviews and submits manually if they
    choose."""
    return rfq.apply_draft(parts, digest, owned_rows, remove_rows, clear_rows)


@tool(READ, "Read parts RFQ submission history")
def jlc_rfq_history(limit: int = 20, page: int = 1, search: str = "") -> dict:
    """Read past Parts Request Quote (purchase order) submissions for this account, with 1-based
    `page` pagination (`limit` 1 to 100) and optional `search` keyword."""
    return account.rfq_history(None, limit=limit, page=page, search=search)


@tool(READ, "Search Global Sourcing parts or list providers")
def jlc_global_search(keyword: str = "", providers: list[str] | None = None, limit: int = 10,
                      page: int = 1) -> dict:
    """Search JLCPCB Global Sourcing across selected provider IDs (or all available providers when
    omitted), with 1-based `page` pagination (`limit` 1 to 50). Pass `keyword=""` to list all
    available distributors without searching. Returns {total, page, page_size, total_pages, providers, parts};
    each offer carries `route` ("global_sourcing": its componentCode comes from the Global Sourcing
    namespace, NOT JLCPCB's SMT catalogue), provider `stock`, sourcing and price details. The Parts
    Request Quote form resolves only SMT catalogue codes, so an offer's code may be unfillable in an
    RFQ draft: verify it with jlc_parts, or read jlc_rfq_preview's part_status, before planning such
    a code into a draft."""
    return rfq_global.search_global(None, keyword, providers_list=providers, limit=limit, page=page)


@tool(READ, "Read BOM Tool results or list uploaded BOM files")
def jlc_bom_tool_read(bom_id: str | None = None, boards: int = 5, only_unmatched: bool = False,
                      list_files: bool = False, limit: int = 20, page: int = 1) -> dict:
    """Read BOM Tool match results for `bom_id` (or the currently open BOM Tool tab when omitted) for
    `boards` boards (1 to 100000). Pass `list_files=True` (or omit `bom_id` when no BOM Tool tab is
    open) to list uploaded BOM Tool files (`limit` 1 to 100, 1-based `page`) and detect `active_bom_id`."""
    return rfq_global.bom_read(
        None,
        bom_id=bom_id,
        boards=boards,
        only_unmatched=only_unmatched,
        list_files=list_files,
        limit=limit,
        page=page,
    )


@tool(CHANGE, "Match a BOM Tool row to a Global Sourcing or JLCPCB part")
def jlc_bom_tool_match(
    bom_row_id: str,
    source: Literal["global", "jlcpcb"],
    code: str | None = None,
    mpn: str | None = None,
    maker: str | None = None,
    provider: str | None = None,
    provider_part: str | None = None,
    source_part_id: str | None = None,
    description: str | None = None,
    bom_id: str | None = None,
    boards: int = 5,
) -> dict:
    """Match a BOM Tool row (`bom_row_id`) to a Global Sourcing offer (`source="global"`, requiring
    `provider`, `provider_part`, `mpn`, `maker`, optional `code` and `source_part_id`) or a JLCPCB
    library part (`source="jlcpcb"`, requiring exact uppercase `code` and `mpn`, optional
    `description`), verify the update on readback, and best-effort refresh the open BOM Tool tab."""
    return rfq_global.bom_match_part(
        None,
        bom_row_id=bom_row_id,
        source=source,
        bom_id=bom_id,
        boards=boards,
        code=code,
        mpn=mpn,
        maker=maker,
        provider=provider,
        provider_part=provider_part,
        source_part_id=source_part_id,
        description=description,
    )


@tool(CHANGE, "Check placements against JLC's footprints")
def jlc_cpl_check(board: str, cpl: str, bom: str | None = None, footprints: list[str] | None = None,
                  fetch: bool = False, refs: list[str] | None = None, pad_alias: list[str] | None = None,
                  out: str | None = None) -> dict:
    """Check a CPL's rotations and anchors against JLC's own footprints and write a corrected CPL beside it
    (or at `out`). For each placed part with an LCSC number (from `bom`, a JLC BOM, or the board's LCSC
    fields), the board's pads are fitted onto the pads of JLC's footprint for that number over the four
    right angles, by pad number; a part whose fit needs a turn or an anchor shift is corrected. Bottom-side
    parts are fitted in JLC's bottom view. `footprints` are folders of .kicad_mod files with an 'LCSC Part'
    property (easyeda2kicad's output); `fetch` runs easyeda2kicad for missing ones (it must be installed).
    Works offline and needs no JLCONE. The corrected CPL is a proposal: JLC's placement preview decides,
    and jlc_quote compares JLC's imported placements with the CPL it sends."""
    base = Path(cpl).expanduser().resolve()
    report = orient.check(Path(board).expanduser().resolve(), base, Path(bom).expanduser().resolve() if bom else None,
                          [Path(f).expanduser().resolve() for f in footprints or []], fetch, refs,
                          orient.parse_alias(pad_alias or []))
    written = orient.write_cpl(report, Path(out).expanduser().resolve() if out else orient.default_out(base))
    report = dict(orient.public(report), corrected_cpl=str(written))
    return {"summary": orient.summary(report), "report": report}


@tool(CHANGE, "Check a board before ordering")
def jlc_preflight(spec_path: str, board: str | None = None, fetch: bool = False, footprints: list[str] | None = None,
                  pad_alias: list[str] | None = None, stock: bool = False, boards: int | None = None,
                  drc: bool = False) -> dict:
    """Run every check before a board is ordered at JLC, from the order spec jlc_quote takes (and the files it
    names) and the routed board (.kicad_pcb, strongly advised): the last quote was built from these files;
    the BOM and CPL name the same parts with LCSC numbers; the CPL is this board's and places every part as
    JLC's own footprint needs; the via option covers the smallest plated hole; stack-up and impedance control
    for RF nets; Material Type named last; vias in pasted pads filled and capped; a surface finish chosen;
    assembly side and quantities; the impedance note; edge rails under 70 mm. `stock` reads live stock
    through JLCONE for `boards` boards; `drc` runs KiCad's DRC with kicad-cli (as saved and refilled).
    Returns one line per check (PASS, WARN, FAIL, INFO) with what it found and why the check exists. A FAIL
    is fixed, or accepted by the user by name, before ordering. Nothing is uploaded."""
    options = dict(board=Path(board).expanduser().resolve() if board else None, fetch=fetch,
                   footprints=[Path(f).expanduser().resolve() for f in footprints or []],
                   pad_alias=orient.parse_alias(pad_alias or []), stock_boards=boards, drc=drc)
    spec = Path(spec_path).expanduser().resolve()
    if stock:
        with Session() as jlc:
            report = preflight.run(spec, stock_lookup=preflight.jlcone_stock(jlc), **options)
    else:
        report = preflight.run(spec, **options)
    return {"summary": preflight.summary(report), "report": report}


# --- everything else -------------------------------------------------------------------------

@tool(READ, "Search JLC's API")
def jlc_endpoints(words: list[str] | None = None, kind: str | None = None, usage: bool = False,
                  limit: int = 50) -> dict:
    """Search the catalogue of every API call JLC's own web pages make (about a thousand) by words that
    must all appear in the path, e.g. ["smt", "wip"]. kind: "read" (jlc_api can call it), "write"
    (jlc_api_write) or "blocked" (payments and ordering, never callable). usage=True adds up to three
    minified snippets of how JLC's pages call each one, which show its arguments. The first call builds
    the catalogue from JLC's current front-end code (needs Node.js; about a minute)."""
    entries = catalog.load(log=lambda line: None)["endpoints"]
    found = catalog.search(entries, words or [], kind)
    shown = [e if usage else {k: v for k, v in e.items() if k != "usage"} for e in found[:limit]]
    return {"matching": len(found), "of": len(entries), "endpoints": shown}


def _call(method: str, path: str, body: Any, query: dict | None, form: bool, write: bool,
          save_to: str | None = None) -> Any:
    path = api_path(path)
    gate(path, write)  # refuse before connecting; the session checks again
    with Session() as jlc:
        if save_to:
            data, kind = jlc.download(method, path, body, query, form, write)
            target = Path(save_to).expanduser().resolve()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            return {"saved": str(target), "bytes": len(data), "type": kind}
        return jlc.api(method, path, body, query, write, form)


@tool(READ, "Call a JLC read endpoint")
def jlc_api(method: str, path: str, body: Any = None, query: dict[str, str] | None = None, form: bool = False,
            save_to: str | None = None) -> Any:
    """Call any JLC site endpoint that only reads, through JLCONE's logged-in page (find it with
    jlc_endpoints). path: the part after /api, e.g. /overseas-core-platform/orderCenter/selectPersonBatch.
    method: GET or POST (the site reads with POST too). body: the JSON body. query: URL parameters.
    form: send the body form-encoded, as a few endpoints want. save_to: write a file response (image,
    PDF, zip) to this local path instead of returning JSON. Returns the response's data. Calls that
    change the account are refused here (see jlc_api_write)."""
    if classify(api_path(path)) == "write":
        raise JlcError(f"{path.split('?')[0]} changes the account; if the user asked for that change, "
                       "use jlc_api_write")
    return _call(method.upper(), path, body, query, form, write=False, save_to=save_to)


@tool(WRITE, "Change the JLC account")
def jlc_api_write(method: str, path: str, body: Any = None, query: dict[str, str] | None = None,
                  form: bool = False) -> Any:
    """Call a JLC endpoint that changes the account: answer an engineering question, confirm production
    files, claim a coupon, cancel an unpaid order, and so on. Only for a change the user asked for in
    this conversation, after showing them exactly what will be sent. Every call is logged locally with
    its body. Paying, checking out, creating orders, withdrawals and refunds are refused whatever the
    arguments."""
    return _call(method.upper(), path, body, query, form, write=True)


@tool(CHANGE, "Trace JLCONE traffic")
def jlc_trace(seconds: float = 30, match: str | None = None, open_url: str | None = None) -> dict:
    """Record the API calls JLCONE's pages make for `seconds`: while the user does something once in the
    app, or after opening open_url (a jlcpcb.com URL) in JLCONE. Returns each call's method, path, what
    was sent and a preview of the answer; the full record goes to a local file. The way to learn an
    endpoint's exact arguments before calling it. match limits it to tabs whose URL contains it."""
    return trace(seconds, match, show=lambda line: None, open_url=open_url)


server = build_server("full")


def main(argv: list[str] | None = None, *, profile: str | None = None) -> None:
    if profile is None:
        parser = argparse.ArgumentParser(prog="jlc-agent-mcp", description="Run the jlc-agent MCP server.")
        parser.add_argument(
            "--profile",
            choices=PROFILES,
            default=os.environ.get("JLC_MCP_PROFILE", "full"),
            help="Tool profile: 'full' (all tools, default) or 'rfq' (focused RFQ, Global Sourcing, and BOM Tool).",
        )
        args = parser.parse_args(argv)
        selected = args.profile
    else:
        selected = profile
    build_server(selected).run("stdio")


if __name__ == "__main__":
    main()
