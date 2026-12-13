"""Global Sourcing search and BOM Tool matching through JLCONE's logged-in session."""
from __future__ import annotations

import urllib.parse
from typing import Any

from .account import total_pages, when
from .app import Cdp, JlcError, Session, find_tabs
from .rfq import CODE

_PROVIDERS_PATH = "/overseas-smt-component-order-platform/v1/overseasSmtComponentOrder/componentSearch/selectShopProviders"
_FUZZY_SEARCH_PATH = "/overseas-smt-component-order-platform/v1/overseasSmtComponentOrder/componentSearch/shopComponentFuzzySearch"
_BOM_FILES_PATH = "/overseas-core-platform/bomMatchRecordController/getBomFileList"
_BOM_MATCH_RESULT_PATH = "/overseas-core-platform/bomMatchRecordController/getMatchResult"
_BOM_UPDATE_MATCH_PATH = "/overseas-core-platform/bomMatchRecordController/updateBomMatchDetail"

_NO_BOM_ID_ERROR = (
    "No BOM Tool tab is open and no bom_id was provided; "
    "open a BOM Tool result page or pass bom_id from jlc_bom_tool_read(list_files=True)."
)


def _bom_file_access_id(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url)
    if "/parts/bom-tool-res" not in parsed.path:
        return None
    values = urllib.parse.parse_qs(parsed.query).get("fileAccessId")
    if not values:
        return None
    bom_id = values[0].strip()
    return bom_id or None


def active_bom_id() -> str | None:
    """Return fileAccessId from an open JLCONE BOM Tool result tab, or None."""
    for target in find_tabs():
        bom_id = _bom_file_access_id(target.get("url") or "")
        if bom_id:
            return bom_id
    return None


def _bom_tab(bom_id: str) -> dict | None:
    tabs = find_tabs(lambda t: _bom_file_access_id(t.get("url") or "") == bom_id, require_ws=True)
    return tabs[0] if tabs else None


def _refresh_bom_ui(bom_id: str) -> bool:
    tab = _bom_tab(bom_id)
    if tab is None:
        return False
    try:
        with Cdp(tab["webSocketDebuggerUrl"]) as cdp:
            result = cdp.evaluate(
                '(async () => { if (!window.$nuxt?.$store?.dispatch) return false; '
                'await window.$nuxt?.$store?.dispatch?.("app/getMatchResult"); return true; })()',
                timeout=10,
            )
        return bool(result)
    except Exception:
        return False


def _validate_search_global(
    keyword: str,
    providers_list: list[str] | None,
    limit: int,
    page: int,
) -> tuple[str, list[str] | None]:
    if not isinstance(keyword, str):
        raise JlcError("keyword must be a string.")
    if type(limit) is not int or not 1 <= limit <= 50:
        raise JlcError("limit must be an integer from 1 to 50.")
    if type(page) is not int or page < 1:
        raise JlcError("page must be a positive integer.")
    cleaned_providers: list[str] | None = None
    if providers_list is not None:
        if (not isinstance(providers_list, list) or not providers_list
                or any(not isinstance(p, str) or not p.strip() for p in providers_list)):
            raise JlcError("providers must be a nonempty list of nonblank strings.")
        cleaned_providers = [p.strip() for p in providers_list]
    return keyword.strip(), cleaned_providers


def _validate_bom_files(limit: int, page: int) -> None:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise JlcError("limit must be an integer from 1 to 100.")
    if type(page) is not int or page < 1:
        raise JlcError("page must be a positive integer.")


def _validate_bom_read(
    bom_id: str | None,
    boards: int,
    only_unmatched: bool,
    list_files: bool,
    limit: int,
    page: int,
) -> str | None:
    if bom_id is not None and not isinstance(bom_id, str):
        raise JlcError("bom_id must be a string.")
    if type(boards) is not int or not 1 <= boards <= 100000:
        raise JlcError("boards must be an integer from 1 to 100000.")
    if type(only_unmatched) is not bool:
        raise JlcError("only_unmatched must be a boolean.")
    if type(list_files) is not bool:
        raise JlcError("list_files must be a boolean.")
    _validate_bom_files(limit, page)
    return bom_id.strip() or None if bom_id is not None else None


