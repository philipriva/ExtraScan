#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read ExtraScan ETF/ALL tabs → QQscan G (ETF tickers ∪ holdings leaders) + H (ALL union).

G: whiteETF ∪ yellowETF ETF symbols always included, plus Schwab holdings
   that pass the yfinance filter → QQscan!G
H: whiteballALL ∪ yellowALL → QQscan!H (no holdings scrape)

Financial conditions match Philip's local script exactly — do not invent logic.
Does not touch QQscan A/J. Stops writing F (leaves prior F values uncleared).
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
import warnings
from datetime import date
from typing import Optional

warnings.simplefilter(action="ignore", category=FutureWarning)

try:
    import yfinance as yf
    import pandas as pd
except ImportError:
    print("缺少套件: pip install yfinance pandas", file=sys.stderr)
    sys.exit(1)

from sheets_writer import QQSCAN_HEADERS, write_column, _client
from marketdata import download_daily, format_status, last_complete_us_session_date, MIN_FRESH_FRAC

DEFAULT_SHEET_ID = "1FSOmey7ALHFuYXxZSgjZnjWA5zpmbiv48PWAJD_yYRk"
TAB_QQ = "QQscan"
ETF_TABS = ("yellowETF", "whiteETF")
ALL_TABS = ("yellowALL", "whiteballALL")

# Daily run_extrascan.rows_for stamps column C as "YYYY-MM-DD EOD ET" (no header).
_DAILY_ASOF_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})(?:\s+EOD\s+ET)?\s*$",
    re.IGNORECASE,
)


def parse_daily_asof(value: str) -> date | None:
    """Parse a Daily tab column-C stamp ('YYYY-MM-DD EOD ET' or ISO date)."""
    s = (value or "").strip()
    m = _DAILY_ASOF_RE.match(s)
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def session_from_asof_column(values: list[str] | None) -> tuple[date | None, str]:
    """One tab's column C → (unique session, status).

    status is 'ok', 'empty', 'missing', 'mixed', or 'unreadable'.
    values is None when the tab could not be read (missing / API error).
    """
    if values is None:
        return None, "missing"
    dates: list[date] = []
    for v in values:
        s = (v or "").strip()
        if not s:
            continue
        d = parse_daily_asof(s)
        if d is None:
            return None, "unreadable"
        dates.append(d)
    if not dates:
        return None, "empty"
    uniq = sorted(set(dates))
    if len(uniq) > 1:
        return None, "mixed"
    return uniq[0], "ok"


def evaluate_daily_session_gate(
    tab_asofs: dict[str, list[str] | None],
    expected: date,
) -> tuple[bool, str]:
    """Fail-closed check of Daily yellowALL / whiteballALL session vs expected.

    Returns (ok, log_line). Failures start with 'FAIL-CLOSED:'.
    A tab may be empty (0 hits) if the other tab has a unique matching date.
    Missing, mixed, unreadable, disagreeing, or both-empty → fail.
    """
    expected_s = expected.isoformat()
    parts: list[str] = []
    hard_fail = False
    sessions: list[date] = []
    for tab in ALL_TABS:
        sess, st = session_from_asof_column(tab_asofs.get(tab))
        if st == "ok" and sess is not None:
            sessions.append(sess)
            parts.append(f"{tab}={sess.isoformat()}")
        else:
            parts.append(f"{tab}={st}")
            if st != "empty":
                hard_fail = True
    detail = "; ".join(parts)

    def fail(session_label: str) -> tuple[bool, str]:
        return (
            False,
            f"FAIL-CLOSED: Daily session={session_label} expected={expected_s}; "
            f"not writing G/H ({detail})",
        )

    if hard_fail:
        return fail("unreadable")
    if not sessions:
        return fail("unreadable")
    uniq = sorted(set(sessions))
    if len(uniq) > 1:
        return fail("mixed")
    got = uniq[0]
    if got != expected:
        return fail(got.isoformat())
    return True, (
        f"Daily session gate PASS: session={got.isoformat()} expected={expected_s} "
        f"({detail})"
    )


