#!/usr/bin/env python3
"""
Fetch live HKJC football odds (HDC, HAD, HHA, HIL) and append the rows
to the existing Google Sheet HKJC_Odds_History.

The GraphQL endpoint is unofficial, schema-whitelisted, and may change.
HTTP and GraphQL errors fail clearly after retries.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

import requests

HKJC_GRAPHQL_URL = "https://info.cld.hkjc.com/graphql/base/"
HKT = timezone(timedelta(hours=8))
SHEETS_SPREADSHEET_ID = "1ib79ZHnA9IdrGVpCtTQ0YV2HKsYjJesjxCg9ZyADKvU"
SHEETS_TAB = "HKJC_Odds_History"
SHEETS_SCOPES = ("https://www.googleapis.com/auth/spreadsheets",)
CSV_FIELDS = (
    "fetched_at_hkt",
    "match_id",
    "front_end_id",
    "match_date",
    "kick_off_time",
    "match_status",
    "tournament_code",
    "tournament_ch",
    "tournament_en",
    "home_team_ch",
    "home_team_en",
    "away_team_ch",
    "away_team_en",
    "odds_type",
    "odds_type_ch",
    "inplay",
    "condition",
    "selection_ch",
    "selection_en",
    "comb_str",
    "current_odds",
    "comb_status",
    "offer_early_settlement",
    "pool_status",
    "pool_update_at",
)
SECRET_NEEDLES = (
    "access_token",
    "refresh_token",
    "client_secret",
    "private_key",
    "Authorization",
    "GOOGLE_SERVICE_ACCOUNT_JSON",
)

# Allow-list: five major domestic leagues plus UCL/UEL when those matches are offered.
# Codes EPL/SFL/GSL/ISA/FFL are from live 2026-11-21 HKJC snapshots.
# UCL and UEC are the official HKJC leagueShortName values in the same codebook
# (wululoo/hkjc-odds-crawler 2019 notebook: UCL="UE Champions", UEC="UE Cup").
# UCL/UEL fixtures were absent from the Saturday snapshot, so name matching is
# also used and must not treat English/Australian Championship or Conference as hits.
ALLOWED_TOURNAMENT_CODES = frozenset(
    {
        "EPL",  # English Premier League / 英格蘭超級聯賽
        "SFL",  # Spanish Division 1 / La Liga / 西班牙甲組聯賽
        "GSL",  # German Division 1 / Bundesliga / 德國甲組聯賽
        "ISA",  # Italian Division 1 / Serie A / 意大利甲組聯賽
        "FFL",  # French Division 1 / Ligue 1 / 法國甲組聯賽
        "UCL",  # UEFA Champions League
        "UEC",  # UEFA Cup / Europa League
    }
)


def _norm_en(value: str) -> str:
    return " ".join((value or "").casefold().split())


def is_allowed_tournament(code: str, name_en: str, name_ch: str) -> bool:
    code_u = (code or "").strip().upper()
    if code_u in ALLOWED_TOURNAMENT_CODES:
        return True
    en = _norm_en(name_en)
    ch = (name_ch or "").strip()
    if "conference" in en or "歐協" in ch or "歐洲協會" in ch:
        return False
    if "女子" in ch and ("歐洲聯賽冠軍" in ch or "歐冠" in ch or "歐霸" in ch or "歐羅巴" in ch):
        return False
    if "women" in en and ("champions league" in en or "europa league" in en):
        return False
    if "asian champions" in en or "afc champions" in en or "亞冠" in ch or "亞洲冠軍" in ch:
        return False
    if "champions league" in en or "歐洲聯賽冠軍盃" in ch or "歐冠" in ch:
        return True
    if "europa league" in en or "歐霸盃" in ch or "歐羅巴聯賽" in ch or "歐霸" in ch:
        return True
    return False


def filter_allowed_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    seen: Counter[str] = Counter()
    kept_counts: Counter[str] = Counter()
    dropped_counts: Counter[str] = Counter()
    name_only: set[tuple[str, str, str]] = set()
    for row in rows:
        code = (row.get("tournament_code") or "").strip() or "?"
        en = row.get("tournament_en") or ""
        ch = row.get("tournament_ch") or ""
        seen[code] += 1
        if is_allowed_tournament(code, en, ch):
            kept.append(row)
            kept_counts[code] += 1
            if code.upper() not in ALLOWED_TOURNAMENT_CODES:
                name_only.add((code, en, ch))
        else:
            dropped_counts[code] += 1
    log(f"[FILTER] seen={len(rows)} by_code={dict(sorted(seen.items()))}")
    log(f"[FILTER] kept={len(kept)} by_code={dict(sorted(kept_counts.items()))}")
    log(f"[FILTER] dropped={sum(dropped_counts.values())} by_code={dict(sorted(dropped_counts.items()))}")
    if name_only:
        log(f"[FILTER] kept by name (code not in allow-list): {sorted(name_only)}")
    return kept

# Official matchList query used by the current HKJC frontend / hkjc-api
# footballMatchesQuery. The endpoint whitelists query text; do not reformat.
# Source: https://github.com/alextsang1991-debug/hkjc-api/blob/master/src/query/footballMatchesQuery.ts
MATCH_LIST_QUERY = """\