def _validate_bom_match_part(
    *,
    bom_row_id: str,
    source: str,
    bom_id: str | None,
    boards: int,
    code: str | None,
    mpn: str | None,
    maker: str | None,
    provider: str | None,
    provider_part: str | None,
    source_part_id: str | None,
    description: str | None,
) -> dict[str, Any]:
    if not isinstance(bom_row_id, str) or not bom_row_id.strip():
        raise JlcError("bom_row_id must be a nonblank string.")
    if source not in ("global", "jlcpcb"):
        raise JlcError("source must be 'global' or 'jlcpcb'.")
    if bom_id is not None and not isinstance(bom_id, str):
        raise JlcError("bom_id must be a string.")
    if type(boards) is not int or not 1 <= boards <= 100000:
        raise JlcError("boards must be an integer from 1 to 100000.")

    if source == "global":
        if not isinstance(provider, str) or not provider.strip():
            raise JlcError("provider must be a nonblank string for source='global'.")
        if not isinstance(provider_part, str) or not provider_part.strip():
            raise JlcError("provider_part must be a nonblank string for source='global'.")
        if not isinstance(mpn, str) or not mpn.strip():
            raise JlcError("mpn must be a nonblank string for source='global'.")
        if not isinstance(maker, str) or not maker.strip():
            raise JlcError("maker must be a nonblank string for source='global'.")
        if code is not None and (not isinstance(code, str) or not CODE.fullmatch(code)):
            raise JlcError(f"Invalid C-code {code!r}; expected an exact uppercase C-code.")
        if source_part_id is not None and not isinstance(source_part_id, str):
            raise JlcError("source_part_id must be a string or None.")
        return {
            "bom_row_id": bom_row_id.strip(),
            "bom_id": bom_id.strip() or None if bom_id is not None else None,
            "provider": provider.strip(),
            "provider_part": provider_part.strip(),
            "mpn": mpn.strip(),
            "maker": maker.strip(),
            "code": code,
            "source_part_id": source_part_id,
        }

    if not isinstance(code, str) or not CODE.fullmatch(code):
        raise JlcError(f"Invalid C-code {code!r}; source='jlcpcb' requires an exact uppercase C-code.")
    if not isinstance(mpn, str) or not mpn.strip():
        raise JlcError("mpn must be a nonblank string for source='jlcpcb'.")
    if description is not None and not isinstance(description, str):
        raise JlcError("description must be a string or None.")
    return {
        "bom_row_id": bom_row_id.strip(),
        "bom_id": bom_id.strip() or None if bom_id is not None else None,
        "code": code,
        "mpn": mpn.strip(),
        "description": description or "",
    }


def providers(jlc: Session) -> list[dict]:
    """List available Global Sourcing providers."""
    data = jlc.api("GET", _PROVIDERS_PATH)
    return [
        {"id": str(p["itemValue"]), "name": str(p.get("itemName") or p["itemValue"])}
        for p in (data or [])
        if isinstance(p, dict) and p.get("itemValue")
    ]