def read_daily_asof_columns(
    sa_json: str, spreadsheet_id: str
) -> dict[str, list[str] | None]:
    """Read Daily ALL tabs' column C. Missing/unreadable tabs map to None."""
    gc = _client(sa_json)
    sh = gc.open_by_key(spreadsheet_id)
    out: dict[str, list[str] | None] = {}
    for tab in ALL_TABS:
        try:
            ws = sh.worksheet(tab)
            out[tab] = ws.col_values(3)
        except Exception as exc:
            print(f"Daily session gate: cannot read {tab}!C: {exc}", flush=True)
            out[tab] = None
    return out


def _read_col_a(sa_json: str, spreadsheet_id: str, tab: str) -> list[str]:
    gc = _client(sa_json)
    sh = gc.open_by_key(spreadsheet_id)
    try:
        ws = sh.worksheet(tab)
    except Exception:
        print(f"Tab missing: {tab}", flush=True)
        return []
    vals = ws.col_values(1)
    out: list[str] = []
    for v in vals:
        s = (v or "").strip().upper()
        if s:
            out.append(s)
    return out


def analyze_holdings(etf_symbol: str, symbols: list[str]) -> list[str]:
    if not symbols:
        return []

    cleaned_symbols = [s.replace("/", "-").replace(".", "-") for s in symbols]
    print(f"\n--- 正在分析 {etf_symbol} 的 {len(cleaned_symbols)} 隻成份股 ---", flush=True)

    results: list[str] = []
    batch_size = 15
    expected = last_complete_us_session_date()
    for i in range(0, len(cleaned_symbols), batch_size):
        batch = cleaned_symbols[i : i + batch_size]
        try:
            # period=max preserves ATH lookback (screening unchanged).
            frames, st = download_daily(batch, expected, period="max", batch_size=batch_size)
            acc = getattr(analyze_holdings, "dl_stats", None)
            if acc is not None:
                acc.append(st)
            if not frames:
                continue

            for symbol in batch:
                try:
                    df = frames.get(symbol)
                    if df is None or df.empty:
                        continue

                    close_data = df["Close"].dropna()

                    # 必須有足夠歷史天數 (至少 200 天供 EMA200 計算)
                    if len(close_data) < 200:
                        continue

                    current_price = close_data.iloc[-1]
                    all_time_high = close_data.max()

                    ema50 = close_data.ewm(span=50, adjust=False).mean().iloc[-1]
                    ema200 = close_data.ewm(span=200, adjust=False).mean().iloc[-1]

                    # === 核心量化條件交集 (已移除 9EMA/21EMA 與 TD Setup 1) ===
                    cond_long = (current_price > ema200) and (ema50 > ema200)  # 長線多頭排列
                    cond_ath = current_price >= (all_time_high * 0.90)  # 距離 ATH < 10%

                    if cond_long and cond_ath:
                        results.append(symbol)
                except Exception:
                    continue
        except Exception:
            continue

    return sorted(list(set(results)))


def scrape_etf_holdings(page, etf_symbol: str) -> list[str]:
    url = (
        "https://www.schwab.wallst.com/schwab/Prospect/research/etfs/schwabETF/"
        f"index.asp?type=holdings&symbol={etf_symbol}"
    )
    print(f"\n🚀 正在啟動抓取: {etf_symbol}", flush=True)

    all_symbols: list[str] = []
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        time.sleep(2)

        try:
            btn_60 = page.locator("a:text-is('60')").first
            if btn_60.is_visible(timeout=3000):
                btn_60.click()
                time.sleep(3)
        except Exception:
            pass

        page_num = 1
        while True:
            try:
                page.wait_for_selector("td", timeout=10000)
            except Exception:
                break

            rows = page.locator("tr").all()
            page_symbols: list[str] = []
            for row in rows:
                try:
                    cells = row.locator("td")
                    if cells.count() > 0:
                        symbol_text = cells.first.inner_text().strip()
                        if (
                            symbol_text
                            and symbol_text.isupper()
                            and 1 <= len(symbol_text) <= 5
                        ):
                            page_symbols.append(symbol_text)
                except Exception:
                    continue

            all_symbols.extend(page_symbols)
            print(f"  第 {page_num} 頁: 找到 {len(page_symbols)} 隻股票。", flush=True)

            next_clicked = False
            next_link = page.locator("a:has-text('Next')").filter(has_text="Next").first
            if next_link.count() > 0 and next_link.is_visible():
                is_disabled = next_link.evaluate(
                    "el => el.classList.contains('disabled') || el.hasAttribute('disabled')"
                )
                if not is_disabled:
                    next_link.click()
                    time.sleep(3)
                    next_clicked = True

            if not next_clicked:
                next_page_str = str(page_num + 1)
                num_link = page.locator(f"a:text-is('{next_page_str}')").first
                if num_link.count() > 0 and num_link.is_visible():
                    num_link.click()
                    time.sleep(3)
                    next_clicked = True

            if next_clicked:
                page_num += 1
            else:
                break

    except Exception as e:
        print(f"  ❌ 抓取 {etf_symbol} 失敗: {e}", flush=True)

    return list(set(all_symbols))


