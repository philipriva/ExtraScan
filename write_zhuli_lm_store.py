#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zhuli L/M → QQscan L/M from the OHLCV Store (store mode, RAW basis).

New dispatch-only writer (claim 2026-12-08, Tier 2). The legacy Yahoo writer
write_zhuli_lm.py is NOT modified and stays as the fallback.

* Data: OHLCV Store via cdef_store_source (manifest session >= target, md5
  checked, fail-closed). RAW price basis = store bars as written (split-adjusted
  only, never dividend-scaled; adj_close ignored). ZERO Yahoo bulk: tickers
  absent from the store are NOT filled from Yahoo — they simply are not
  screened (counted as ``store_absent``).
* Formula / filters: imported unchanged from write_zhuli_lm (sma_cn,
  zhuli_bull_bear_series, zhuli_cross_up, normalize_ohlcv, daily_filters_ok,
  to_weekly W-FRI, drop_forming_weekly). Constants: close>$5, vol>300k,
  close>EMA200, >=220 daily bars, >=40 weekly bars, mcap>$100M.
  M = daily bull crosses above bear (prev bull<=bear, last bull>bear).
  L = same cross on W-FRI weekly bars, forming week dropped.
* Universe: run_extrascan.universe_us_ex_etf_fund (US ex-ETF/fund), or
  --universe-file.
* Market cap = shares x raw store close, only on technical hits. The shares
  source is an OPEN SPEC QUESTION; until it is decided, --mcap-shares-source
  defaults to ``unset`` which BLOCKS (never writes) — see README of the PR.
* Freshness: same .90 gate as Daily/CDEF (fresh = screened symbols whose last
  bar == target session; denom = screened). Below .90 -> result=BLOCKED, no write.
* Write: QQscan!L (weekly) and QQscan!M (daily) ONLY, via sheets_writer.write_column
  (clears only that column, row-1 label kept, tickers from row 2). No other
  column / tab is touched (no header refresh of A/G/H/J). Read-back verified.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Optional

import pandas as pd

import cdef_store_source as css
import write_zhuli_lm as z
from marketdata import bar_date, drop_forming, format_status, freshness_ok, last_complete_us_session_date

DEFAULT_SHEET_ID = z.DEFAULT_SHEET_ID
TAB_QQ = z.TAB_QQ
COL_L, COL_M = "L", "M"
MIN_FRESH = 0.90
MCAP_SOURCES = ("unset", "yahoo_shares")


# ------------------------------------------------------------------ data ----
def _no_yahoo_fill(symbols, expected):
    """Zero Yahoo bulk: absent store tickers stay absent."""
    return {}, None


def weekly_bars(d: pd.DataFrame, asof: Optional[date]) -> pd.DataFrame:
    """W-FRI weekly bars with the forming week dropped.

    Live (asof None): write_zhuli_lm.drop_forming_weekly (wall clock, Fri 16:00 ET).
    Dry-run --asof: same rule evaluated at the asof session close — the last
    W-FRI bar is dropped when asof < that Friday.
    """
    w = z.to_weekly(d)
    if asof is None:
        return z.drop_forming_weekly(w)
    if w is None or w.empty:
        return w
    if asof < pd.Timestamp(w.index[-1]).date():
        return w.iloc[:-1]
    return w


def screen(frames: dict, syms: list[str], asof: Optional[date]) -> dict:
    cand_l, cand_m, bar_dates, closes = [], [], [], {}
    st = {"universe": len(syms), "loaded": 0, "norm_fail": 0, "filter_fail": 0, "screened": 0}
    for sym in syms:
        raw = frames.get(sym)
        if raw is None or not len(raw):
            continue
        st["loaded"] += 1
        if asof is not None:
            raw = raw[raw.index <= pd.Timestamp(asof)]
        d = z.normalize_ohlcv(raw)
        if d is None:
            st["norm_fail"] += 1
            continue
        d = drop_forming(d)
        if d is None or len(d) < z.MIN_DAILY_BARS:
            st["norm_fail"] += 1
            continue
        bar_dates.append(bar_date(d.index[-1]))
        if not z.daily_filters_ok(d):
            st["filter_fail"] += 1
            continue
        st["screened"] += 1
        hit = False
        if z.zhuli_cross_up(d):
            cand_m.append(sym)
            hit = True
        w = weekly_bars(d, asof)
        if w is not None and len(w) >= z.MIN_WEEKLY_BARS and z.zhuli_cross_up(w):
            cand_l.append(sym)
            hit = True
        if hit:
            closes[sym] = float(d["Close"].iloc[-1])  # RAW store close
    return {"cand_l": cand_l, "cand_m": cand_m, "bar_dates": bar_dates, "closes": closes, "stats": st}