def search_global(
    jlc: Session | None,
    keyword: str = "",
    *,
    providers_list: list[str] | None = None,
    limit: int = 10,
    page: int = 1,
) -> dict:
    """Search JLCPCB Global Sourcing across selected or all providers, or list providers when keyword is empty.

    Every offer carries route 'global_sourcing': its componentCode comes from the Global Sourcing
    namespace, not JLCPCB's SMT catalogue, so the Parts Request Quote form will not resolve it.
    """
    cleaned_keyword, cleaned_providers = _validate_search_global(keyword, providers_list, limit, page)
    if jlc is None:
        with Session() as live:
            return search_global(live, cleaned_keyword, providers_list=cleaned_providers, limit=limit, page=page)
    if not cleaned_keyword:
        return {"providers": providers(jlc)}

    if cleaned_providers is None:
        available = providers(jlc)
        prov_ids = [p["id"] for p in available]
        if not prov_ids:
            raise JlcError("No Global Sourcing providers available.")
        prov_str = ",".join(prov_ids)
        used_providers = available
    else:
        prov_str = ",".join(cleaned_providers)
        used_providers = [{"id": p} for p in cleaned_providers]

    data = jlc.api(
        "POST",
        _FUZZY_SEARCH_PATH,
        {
            "provider": prov_str,
            "componentModelEn": cleaned_keyword,
            "currentPage": page,
            "pageSize": limit,
        },
    ) or {}

    parts = []
    for item in data.get("shopComponentSearchVoList") or []:
        if not isinstance(item, dict):
            continue
        offers = []
        for offer in item.get("shopComponentDetailsVos") or []:
            if not isinstance(offer, dict):
                continue
            offers.append({
                # route names the namespace `code` belongs to: a Global Sourcing componentCode
                # is NOT a JLCPCB SMT catalogue entry, so the RFQ form cannot resolve it
                # (E2E 2026-12-13: C36672940 looked like a normal code and hung the form's lookup).
                "provider": offer.get("provider"),
                "provider_part": offer.get("productCodeProvider"),
                "source_part_id": offer.get("sourcePartId"),
                "code": offer.get("componentCode"),
                "route": "global_sourcing",
                "mpn": offer.get("productCodeManufacturer"),
                "maker": offer.get("productGradePlateName"),
                "stock": offer.get("stock"),
                "min_order": offer.get("minOrderQuantity"),
                "packaging": offer.get("packagingList") or [],
                "lead_time": offer.get("deliveryTimeWayDays"),
                "attrition": offer.get("attrition"),
                "min_assembly": offer.get("leastNumber"),
                "paste_ok": offer.get("pasteFlag"),
                "eccn": offer.get("eccnCode"),
                "price_tiers": [
                    {
                        "min_qty": t.get("startNumber"),
                        "max_qty": t.get("endNumber"),
                        "price": t.get("productPrice"),
                    }
                    for t in (offer.get("componentPriceList") or [])
                    if isinstance(t, dict)
                ],
            })
        parts.append({
            "mpn": item.get("componentModelEn"),
            "maker": item.get("productGradePlateName"),
            "package": item.get("encapsulationModel"),
            "description": item.get("productDesc"),
            "offers": offers,
        })

    total = int(data.get("totalRow") or 0)
    current_page = int(data.get("currentPage") or page)
    pages_val = int(data.get("totalPage") or 0) or total_pages(total, limit)
    return {
        "total": total,
        "page": current_page,
        "page_size": limit,
        "total_pages": pages_val,
        "providers": used_providers,
        "parts": parts,
    }


def bom_files(jlc: Session | None, limit: int = 20, page: int = 1) -> dict:
    """List uploaded BOM Tool files and report any currently open BOM Tool tab."""
    _validate_bom_files(limit, page)
    if jlc is None:
        with Session() as live:
            return bom_files(live, limit=limit, page=page)
    data = jlc.api("GET", _BOM_FILES_PATH, query={"pageNum": page, "pageSize": limit}) or {}
    total = int(data.get("total") or 0)
    return {
        "active_bom_id": active_bom_id(),
        "total": total,
        "page": page,
        "page_size": limit,
        "total_pages": total_pages(total, limit),
        "files": [
            {
                "bom_id": r.get("bomMatchFileRecordAccessId"),
                "name": r.get("bomFileName"),
                "file_access_id": r.get("fileAccessId"),
                "created": when(r.get("createTime")),
                "manual_flag": bool(r.get("manualFlag")),
            }
            for r in (data.get("list") or [])
            if isinstance(r, dict)
        ],
    }