query matchList($startIndex: Int, $endIndex: Int,$startDate: String, $endDate: String, $matchIds: [String], $tournIds: [String], $fbOddsTypes: [FBOddsType]!, $fbOddsTypesM: [FBOddsType]!, $inplayOnly: Boolean, $featuredMatchesOnly: Boolean, $frontEndIds: [String], $earlySettlementOnly: Boolean, $showAllMatch: Boolean) {
    matches(startIndex: $startIndex,endIndex: $endIndex, startDate: $startDate, endDate: $endDate, matchIds: $matchIds, tournIds: $tournIds, fbOddsTypes: $fbOddsTypesM, inplayOnly: $inplayOnly, featuredMatchesOnly: $featuredMatchesOnly, frontEndIds: $frontEndIds, earlySettlementOnly: $earlySettlementOnly, showAllMatch: $showAllMatch) {
      id
      frontEndId
      matchDate
      kickOffTime
      status
      updateAt
      sequence
      esIndicatorEnabled
      homeTeam {
        id
        name_en
        name_ch
      }
      awayTeam {
        id
        name_en
        name_ch
      }
      tournament {
        id
        frontEndId
        nameProfileId
        isInteractiveServiceAvailable
        code
        name_en
        name_ch
      }
      isInteractiveServiceAvailable
      inplayDelay
      venue {
        code
        name_en
        name_ch
      }
      tvChannels {
        code
        name_en
        name_ch
      }
      liveEvents {
        id
        code
      }
      featureStartTime
      featureMatchSequence
      poolInfo {
        normalPools
        inplayPools
        sellingPools
        ntsInfo
        entInfo
        definedPools
      }
      runningResult {
        homeScore
        awayScore
        corner
        homeCorner
        awayCorner
      }
      runningResultExtra {
        homeScore
        awayScore
        corner
        homeCorner
        awayCorner
      }
      adminOperation {
        remark {
          typ
        }
      }
      foPools(fbOddsTypes: $fbOddsTypes) {
        id
        status
        oddsType
        instNo
        inplay
        name_ch
        name_en
        updateAt
        expectedSuspendDateTime
        lines {
          lineId
          status
          condition
          main
          combinations {
            combId
            str
            status
            offerEarlySettlement
            currentOdds
            selections {
              selId
              str
              name_ch
              name_en
            }
          }
        }
      }
    }
  }