# ------------------------------------------------------------------ mcap ----
def yahoo_shares(sym: str) -> Optional[float]:
    """Shares outstanding for ONE candidate (not a bulk price pull)."""
    try:
        import yfinance as yf

        fi = yf.Ticker(sym).fast_info
        sh = getattr(fi, "shares", None)
        if sh is None and hasattr(fi, "get"):
            sh = fi.get("shares")
        sh = float(sh) if sh is not None else None
        return None if sh is None or pd.isna(sh) or sh <= 0 else sh
    except Exception:
        return None


def mcap_filter(closes: dict[str, float], shares_fn: Callable[[str], Optional[float]]):
    """mcap = shares x raw close. Uses write_zhuli_lm.filter_mcap (retries, budget)."""
    lookup = lambda s: (lambda sh: None if sh is None else sh * closes[s])(shares_fn(s))
    return z.filter_mcap(sorted(closes), lookup=lookup)


# ----------------------------------------------------------------- write ----
def verify_column(ws_values: list[str], header: str, symbols: list[str]) -> bool:
    vals = [(v or "").strip() for v in ws_values]
    while vals and vals[-1] == "":
        vals.pop()
    return vals == [header] + list(symbols)


def write_and_verify(sa: str, sheet_id: str, hits_l: list[str], hits_m: list[str]) -> dict:
    from sheets_writer import QQSCAN_HEADERS, _client, write_column

    out = {}
    for col, hits in ((COL_L, hits_l), (COL_M, hits_m)):
        out[col] = write_column(sa, sheet_id, TAB_QQ, col, hits, header=QQSCAN_HEADERS[col])
    ws = _client(sa).open_by_key(sheet_id).worksheet(TAB_QQ)
    idx = {COL_L: 12, COL_M: 13}
    for col, hits in ((COL_L, hits_l), (COL_M, hits_m)):
        ok = verify_column(ws.col_values(idx[col]), QQSCAN_HEADERS[col], hits)
        out[f"verify_{col}"] = ok
    return out