def write_all_union_h(sa: str, sheet_id: str, dry_run: bool) -> list[str]:
    """H = sorted unique whiteballALL ∪ yellowALL (stock Fund Flow hits)."""
    yellow = _read_col_a(sa, sheet_id, "yellowALL")
    white = _read_col_a(sa, sheet_id, "whiteballALL")
    union = sorted(set(yellow) | set(white))
    print(
        f"H source: yellowALL={len(yellow)} whiteballALL={len(white)} "
        f"union={len(union)}",
        flush=True,
    )
    if dry_run:
        print(f"dry-run H preview first 20: {union[:20]}", flush=True)
        return union
    n_h = write_column(sa, sheet_id, TAB_QQ, "H", union, header=QQSCAN_HEADERS["H"])
    print(f"QQscan H written n={n_h}", flush=True)
    return union


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(
        description="ETF holdings → QQscan G; ALL Fund Flow union → QQscan H"
    )
    p.add_argument(
        "--sheet-id",
        default=os.environ.get("EXTRASCAN_SHEET_ID", DEFAULT_SHEET_ID),
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Read tabs + scan; print results; do not write Sheet",
    )
    p.add_argument(
        "--etfs",
        default="",
        help="Comma-separated ETF override for G only (skip Sheet ETF tabs)",
    )
    p.add_argument(
        "--skip-h",
        action="store_true",
        help="Do not write column H (G only)",
    )
    p.add_argument(
        "--skip-g",
        action="store_true",
        help="Do not scrape/write column G (H only)",
    )
    p.add_argument(
        "--checkpoint-every",
        type=int,
        default=25,
        help="Write QQscan!G every N ETFs so a timeout keeps partial leaders (0=only at end)",
    )
    args = p.parse_args(argv)

    sa = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if not args.etfs and not sa:
        print("ERROR: set GOOGLE_SERVICE_ACCOUNT_JSON", file=sys.stderr)
        return 2
    if not args.dry_run and not sa:
        print("ERROR: set GOOGLE_SERVICE_ACCOUNT_JSON to write", file=sys.stderr)
        return 2

    # Fail-closed: Daily ALL tabs must carry the expected session before any G/H write.
    expected = last_complete_us_session_date()
    if sa:
        tab_asofs = read_daily_asof_columns(sa, args.sheet_id)
        ok, gate_msg = evaluate_daily_session_gate(tab_asofs, expected)
        print(gate_msg, file=(sys.stdout if ok else sys.stderr), flush=True)
        if not ok:
            return 4

    # --- Column H first (fast Sheets-only) ---
    if not args.skip_h:
        if not sa and not args.dry_run:
            print("ERROR: SA required for H", file=sys.stderr)
            return 2
        if sa:
            write_all_union_h(sa, args.sheet_id, args.dry_run)
        else:
            print("skip H: no SA in dry-run without Sheet read", flush=True)

    if args.skip_g:
        print("skip G requested; done", flush=True)
        return 0

    analyze_holdings.dl_stats = []
    expected = last_complete_us_session_date()

    # --- Column G: ETF holdings leaders ---
    if args.etfs.strip():
        etf_list = [
            s.strip().upper()
            for s in args.etfs.replace("，", ",").split(",")
            if s.strip()
        ]
        print(f"ETF override: {etf_list}", flush=True)
    else:
        yellow = _read_col_a(sa, args.sheet_id, "yellowETF")
        white = _read_col_a(sa, args.sheet_id, "whiteETF")
        etf_list = sorted(set(yellow) | set(white))
        print(
            f"From Sheet: yellowETF={len(yellow)} whiteETF={len(white)} "
            f"union={len(etf_list)} → {', '.join(etf_list) or '(none)'}",
            flush=True,
        )

    if not etf_list:
        print("No ETF symbols; clearing QQscan!G", flush=True)
        if not args.dry_run:
            n = write_column(sa, args.sheet_id, TAB_QQ, "G", [], header=QQSCAN_HEADERS["G"])
            print(f"QQscan G cleared n={n}", flush=True)
        return 0

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print(
            "缺少 playwright: pip install playwright && playwright install chromium",
            file=sys.stderr,
        )
        return 1

    # Always include the ETF tickers themselves in G (even if no holdings pass).
    all_leaders: set[str] = set(etf_list)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36"
            )
        )
        page = context.new_page()

        for i, etf in enumerate(etf_list, 1):
            symbols = scrape_etf_holdings(page, etf)
            leaders = analyze_holdings(etf, symbols)
            all_leaders.update(leaders)
            print(
                f"✅ [{i}/{len(etf_list)}] {etf} 掃描完成 leaders={len(leaders)} "
                f"unique_so_far={len(all_leaders)}",
                flush=True,
            )
            print("-" * 30, flush=True)
            every = int(args.checkpoint_every or 0)
            if every > 0 and (i % every == 0 or i == len(etf_list)):
                # Defer Sheet writes until the freshness gate at the end so a
                # stale Yahoo last bar cannot overwrite G mid-run.
                print(
                    f"checkpoint (local only) unique={len(all_leaders)} after {i}/{len(etf_list)} ETFs",
                    flush=True,
                )

        browser.close()

    leaders_sorted = sorted(all_leaders)
    etf_only = sorted(set(etf_list))
    holdings_only = sorted(all_leaders - set(etf_list))
    print(
        f"\n📊 QQscan G = ETF tickers ({len(etf_only)}) ∪ holdings leaders "
        f"({len(holdings_only)}) → unique {len(leaders_sorted)}",
        flush=True,
    )
    print(f"ETF tickers in G: {', '.join(etf_only) or '(none)'}", flush=True)
    print(f"Holdings leaders: {len(holdings_only)}", flush=True)
    for s in leaders_sorted[:50]:
        print(s, flush=True)
    if len(leaders_sorted) > 50:
        print(f"... +{len(leaders_sorted) - 50} more", flush=True)

    # Freshness across all downloaded holdings (full attempted-symbol denom).
    acc = getattr(analyze_holdings, "dl_stats", []) or []
    requested = sum(st.requested for st in acc)
    fresh_n = sum(st.fresh for st in acc)
    yahoo = sum(st.yahoo for st in acc)
    retry = sum(st.retry for st in acc)
    stooq = sum(st.stooq for st in acc)
    frac = (fresh_n / requested) if requested else 0.0
    fresh_ok = requested > 0 and frac >= MIN_FRESH_FRAC
    result_word = "BLOCKED" if not fresh_ok else ("DRY_RUN" if args.dry_run else "WROTE")
    print(
        format_status(
            session=expected,
            writer="ETFLeaders",
            fresh=fresh_n,
            denom=requested or 1,
            yahoo=yahoo,
            retry=retry,
            stooq=stooq,
            result=result_word,
        ),
        flush=True,
    )
    if not fresh_ok:
        print(
            f"BLOCKED (freshness < {MIN_FRESH_FRAC}): holdings fresh={fresh_n}/{requested} — G not written",
            file=sys.stderr,
            flush=True,
        )
        return 3

    if args.dry_run:
        print("dry-run OK (no Sheet write for G)", flush=True)
        return 0

    n_g = write_column(sa, args.sheet_id, TAB_QQ, "G", leaders_sorted, header=QQSCAN_HEADERS["G"])
    print(f"QQscan done G={n_g}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