def bom_read(
    jlc: Session | None,
    bom_id: str | None = None,
    *,
    boards: int = 5,
    only_unmatched: bool = False,
    list_files: bool = False,
    limit: int = 20,
    page: int = 1,
) -> dict:
    """Read BOM Tool match results for `bom_id` (or open tab), or list uploaded BOM files."""
    cleaned_id = _validate_bom_read(bom_id, boards, only_unmatched, list_files, limit, page)
    if jlc is None:
        with Session() as live:
            return bom_read(
                live,
                cleaned_id,
                boards=boards,
                only_unmatched=only_unmatched,
                list_files=list_files,
                limit=limit,
                page=page,
            )
    if list_files:
        return bom_files(jlc, limit=limit, page=page)
    resolved_id = cleaned_id or active_bom_id()
    if not resolved_id:
        return {"bom_id": None, **bom_files(jlc, limit=limit, page=page)}

    data = jlc.api(
        "POST",
        _BOM_MATCH_RESULT_PATH,
        {"bomUuid": resolved_id, "patchNumber": boards, "showManualOnlyFlag": False},
    ) or {}

    jlc_stock = [r for r in (data.get("jlcStock") or []) if isinstance(r, dict)]
    jlc_buy = [r for r in (data.get("jlcBuy") or []) if isinstance(r, dict)]
    overseas = [r for r in (data.get("overseasShop") or []) if isinstance(r, dict)]
    not_select = [r for r in (data.get("notSelect") or []) if isinstance(r, dict)]
    not_match = [r for r in (data.get("notMatch") or []) if isinstance(r, dict)]

    not_matched = [
        {
            "bom_row_id": r.get("bomResultAccessId"),
            "comment": r.get("bomComponentModel"),
            "footprint": r.get("bomSpecification"),
            "designator": r.get("designator"),
            "qty_per_board": r.get("designatorNum"),
            "match_type": r.get("matchType"),
            "reason": r.get("unhandledReason"),
        }
        for r in not_match
    ]
    global_sourcing = [
        {
            "bom_row_id": r.get("bomResultAccessId"),
            "comment": r.get("bomComponentModel"),
            "footprint": r.get("bomSpecification"),
            "designator": r.get("designator"),
            "qty_per_board": r.get("designatorNum"),
            "code": r.get("componentCode"),
            "mpn": r.get("componentModel"),
            "maker": r.get("componentBrand"),
            "provider": r.get("provider"),
            "provider_part": r.get("productCodeProvider"),
            "source_part_id": r.get("sourcePartId"),
            "stock": (
                r.get("overseasShopNumber")
                if r.get("overseasShopNumber") is not None
                else r.get("overseasStockCount")
            ),
            "recommend_qty": r.get("recommendNumber"),
            "unit_price": r.get("unitPrice"),
            "lead_time": r.get("deliveryTimeWayDays"),
        }
        for r in overseas
    ]
    not_selected = [
        {
            "bom_row_id": r.get("bomResultAccessId"),
            "comment": r.get("bomComponentModel"),
            "footprint": r.get("bomSpecification"),
            "designator": r.get("designator"),
            "qty_per_board": r.get("designatorNum"),
            "match_type": r.get("matchType"),
            "reason": r.get("unhandledReason"),
            "code": r.get("componentCode"),
            "mpn": r.get("componentModel"),
        }
        for r in not_select
    ]

    result: dict[str, Any] = {
        "bom_id": resolved_id,
        "boards": boards,
        "counts": {
            "jlc_stock": len(jlc_stock),
            "jlc_buy": len(jlc_buy),
            "global_sourcing": len(overseas),
            "not_selected": len(not_select),
            "not_matched": len(not_match),
        },
        "not_matched": not_matched,
        "global_sourcing": global_sourcing,
        "not_selected": not_selected,
    }
    if not only_unmatched:
        jlc_matched = []
        for bucket_name, rows in (("jlc_stock", jlc_stock), ("jlc_buy", jlc_buy)):
            for r in rows:
                jlc_matched.append({
                    "bom_row_id": r.get("bomResultAccessId"),
                    "bucket": bucket_name,
                    "comment": r.get("bomComponentModel"),
                    "footprint": r.get("bomSpecification"),
                    "designator": r.get("designator"),
                    "qty_per_board": r.get("designatorNum"),
                    "code": r.get("componentCode"),
                    "mpn": r.get("componentModel"),
                    "maker": r.get("componentBrand"),
                    "library": r.get("componentLibraryType"),
                    "recommend_qty": r.get("recommendNumber"),
                    "unit_price": r.get("unitPrice"),
                    "private_stock": r.get("privateStockCount"),
                    "overseas_stock": r.get("overseasShopStockCount"),
                    "consign_stock": r.get("postStockCount"),
                })
        result["jlc_matched"] = jlc_matched
    return result