# ------------------------------------------------------------------ main ----
def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Zhuli L/M (store, RAW) → QQscan L/M")
    p.add_argument("--sheet-id", default=os.environ.get("EXTRASCAN_SHEET_ID", DEFAULT_SHEET_ID))
    p.add_argument("--dry-run", action="store_true", help="Compute only; never write Sheet")
    p.add_argument("--asof", default="", help="YYYY-MM-DD target session (dry-run only)")
    p.add_argument("--store-dir", default="", help="local dir with manifest.json + shards (skip Drive download)")
    p.add_argument("--universe-file", default="", help="one symbol per line (default: universe_us_ex_etf_fund)")
    p.add_argument("--mcap-shares-source", choices=MCAP_SOURCES, default="unset",
                   help="shares source for mcap = shares x raw close (OPEN QUESTION; unset BLOCKS)")
    p.add_argument("--out-json", default="zhuli_store_result.json")
    a = p.parse_args(argv)

    sa = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    asof = date.fromisoformat(a.asof) if a.asof else None
    if asof is not None and not a.dry_run:
        print("ERROR: --asof is for dry-run only", file=sys.stderr)
        return 2
    if not a.dry_run and not sa:
        print("ERROR: set GOOGLE_SERVICE_ACCOUNT_JSON", file=sys.stderr)
        return 2
    expected = asof or last_complete_us_session_date()
    result = {"expected": expected.isoformat(), "data_source": "store", "basis": "raw", "dry_run": a.dry_run}

    def finish(rc: int, word: str, extra: str = "", fresh=0, denom=0) -> int:
        result["result"] = word
        print(format_status(session=expected, writer="ZhuliStore", fresh=fresh, denom=denom or 1,
                            yahoo=0, retry=0, stooq=0, result=word, extra=extra), flush=True)
        Path(a.out_json).write_text(json.dumps(result, indent=1, ensure_ascii=False, default=str))
        return rc

    # store (fail-closed)
    store_dir = Path(a.store_dir) if a.store_dir else Path("ohlcv_store_cache")
    try:
        if not a.store_dir:
            if not sa:
                raise css.StoreNotReady("GOOGLE_SERVICE_ACCOUNT_JSON not set (needed to read the store)")
            css.fetch_store(store_dir, css.default_folder_id(), sa)
        man = css.check_manifest(store_dir, expected)
    except css.StoreNotReady as exc:
        result["store_error"] = str(exc)
        print(f"BLOCKED (store not ready): {exc} — not written", file=sys.stderr, flush=True)
        return finish(3, "BLOCKED", "source=store store_not_ready")
    result["store"] = {k: man.get(k) for k in ("session", "built_utc", "rows", "universe", "fresh_frac")}

    if a.universe_file:
        syms = [s.strip() for s in Path(a.universe_file).read_text().split() if s.strip()]
    else:
        from run_extrascan import universe_us_ex_etf_fund
        syms = universe_us_ex_etf_fund()
    print(f"universe n={len(syms)} expected={expected}", flush=True)

    now = datetime.combine(expected, datetime.min.time()).replace(hour=23) if asof else None
    frames, sst = css.load_frames(syms, expected, store_dir, now=now, yahoo_fill=_no_yahoo_fill)
    sc = screen(frames, syms, asof)
    stats = dict(sc["stats"], store=sst.store, store_absent=sst.store_absent)
    ok_fresh, finfo = freshness_ok(list(sc["bar_dates"]), expected, MIN_FRESH)
    fresh_n, denom_n = int(finfo.get("fresh") or 0), int(finfo.get("screened") or 0)
    result.update(stats=stats, fresh=finfo, pre_mcap={"L": sc["cand_l"], "M": sc["cand_m"]})
    print(f"stats={stats} fresh={finfo}", flush=True)
    print(f"pre-mcap L={len(sc['cand_l'])} M={len(sc['cand_m'])}", flush=True)
    extra = f"source=store store={sst.store} absent={sst.store_absent} store_session={man.get('session')} basis=raw"
    if not ok_fresh or not denom_n:
        return finish(3, "BLOCKED", extra + " reason=freshness", fresh_n, denom_n)

    if a.mcap_shares_source == "unset":
        result["mcap"] = "shares source unset (open spec question)"
        print("BLOCKED (mcap shares source not decided) — not written", file=sys.stderr, flush=True)
        return finish(4, "BLOCKED", extra + " reason=mcap_source_unset", fresh_n, denom_n)
    cap_ok, minfo = mcap_filter(sc["closes"], yahoo_shares)
    result["mcap"] = minfo
    if not z.mcap_lookup_ok(minfo):
        return finish(4, "BLOCKED", extra + f" reason=mcap_lookup err={minfo.get('mcap_err')}", fresh_n, denom_n)
    keep = set(cap_ok)
    hits_l = sorted(s for s in sc["cand_l"] if s in keep)
    hits_m = sorted(s for s in sc["cand_m"] if s in keep)
    result.update(L=hits_l, M=hits_m)
    print(f"post-mcap L={len(hits_l)} M={len(hits_m)}", flush=True)
    extra += f" L={len(hits_l)} M={len(hits_m)}"

    if a.dry_run:
        return finish(0, "DRY_RUN", extra, fresh_n, denom_n)
    wr = write_and_verify(sa, a.sheet_id, hits_l, hits_m)
    result["write"] = wr
    if not (wr.get("verify_L") and wr.get("verify_M")):
        print(f"FAIL read-back mismatch: {wr}", file=sys.stderr, flush=True)
        return finish(5, "FAIL", extra + " reason=readback", fresh_n, denom_n)
    return finish(0, "WROTE", extra + " readback=ok", fresh_n, denom_n)


if __name__ == "__main__":
    raise SystemExit(main())
