"""Read the named account stock pools as evidence for RFQ planning."""
from __future__ import annotations

import datetime

from . import account, rfq
from .app import JlcError, Session
from .rfq import CODE

_POOL_FIELDS = ('privateStockCount', 'overseasStockCount', 'postStockCount')
MAX_CODES = 20


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def read_stock(session: Session, code: str) -> dict:
    """Read one exact C-code from the rows returned by account.inventory.

    Observed means one exact row with at least one named pool field and no
    malformed counts. Missing or null pools remain None; only nonnegative
    integers are accepted (no bools, floats, or numeric strings). All pools
    are None for missing, ambiguous, or invalid evidence. Inventory access
    errors propagate rather than being reported as missing stock.
    """
    result = {'code': code, 'status': 'invalid', **dict.fromkeys(_POOL_FIELDS)}
    if not isinstance(code, str) or not CODE.fullmatch(code):
        return result

    matches = [row for row in account.inventory(session, search=code) if row.get('code') == code]
    if not matches:
        return {**result, 'status': 'missing'}
    if len(matches) > 1:
        return {**result, 'status': 'ambiguous'}

    raw = matches[0].get('row')
    if not isinstance(raw, dict) or not any(field in raw for field in _POOL_FIELDS):
        return result
    counts = {field: raw.get(field) for field in _POOL_FIELDS}
    if any(count is not None and (type(count) is not int or count < 0) for count in counts.values()):
        return result
    return {**result, **counts, 'status': 'observed'}


def read_stock_batch(codes: list[str]) -> dict:
    """Read 1 to 20 unique exact C-codes in one session and verify the account never changes mid-batch."""
    if not isinstance(codes, list) or not 1 <= len(codes) <= MAX_CODES:
        raise JlcError(f'Stock read requires a list of 1 to {MAX_CODES} unique exact C-codes.')
    seen: set[str] = set()
    for code in codes:
        if not isinstance(code, str) or not CODE.fullmatch(code):
            raise JlcError(f'Invalid C-code {code!r}; expected an exact uppercase C-code.')
        if code in seen:
            raise JlcError(f'Duplicate C-code {code} in stock batch.')
        seen.add(code)

    with Session() as session:
        draft = rfq.Draft(session.target, session.cdp)
        account_fingerprint = draft.account()
        stock: dict[str, dict] = {}
        for code in codes:
            record = read_stock(session, code)
            if draft.account() != account_fingerprint:
                raise JlcError('Logged-in account changed while reading stock; discard this batch and recheck login.')
            stock[code] = record
    return {
        'account_fingerprint': account_fingerprint,
        'observed_at_utc': _utc_now(),
        'stock': stock,
    }