def bom_match_part(
    jlc: Session | None,
    *,
    bom_row_id: str,
    source: str,
    bom_id: str | None = None,
    boards: int = 5,
    code: str | None = None,
    mpn: str | None = None,
    maker: str | None = None,
    provider: str | None = None,
    provider_part: str | None = None,
    source_part_id: str | None = None,
    description: str | None = None,
) -> dict:
    """Match a BOM Tool row to a Global Sourcing or JLCPCB part and verify on readback."""
    cleaned = _validate_bom_match_part(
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
    resolved_id = cleaned["bom_id"] or active_bom_id()
    if not resolved_id:
        raise JlcError(_NO_BOM_ID_ERROR)
    if jlc is None:
        with Session() as live:
            return bom_match_part(
                live,
                bom_row_id=bom_row_id,
                source=source,
                bom_id=resolved_id,
                boards=boards,
                code=code,
                mpn=mpn,
                maker=maker,
                provider=provider,
                provider_part=provider_part,
                source_part_id=source_part_id,
                description=description,
            )
    row_id = cleaned["bom_row_id"]

    current = jlc.api(
        "POST",
        _BOM_MATCH_RESULT_PATH,
        {"bomUuid": resolved_id, "patchNumber": boards, "showManualOnlyFlag": False},
    ) or {}
    row = None
    for bucket in ("jlcStock", "jlcBuy", "overseasShop", "notSelect", "notMatch"):
        for candidate in current.get(bucket) or []:
            if isinstance(candidate, dict) and candidate.get("bomResultAccessId") == row_id:
                row = candidate
                break
        if row is not None:
            break
    if row is None:
        raise JlcError(f"BOM row {row_id} was not found in BOM {resolved_id}.")

    if source == "global":
        entry = {
            "matchType": 2,
            "provider": cleaned["provider"],
            "productCodeProvider": cleaned["provider_part"],
            "componentBrand": cleaned["maker"],
            "componentModel": cleaned["mpn"],
            "bomResultAccessId": row_id,
        }
        if cleaned["source_part_id"] is not None:
            entry["sourcePartId"] = cleaned["source_part_id"]
        if cleaned["code"] is not None:
            entry["componentCode"] = cleaned["code"]
    else:
        entry = {
            "matchType": 3,
            "componentCode": cleaned["code"],
            "commentIndex": row.get("bomComponentModel") or "",
            "footprintIndex": row.get("bomSpecification") or "",
            "bomResultAccessId": row_id,
            "describe": cleaned["description"],
            "componentModelEn": cleaned["mpn"],
        }

    jlc.api(
        "POST",
        _BOM_UPDATE_MATCH_PATH,
        {
            "updateStrategy": 4,
            "fileRecordAccessId": resolved_id,
            "updateBomDetailVoList": [entry],
            "loading": False,
        },
        write=True,
    )

    readback = bom_read(jlc, resolved_id, boards=boards, only_unmatched=False)
    target_bucket = "global_sourcing" if source == "global" else "jlc_matched"
    verified_row = next(
        (r for r in readback[target_bucket] if r.get("bom_row_id") == row_id),
        None,
    )
    if verified_row is None:
        if source == "global":
            raise JlcError(
                f"BOM row {row_id} was sent to JLCPCB (HTTP 200) but did not appear in global_sourcing on readback. "
                "JLCPCB's BOM Tool only promotes Global Sourcing matches whose componentCode exists in JLCPCB's SMT catalog."
            )
        raise JlcError(
            f"BOM row {row_id} was updated but did not appear in {target_bucket} on readback."
        )

    ui_refreshed = _refresh_bom_ui(resolved_id)
    return {
        "bom_id": resolved_id,
        "bom_row_id": row_id,
        "source": source,
        "matched": verified_row,
        "counts": readback["counts"],
        "ui_refreshed": ui_refreshed,
    }