"""

# Valid per-page odds-type lists the endpoint accepts (bet.hkjc.com page switch).
# A custom mix such as HDC+HAD+HHA+HIL is rejected with
# "Invalid queration arguments".
ODDS_TYPE_PAGES: dict[str, tuple[str, ...]] = {
    "HAD": ("HAD", "EHA"),
    "EHA": ("HAD", "EHA"),
    "HDC": ("HDC", "EDC"),
    "EDC": ("HDC", "EDC"),
    "HHA": ("HHA", "EHH"),
    "EHH": ("HHA", "EHH"),
    "HIL": ("HIL", "EHL"),
    "EHL": ("HIL", "EHL"),
}

DEFAULT_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "*/*",
    "Accept-Language": "zh-HK,zh-TW;q=0.9,zh;q=0.8,en-US;q=0.7,en;q=0.6",
    "Origin": "https://bet.hkjc.com",
    "Referer": "https://bet.hkjc.com/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/140.0.0.0 Safari/537.36"
    ),
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-site",
}


def log(msg: str) -> None:
    print(msg, flush=True)


def redact(err: str) -> str:
    lower = err.lower()
    if any(needle.lower() in lower for needle in SECRET_NEEDLES):
        return "[redacted error]"
    return err


def normalize_date(value: str | None) -> str | None:
    """Accept YYYY-MM-DD or YYYYMMDD; send the YYYYMMDD form the endpoint expects."""
    if not value:
        return None
    compact = value.strip().replace("-", "")
    if len(compact) != 8 or not compact.isdigit():
        raise ValueError(f"invalid date {value!r}; use YYYY-MM-DD or YYYYMMDD")
    return compact


def page_groups_for(odds_types: list[str]) -> list[tuple[str, ...]]:
    groups: list[tuple[str, ...]] = []
    seen: set[tuple[str, ...]] = set()
    for typ in odds_types:
        key = typ.strip().upper()
        if not key:
            continue
        group = ODDS_TYPE_PAGES.get(key)
        if group is None:
            raise RuntimeError(
                f"No known HKJC page combination for odds type {key}. "
                "The endpoint only accepts specific per-page lists "
                f"(for example HAD+EHA, HDC+EDC, HHA+EHH, HIL+EHL)."
            )
        if group not in seen:
            seen.add(group)
            groups.append(group)
    if not groups:
        raise RuntimeError("No odds types requested")
    return groups


def raise_for_hkjc_response(resp: requests.Response) -> None:
    if resp.status_code == 200:
        return
    body = (resp.text or "").strip().replace("\n", " ")
    if len(body) > 500:
        body = body[:500] + "..."
    raise RuntimeError(f"HKJC GraphQL HTTP {resp.status_code}: {redact(body)}")


def fetch_hkjc_matches(
    odds_types: list[str],
    start_date: str | None = None,
    end_date: str | None = None,
    featured_only: bool = False,
    inplay_only: bool = False,
    start_index: int = 1,
    end_index: int = 100,
    timeout: int = 20,
) -> list[dict[str, Any]]:
    """POST one whitelist-valid matchList request for a single page combination."""
    session = requests.Session()
    session.headers.update(DEFAULT_HEADERS)

    try:
        session.options(
            HKJC_GRAPHQL_URL,
            headers={
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
            timeout=timeout,
        )
    except requests.RequestException:
        pass

    variables = {
        "startIndex": start_index,
        "endIndex": end_index,
        "startDate": start_date,
        "endDate": end_date,
        "matchIds": None,
        "tournIds": None,
        "fbOddsTypes": odds_types,
        "fbOddsTypesM": odds_types,
        "inplayOnly": inplay_only,
        "featuredMatchesOnly": featured_only,
        "frontEndIds": None,
        "earlySettlementOnly": False,
        "showAllMatch": False,
    }

    payload = {
        "operationName": "matchList",
        "query": MATCH_LIST_QUERY,
        "variables": variables,
    }

    resp = session.post(HKJC_GRAPHQL_URL, json=payload, timeout=timeout)
    raise_for_hkjc_response(resp)
    try:
        data = resp.json()
    except json.JSONDecodeError as exc:
        raise RuntimeError("HKJC GraphQL returned non-JSON body") from exc

    if "errors" in data and data["errors"]:
        raise RuntimeError(
            f"HKJC GraphQL returned errors: {json.dumps(data['errors'], ensure_ascii=False)}"
        )

    matches = data.get("data", {}).get("matches")
    if matches is None:
        return []
    return matches


def fetch_all_odds_pages(
    requested_types: list[str],
    start_date: str | None = None,
    end_date: str | None = None,
    featured_only: bool = False,
    inplay_only: bool = False,
    retries: int = 3,
    page_pause: float = 2.0,
) -> list[dict[str, Any]]:
    """Fetch each required page combination and merge foPools by match id."""
    groups = page_groups_for(requested_types)
    merged: dict[str, dict[str, Any]] = {}
    for i, group in enumerate(groups):
        if i and page_pause > 0:
            time.sleep(page_pause)
        last_err: Exception | None = None
        matches: list[dict[str, Any]] = []
        for attempt in range(1, retries + 1):
            try:
                matches = fetch_hkjc_matches(
                    odds_types=list(group),
                    start_date=start_date,
                    end_date=end_date,
                    featured_only=featured_only,
                    inplay_only=inplay_only,
                )
                last_err = None
                break
            except Exception as exc:
                last_err = exc
                log(f"[Attempt {attempt}/{retries}] { '+'.join(group) }: {redact(str(exc))}")
                if attempt < retries:
                    time.sleep(2 * attempt)
        if last_err is not None:
            raise RuntimeError(
                f"Failed to fetch HKJC odds for { '+'.join(group) } "
                f"after {retries} attempts: {redact(str(last_err))}"
            ) from last_err
        log(f"[OK] page {'+'.join(group)} matches={len(matches)}")
        for match in matches:
            mid = str(match.get("id") or "")
            if not mid:
                continue
            if mid not in merged:
                merged[mid] = match
                continue
            existing_pools = list(merged[mid].get("foPools") or [])
            seen_ids = {pool.get("id") for pool in existing_pools}
            for pool in match.get("foPools") or []:
                if pool.get("id") in seen_ids:
                    continue
                existing_pools.append(pool)
                seen_ids.add(pool.get("id"))
            merged[mid]["foPools"] = existing_pools
    return list(merged.values())


def flatten_odds_rows(matches: list[dict[str, Any]], fetched_at_hkt: str) -> list[dict[str, Any]]:
    """Flatten nested matches -> foPools -> lines -> combinations -> selections into CSV rows."""
    rows: list[dict[str, Any]] = []
    for m in matches:
        match_id = m.get("id", "")
        front_end_id = m.get("frontEndId", "")
        match_date = m.get("matchDate", "")
        kick_off = m.get("kickOffTime", "")
        match_status = m.get("status", "")

        tourn = m.get("tournament") or {}
        tourn_code = tourn.get("code", "")
        tourn_ch = tourn.get("name_ch", "")
        tourn_en = tourn.get("name_en", "")

        home = m.get("homeTeam") or {}
        away = m.get("awayTeam") or {}
        home_ch = home.get("name_ch", "")
        home_en = home.get("name_en", "")
        away_ch = away.get("name_ch", "")
        away_en = away.get("name_en", "")

        pools = m.get("foPools") or []
        for pool in pools:
            odds_type = pool.get("oddsType", "")
            odds_type_ch = pool.get("name_ch", "")
            pool_inplay = pool.get("inplay", False)
            pool_status = pool.get("status", "")
            update_at = pool.get("updateAt", "")

            for line in pool.get("lines") or []:
                condition = line.get("condition", "")
                for comb in line.get("combinations") or []:
                    comb_str = comb.get("str", "")
                    current_odds = comb.get("currentOdds", "")
                    comb_status = comb.get("status", "")
                    early_settle = comb.get("offerEarlySettlement", False)

                    selections = comb.get("selections") or [{}]
                    for sel in selections:
                        rows.append(
                            {
                                "fetched_at_hkt": fetched_at_hkt,
                                "match_id": match_id,
                                "front_end_id": front_end_id,
                                "match_date": match_date,
                                "kick_off_time": kick_off,
                                "match_status": match_status,
                                "tournament_code": tourn_code,
                                "tournament_ch": tourn_ch,
                                "tournament_en": tourn_en,
                                "home_team_ch": home_ch,
                                "home_team_en": home_en,
                                "away_team_ch": away_ch,
                                "away_team_en": away_en,
                                "odds_type": odds_type,
                                "odds_type_ch": odds_type_ch,
                                "inplay": pool_inplay,
                                "condition": condition,
                                "selection_ch": sel.get("name_ch", ""),
                                "selection_en": sel.get("name_en", ""),
                                "comb_str": comb_str,
                                "current_odds": current_odds,
                                "comb_status": comb_status,
                                "offer_early_settlement": early_settle,
                                "pool_status": pool_status,
                                "pool_update_at": update_at,
                            }
                        )
    return rows


def write_csv(rows: list[dict[str, Any]], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(CSV_FIELDS))
        writer.writeheader()
        writer.writerows(rows)


def sheet_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    return str(value)


def sheets_service():
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if not raw:
        raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON is missing")
    try:
        info = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON is not valid JSON") from exc
    creds = service_account.Credentials.from_service_account_info(info, scopes=SHEETS_SCOPES)
    return build("sheets", "v4", credentials=creds, cache_discovery=False)


def normalize_header(values: list[Any]) -> list[str]:
    cells = [str(c).strip() for c in values]
    while cells and cells[-1] == "":
        cells.pop()
    return cells


def append_rows_to_sheet(service, rows: list[dict[str, Any]]) -> int:
    try:
        meta = (
            service.spreadsheets()
            .get(
                spreadsheetId=SHEETS_SPREADSHEET_ID,
                fields="spreadsheetId,properties.title,sheets.properties(title)",
            )
            .execute()
        )
    except Exception as exc:
        raise RuntimeError(
            f"HKJC_Odds_History sheet is missing or inaccessible: {redact(str(exc))}"
        ) from exc

    titles = [sheet.get("properties", {}).get("title") for sheet in (meta.get("sheets") or [])]
    if SHEETS_TAB not in titles:
        raise RuntimeError(f"Tab {SHEETS_TAB!r} is missing from HKJC_Odds_History")

    tab_range = f"'{SHEETS_TAB}'!A1:Y1"
    try:
        existing = (
            service.spreadsheets()
            .values()
            .get(spreadsheetId=SHEETS_SPREADSHEET_ID, range=tab_range)
            .execute()
        )
    except Exception as exc:
        raise RuntimeError(f"Failed to read HKJC_Odds_History header: {redact(str(exc))}") from exc

    first = (existing.get("values") or [[]])[0] if existing.get("values") else []
    header = list(CSV_FIELDS)
    payload: list[list[str]] = []
    if not normalize_header(first):
        payload.append(header)
    elif normalize_header(first) != header:
        raise RuntimeError(
            "HKJC_Odds_History header does not match the expected odds columns"
        )

    for row in rows:
        payload.append([sheet_cell(row.get(col, "")) for col in CSV_FIELDS])

    if not payload:
        log("[APPEND] sheet reachable; no new rows to append")
        return 0

    try:
        result = (
            service.spreadsheets()
            .values()
            .append(
                spreadsheetId=SHEETS_SPREADSHEET_ID,
                range=f"'{SHEETS_TAB}'!A1",
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={"values": payload},
            )
            .execute()
        )
    except Exception as exc:
        raise RuntimeError(f"Failed to append rows to HKJC_Odds_History: {redact(str(exc))}") from exc

    updated = int((result.get("updates") or {}).get("updatedRows") or 0)
    updated_range = (result.get("updates") or {}).get("updatedRange", "")
    log(f"[APPEND] rows={updated} range={updated_range} -> {SHEETS_TAB}")
    return updated


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch HKJC football odds (HDC, HAD, HHA, HIL) via GraphQL and append rows to the history Sheet."
    )
    parser.add_argument(
        "--odds-types",
        nargs="+",
        default=["HDC", "HAD", "HHA", "HIL"],
        help="HKJC bet type codes to fetch (default: HDC HAD HHA HIL).",
    )
    parser.add_argument("--start-date", default=None, help="Optional YYYY-MM-DD start date.")
    parser.add_argument("--end-date", default=None, help="Optional YYYY-MM-DD end date.")
    parser.add_argument("--featured-only", action="store_true", help="Fetch featured matches only.")
    parser.add_argument("--inplay-only", action="store_true", help="Fetch in-play matches only.")
    parser.add_argument(
        "--out-dir",
        default="./hkjc_odds_output",
        help="Directory to write CSV files (default: ./hkjc_odds_output).",
    )
    parser.add_argument(
        "--latest-name",
        default="hkjc_latest_odds.csv",
        help="Filename for the overwritten latest snapshot CSV (default: hkjc_latest_odds.csv).",
    )
    parser.add_argument("--retries", type=int, default=3, help="Number of retries on request error.")
    parser.add_argument(
        "--skip-upload",
        action="store_true",
        help="Write local CSVs only; skip appending to the history Sheet (for local proof).",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    now_hkt = datetime.now(HKT)
    fetched_at_str = now_hkt.strftime("%Y-%m-%d %H:%M:%S+08:00")
    stamp = now_hkt.strftime("%Y%m%d_%H%M")

    try:
        start_date = normalize_date(args.start_date)
        end_date = normalize_date(args.end_date)
    except ValueError as exc:
        log(f"[ABORT] {exc}")
        return 2

    try:
        matches = fetch_all_odds_pages(
            requested_types=args.odds_types,
            start_date=start_date,
            end_date=end_date,
            featured_only=args.featured_only,
            inplay_only=args.inplay_only,
            retries=args.retries,
        )
    except Exception as exc:
        log(f"[ABORT] {redact(str(exc))}")
        return 1

    fetched_rows = flatten_odds_rows(matches, fetched_at_str)
    rows = filter_allowed_rows(fetched_rows)
    out_dir = Path(args.out_dir)
    archive_path = out_dir / f"hkjc_odds_{stamp}.csv"
    latest_path = out_dir / args.latest_name
    try:
        write_csv(rows, archive_path)
        write_csv(rows, latest_path)
    except Exception as exc:
        log(f"[ABORT] Failed to write CSVs: {redact(str(exc))}")
        return 2

    if not archive_path.is_file() or not latest_path.is_file():
        log("[ABORT] CSV files were not written")
        return 2

    type_counts: dict[str, int] = {}
    for row in rows:
        typ = row.get("odds_type") or "?"
        type_counts[typ] = type_counts.get(typ, 0) + 1
    log(
        f"[{fetched_at_str}] Fetched {len(matches)} matches, "
        f"{len(fetched_rows)} odds rows, kept {len(rows)} allow-list rows "
        f"by_type={dict(sorted(type_counts.items()))} -> "
        f"{latest_path.name} (archived: {archive_path.name})"
    )

    if args.skip_upload:
        log("[SKIP] Sheet append skipped")
        return 0

    if not rows:
        log("[SYNC SUCCESS] no allow-list rows; Sheet append skipped")
        return 0

    try:
        service = sheets_service()
        appended = append_rows_to_sheet(service, rows)
    except Exception as exc:
        log(f"[ABORT] {redact(str(exc))}")
        return 2

    log(
        f"[SYNC SUCCESS] {fetched_at_str} matches={len(matches)} "
        f"fetched_rows={len(fetched_rows)} kept={len(rows)} appended={appended}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
