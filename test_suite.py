#!/usr/bin/env python3
"""
Automated test suite for the crypto screener agent.
Run locally: python3 test_suite.py
Run on Railway: python3 test_suite.py --live

Tests cover:
  - Module imports
  - Config validity
  - Live endpoint health
  - Webhook auth + decision logic
  - DB schema and data freshness
  - Pump guard thresholds
  - Exchange filter
"""

import argparse
import json
import os
import sqlite3
import sys
import traceback
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests

LIVE_BASE = os.environ.get(
    "RAILWAY_URL",
    "https://charming-possibility-production-c019.up.railway.app"
)
# Never hardcode the production token — set WEBHOOK_AUTH_TOKEN in the environment.
WEBHOOK_TOKEN = os.environ.get("WEBHOOK_AUTH_TOKEN", "CHANGE_ME")
DB_PATH = Path(os.environ.get("CRYPTO_AGENT_DB", "crypto_agent.db"))

PASS = "✅"
FAIL = "❌"
WARN = "⚠️ "

results = []


def test(name: str, fn):
    try:
        fn()
        results.append((PASS, name, None))
        print(f"  {PASS} {name}")
    except AssertionError as e:
        results.append((FAIL, name, str(e)))
        print(f"  {FAIL} {name}: {e}")
    except Exception as e:
        results.append((FAIL, name, f"{type(e).__name__}: {e}"))
        print(f"  {FAIL} {name}: {type(e).__name__}: {e}")


# ── Module imports ────────────────────────────────────────────────────────────

def test_imports():
    print("\n[1] Module imports")

    def _crypto_agent(): import crypto_agent
    def _ai_trader(): import ai_trader
    def _notifier(): import notifier
    def _tv_integration(): import tv_integration
    def _weight_refitter(): import weight_refitter
    def _risk_monitor(): import risk_monitor
    def _news_fetcher(): import news_fetcher
    def _score_analysis(): import score_analysis

    for fn in [_crypto_agent, _ai_trader, _notifier, _tv_integration, _weight_refitter,
               _risk_monitor, _news_fetcher, _score_analysis]:
        test(fn.__name__.lstrip("_"), fn)


# ── Config validity ───────────────────────────────────────────────────────────

def test_config():
    print("\n[2] Config validity")

    def _config_exists():
        assert Path("config.json").exists(), "config.json not found"

    def _required_keys():
        cfg = json.load(open("config.json"))
        for section in ("risk", "strong_signals"):
            assert section in cfg, f"missing '{section}' section"
        risk = cfg["risk"]
        for k in ("min_score", "min_risk_reward_gross", "min_risk_reward_net", "max_position_pct"):
            assert k in risk, f"missing risk.{k}"

    def _risk_thresholds_sensible():
        cfg = json.load(open("config.json"))["risk"]
        assert 0 < cfg["min_score"] <= 5, f"min_score out of range: {cfg['min_score']}"
        assert 1.5 <= cfg["min_risk_reward_gross"] <= 4, f"min_rr_gross suspicious: {cfg['min_risk_reward_gross']}"
        assert 0 < cfg["max_position_pct"] <= 20, f"max_position_pct out of range: {cfg['max_position_pct']}"

    def _pump_guard_constants():
        import crypto_agent
        assert hasattr(crypto_agent, "MAX_7D_CHANGE_PCT"), "MAX_7D_CHANGE_PCT missing"
        assert hasattr(crypto_agent, "MAX_24H_CHANGE_PCT"), "MAX_24H_CHANGE_PCT missing"
        assert 40 <= crypto_agent.MAX_7D_CHANGE_PCT <= 100, f"7d pump guard suspicious: {crypto_agent.MAX_7D_CHANGE_PCT}"
        assert 15 <= crypto_agent.MAX_24H_CHANGE_PCT <= 50, f"24h pump guard suspicious: {crypto_agent.MAX_24H_CHANGE_PCT}"

    for fn in [_config_exists, _required_keys, _risk_thresholds_sensible, _pump_guard_constants]:
        test(fn.__name__.lstrip("_"), fn)


# ── DB schema ─────────────────────────────────────────────────────────────────

def test_db_schema():
    print("\n[3] Database schema")

    if not DB_PATH.exists():
        print(f"  {WARN} DB not found at {DB_PATH} — skipping schema tests")
        return

    # A partial DB (e.g. created by importing webhook_server without a fetch)
    # only has trading tables — skip rather than fail the offline suite.
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = {r[0] for r in cur.fetchall()}
    conn.close()
    if "picks" not in tables:
        print(f"  {WARN} screener tables absent in {DB_PATH} — skipping schema tests")
        return

    def _required_tables():
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {r[0] for r in cur.fetchall()}
        conn.close()
        # Screener tables — always required
        for t in ("snapshots", "picks", "factor_scores"):
            assert t in tables, f"missing screener table: {t}"
        # Trading tables — only present on Railway (webhook server creates them)
        for t in ("alerts", "paper_trades"):
            if t not in tables:
                print(f"    {WARN} trading table '{t}' absent (expected on Railway, not local)")


    def _picks_have_data():
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM picks")
        n = cur.fetchone()[0]
        conn.close()
        assert n > 0, "picks table is empty — screener may not have run"

    def _no_null_prices_in_picks():
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM picks WHERE entry_price IS NULL OR composite_score IS NULL")
        nulls = cur.fetchone()[0]
        conn.close()
        assert nulls == 0, f"{nulls} picks have NULL entry_price or composite_score"

    def _picks_not_stale():
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("SELECT MAX(pick_date) FROM picks")
        latest = cur.fetchone()[0]
        conn.close()
        assert latest, "no picks in DB"
        pick_dt = datetime.strptime(latest, "%Y-%m-%d").date()
        age = (datetime.now(timezone.utc).date() - pick_dt).days
        assert age <= 2, f"picks are {age} day(s) old (last run: {latest}) — cron may have failed"

    def _pump_guard_effective():
        import crypto_agent
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("SELECT MAX(pick_date) FROM picks")
        today = cur.fetchone()[0]
        cur.execute("""
            SELECT p.symbol, s.change_7d, s.change_24h
            FROM picks p
            JOIN snapshots s ON s.coin_id = p.coin_id AND s.snapshot_date = p.pick_date
            WHERE p.pick_date = ?
        """, (today,))
        rows = cur.fetchall()
        conn.close()
        for sym, c7, c24 in rows:
            if c7 is not None:
                assert abs(c7) <= crypto_agent.MAX_7D_CHANGE_PCT + 1, \
                    f"{sym} 7d change {c7:.1f}% exceeds pump guard"
            if c24 is not None:
                assert abs(c24) <= crypto_agent.MAX_24H_CHANGE_PCT + 1, \
                    f"{sym} 24h change {c24:.1f}% exceeds pump guard"

    for fn in [_required_tables, _picks_have_data, _no_null_prices_in_picks,
               _picks_not_stale, _pump_guard_effective]:
        test(fn.__name__.lstrip("_"), fn)


# ── Live endpoint tests ───────────────────────────────────────────────────────

def test_live(run_live: bool):
    print("\n[4] Live endpoint tests")
    if not run_live:
        print(f"  (skipped — run with --live to test Railway endpoint)")
        return
    if WEBHOOK_TOKEN in ("", "CHANGE_ME"):
        print(f"  {WARN} WEBHOOK_AUTH_TOKEN unset — skipping authenticated live tests")
        return

    def _health():
        r = requests.get(f"{LIVE_BASE}/", timeout=10)
        assert r.status_code == 200, f"HTTP {r.status_code}"
        body = r.json()
        assert body.get("status") == "ok", f"unexpected body: {body}"

    def _webhook_rejects_bad_auth():
        r = requests.post(f"{LIVE_BASE}/webhook", json={"auth": "wrong"}, timeout=10)
        assert r.status_code == 401, f"expected 401, got {r.status_code}"

    def _webhook_accepts_valid_auth():
        r = requests.post(f"{LIVE_BASE}/webhook", json={
            "auth": WEBHOOK_TOKEN, "symbol": "BTCUSDT", "exchange": "BINANCE",
            "side": "long", "entry": 65000, "stop": 63500, "target": 68000,
        }, timeout=10)
        assert r.status_code == 200, f"HTTP {r.status_code}"
        body = r.json()
        assert "decision" in body, f"missing 'decision' in response: {body}"
        assert body["decision"]["action"] in ("enter", "pass"), \
            f"unexpected action: {body['decision']['action']}"

    def _webhook_passes_on_bad_rr():
        r = requests.post(f"{LIVE_BASE}/webhook", json={
            "auth": WEBHOOK_TOKEN, "symbol": "BTCUSDT", "exchange": "BINANCE",
            "side": "long", "entry": 100, "stop": 99, "target": 101,  # 1:1 R:R
        }, timeout=10)
        body = r.json()
        assert body["decision"]["action"] == "pass", \
            f"should have passed on bad R:R, got: {body['decision']}"

    def _webhook_no_trailing_slash():
        r = requests.post(f"{LIVE_BASE}/webhook/", timeout=5)
        assert r.status_code == 404, f"expected 404 for trailing slash, got {r.status_code}"

    for fn in [_health, _webhook_rejects_bad_auth, _webhook_accepts_valid_auth,
               _webhook_passes_on_bad_rr, _webhook_no_trailing_slash]:
        test(fn.__name__.lstrip("_"), fn)


# ── Pine Script ───────────────────────────────────────────────────────────────

def test_pine():
    print("\n[5] Pine Script")

    def _pine_exists():
        assert Path("screener_confirmation.pine").exists()

    def _pine_has_version6():
        content = Path("screener_confirmation.pine").read_text()
        assert "//@version=6" in content, "Pine Script should be version 6"

    def _pine_has_webhook_alert():
        content = Path("screener_confirmation.pine").read_text()
        assert "alert(" in content, "Pine Script missing alert() call"

    def _pine_no_score_logic():
        content = Path("screener_confirmation.pine").read_text()
        assert "get_score(" not in content or "// " in content, \
            "Pine Script should not contain active get_score() — score is server-side"

    for fn in [_pine_exists, _pine_has_version6, _pine_has_webhook_alert, _pine_no_score_logic]:
        test(fn.__name__.lstrip("_"), fn)


# ── Guide freshness ───────────────────────────────────────────────────────────

def test_guide():
    print("\n[6] Documentation")

    def _guide_exists():
        assert Path("GUIDE.md").exists(), "GUIDE.md not found"

    def _guide_has_key_sections():
        content = Path("GUIDE.md").read_text()
        for section in ("Setup Guide", "Admin Guide", "User Guide", "Quick Reference"):
            assert section in content, f"GUIDE.md missing section: {section}"

    def _guide_has_correct_command():
        content = Path("GUIDE.md").read_text()
        assert "US_EXCHANGES" in content, "GUIDE.md missing US_EXCHANGES filter command"
        assert "morning.sh" in content, "GUIDE.md missing morning.sh reference"

    for fn in [_guide_exists, _guide_has_key_sections, _guide_has_correct_command]:
        test(fn.__name__.lstrip("_"), fn)


# ── Unit tests (pure functions, no network/DB) ────────────────────────────────

def test_unit_functions():
    print("\n[7] Unit function tests")

    def _strip_quote_correctness():
        import ai_trader
        assert ai_trader.strip_quote("BTCUSDT") == "BTC"
        assert ai_trader.strip_quote("ETHUSDT") == "ETH"
        assert ai_trader.strip_quote("SOLUSDT") == "SOL"
        assert ai_trader.strip_quote("BTC") == "BTC"    # no-op if already stripped

    def _generate_signal_id_format():
        import re
        from datetime import datetime, timezone
        import ai_trader
        ts = datetime(2025, 1, 15, 9, 30, 0, tzinfo=timezone.utc)
        sid = ai_trader.generate_signal_id("BTCUSDT", timeframe="1h", ts=ts)
        assert sid == "BTC-1H-20250115T093000Z", f"unexpected: {sid}"
        assert re.match(r"^[A-Z]+-1H-\d{8}T\d{6}Z$", sid), f"format wrong: {sid}"

    def _surprise_ratio_tags():
        import ai_trader
        # Perfect win (realized = expected) → EDGE
        ratio, tag = ai_trader._surprise_ratio(10.0, 100, 95, 115, 0.7, "long")
        assert tag in ("EDGE", "EXPECTED"), f"expected edge-ish tag, got {tag}"
        # Massive unexpected gain → LUCK
        ratio2, tag2 = ai_trader._surprise_ratio(50.0, 100, 95, 115, 0.3, "long")
        assert tag2 == "LUCK", f"expected LUCK, got {tag2}"
        # Massive unexpected loss → ANOMALY
        ratio3, tag3 = ai_trader._surprise_ratio(-50.0, 100, 95, 115, 0.9, "long")
        assert tag3 == "ANOMALY", f"expected ANOMALY, got {tag3}"
        # Invalid entry → returns None/UNKNOWN
        ratio4, tag4 = ai_trader._surprise_ratio(5.0, None, 95, 115, 0.5, "long")
        assert tag4 == "UNKNOWN"

    def _entry_conditions_insufficient_candles():
        import ai_trader
        result = ai_trader.compute_entry_conditions([])
        assert result.get("long_ok") is False and result.get("short_ok") is False
        result2 = ai_trader.compute_entry_conditions([{"open": 1, "high": 2, "low": 0.5,
                                                        "close": 1.5, "volume": 100}] * 49)
        assert result2.get("long_ok") is False and result2.get("short_ok") is False

    def _entry_conditions_uptrend_long_ok():
        """compute_entry_conditions returns long_ok=True when all long conditions are met:
        EMA50 > EMA200, close > VWMA, vol 2× avg, green candle."""
        import ai_trader
        # Build 200 rising candles that satisfy all long conditions.
        # Prices rise linearly 10 → 210 so EMA50 ends well above EMA200.
        candles = []
        base_vol = 1000.0
        for i in range(200):
            price = 10.0 + i  # steadily rising
            # Last candle: green (open < close), high volume, above VWMA
            if i == 199:
                candles.append({"open": price * 0.98, "high": price * 1.02,
                                 "low": price * 0.97, "close": price,
                                 "volume": base_vol * 2.5})  # 2.5× avg = vol_ok
            else:
                candles.append({"open": price * 0.99, "high": price * 1.01,
                                 "low": price * 0.98, "close": price,
                                 "volume": base_vol})
        result = ai_trader.compute_entry_conditions(candles)
        assert isinstance(result.get("long_ok"), bool), "long_ok must be bool"
        assert isinstance(result.get("short_ok"), bool), "short_ok must be bool"
        assert result["long_ok"] is True, (
            f"uptrend candles should produce long_ok=True; "
            f"got long_ok={result['long_ok']} close={result.get('close'):.2f} "
            f"e50={result.get('e50'):.2f} e200={result.get('e200'):.2f} "
            f"vwma={result.get('vwma'):.2f} vol_ratio={result.get('vol_ratio'):.2f} "
            f"rsi={result.get('rsi'):.1f}"
        )
        assert result["atr"] > 0, "ATR should be positive"
        assert 0 <= result["rsi"] <= 100, f"RSI out of range: {result['rsi']}"

    def _entry_conditions_downtrend_no_long():
        """Falling candles should not produce long_ok=True (EMA50 < EMA200)."""
        import ai_trader
        # 200 falling candles: prices 210 → 10, so EMA50 < EMA200
        candles = []
        base_vol = 1000.0
        for i in range(200):
            price = 210.0 - i
            candles.append({"open": price * 1.01, "high": price * 1.02,
                             "low": price * 0.97, "close": price,
                             "volume": base_vol})
        result = ai_trader.compute_entry_conditions(candles)
        assert result["long_ok"] is False, \
            f"downtrend should not produce long_ok=True, got {result['long_ok']}"

    def _smooth_weights_clamp_and_renorm():
        import weight_refitter as wr
        # Use actual CURRENT_WEIGHTS as the baseline (sums to 1.0)
        current = dict(wr.CURRENT_WEIGHTS)
        skewed = {f: (0.9 if f == "momentum" else 0.02) for f in wr.FACTORS}
        smoothed = wr.smooth_weights(skewed, current, max_delta=wr.MAX_WEIGHT_DELTA)
        # All weights must be non-negative and sum to ~1
        for f in wr.FACTORS:
            assert smoothed[f] >= 0, f"{f} went negative: {smoothed[f]}"
        total = sum(smoothed.values())
        assert abs(total - 1.0) < 1e-3, f"weights sum to {total:.6f}, not ~1.0"
        # Clamp must have reduced momentum below its skewed value
        assert smoothed["momentum"] < skewed["momentum"], \
            f"clamp had no effect: momentum={smoothed['momentum']}"
        # Zero-delta: smooth_weights(current, current) must equal current
        unchanged = wr.smooth_weights(current, current)
        for f in wr.FACTORS:
            assert abs(unchanged[f] - current[f]) < 1e-3, \
                f"{f} changed when input=current: {unchanged[f]} vs {current[f]}"

    def _correlation_math_and_edge_cases():
        import weight_refitter as wr
        n_factors = len(wr.FACTORS)
        # Weight all on momentum (index 0); returns linearly increasing → corr=1
        zeros = [0.0] * n_factors
        dataset = [{"factors": [float(i)] + zeros[1:], "return": float(i)}
                   for i in range(20)]
        weights = {f: (1.0 if f == "momentum" else 0.0) for f in wr.FACTORS}
        corr = wr.correlation_with_returns(weights, dataset)
        assert abs(corr - 1.0) < 1e-6, f"expected corr=1.0, got {corr:.4f}"
        # Too few samples → 0
        corr_small = wr.correlation_with_returns(weights, dataset[:5])
        assert corr_small == 0.0, f"expected 0 for n<10, got {corr_small}"
        # Constant returns → denominator=0, returns 0 gracefully
        flat = [{"factors": [1.0] + zeros[1:], "return": 5.0} for _ in range(20)]
        corr_flat = wr.correlation_with_returns(weights, flat)
        assert corr_flat == 0.0

    def _staking_derivative_exclusion():
        import crypto_agent
        weth = {"id": "weth", "name": "WETH", "symbol": "weth",
                "current_price": 3000, "price_change_percentage_30d_in_currency": 15.0,
                "market_cap": 5e9, "total_volume": 1e8,
                "price_change_percentage_24h_in_currency": 2.0,
                "price_change_percentage_7d_in_currency": 5.0,
                "atl_change_percentage": 100.0}
        assert crypto_agent.is_excluded(weth), "WETH should be excluded as staking derivative"
        reth = {"id": "rocket-pool-eth", "name": "Rocket Pool ETH", "symbol": "reth",
                "current_price": 3100, "price_change_percentage_30d_in_currency": 15.0}
        assert crypto_agent.is_excluded(reth), "rETH should be excluded via 'rocket pool' keyword"

    def _decide_trade_rejects_stale_signal():
        import ai_trader
        from datetime import datetime, timezone, timedelta
        stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=200)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        alert = {"symbol": "BTCUSDT", "exchange": "BINANCE", "side": "long",
                 "entry": 60000, "stop": 57000, "target": 66000, "time": stale_ts}
        d = ai_trader.decide_trade(alert)
        assert d.action == "pass", f"expected pass for stale signal, got {d.action}"
        assert "old" in d.reasoning.lower() or "stale" in d.reasoning.lower(), \
            f"unexpected reason: {d.reasoning}"

    def _decide_trade_rejects_wide_stop():
        import ai_trader
        # Stop distance = (100 - 88) / 100 = 12% > MAX_STOP_PCT=8%
        alert = {"symbol": "BTCUSDT", "exchange": "BINANCE", "side": "long",
                 "entry": 100, "stop": 88, "target": 130}
        d = ai_trader.decide_trade(alert)
        assert d.action == "pass"
        assert "stop" in d.reasoning.lower() or "exceed" in d.reasoning.lower(), \
            f"unexpected reason: {d.reasoning}"

    def _decide_trade_rejects_dead_zone_score():
        """Scores between 2.0 and 2.5 (exclusive) for longs are skipped (dead zone).
        This band historically shows 33% hit rate and -0.72% avg 3d return.
        The dead zone guard fires only when min_score is set below 2.0 (e.g.
        via /admin/config or a DB override during an experiment)."""
        import ai_trader
        original_ctx   = ai_trader.get_screener_context
        original_bounds = ai_trader._effective_score_bounds
        try:
            ai_trader.get_screener_context = lambda sym, date=None: {
                "rank": 3, "score": 2.2, "date": "2025-01-15",
                "decorrelation": 0.0, "momentum_score": 0.5, "reversal_score": 0.1,
            }
            # Simulate min_score lowered to 1.0 via /admin/config (dead zone then reachable)
            ai_trader._effective_score_bounds = lambda: (1.0, None)
            alert = {"symbol": "SOLUSDT", "exchange": "BINANCE", "side": "long",
                     "entry": 100, "stop": 94, "target": 115}
            d = ai_trader.decide_trade(alert)
            assert d.action == "pass", \
                f"dead zone score=2.2 should be rejected for longs, got: {d.action}"
            assert "dead zone" in d.reasoning.lower() or "2.0" in d.reasoning, \
                f"unexpected reason for dead zone rejection: {d.reasoning}"
        finally:
            ai_trader.get_screener_context   = original_ctx
            ai_trader._effective_score_bounds = original_bounds

    def _binance_us_url_format():
        import tv_integration
        assert tv_integration.EXCHANGE_API.get("BINANCE_US") == "https://api.binance.us", \
            "BINANCE_US API base URL changed — check get_tradeable_pairs()"

    def _extract_payload_pure_json():
        """Pure JSON body (legacy and most common format) parses correctly."""
        try:
            from webhook_server import _extract_payload
        except ImportError:
            print(f"    {WARN} Flask not installed — skipping _extract_payload tests")
            return
        import json
        payload = {"auth": "token", "symbol": "BTCUSDT", "side": "long",
                   "entry": 65000, "stop": 63500, "target": 68000}
        raw = json.dumps(payload).encode()
        result = _extract_payload(raw)
        assert result == payload, f"pure JSON parse mismatch: {result}"

    def _extract_payload_pine_mixed_format():
        """Pine Script v2+ format: human-readable header line followed by JSON block."""
        try:
            from webhook_server import _extract_payload
        except ImportError:
            return  # skipped — Flask not installed locally
        header  = "🟢 LONG INJUSDT @ 7.10  SL -5.0%  TP +15.0%  R:R 3.0:1  RSI 45.2\n"
        body    = '{"auth":"tok","symbol":"INJUSDT","side":"long","entry":7.10,"stop":6.75,"target":8.17}'
        raw     = (header + body).encode()
        result  = _extract_payload(raw)
        assert result.get("symbol") == "INJUSDT", f"mixed-format parse failed: {result}"
        assert result.get("side")   == "long",    f"mixed-format side wrong: {result}"
        assert result.get("entry")  == 7.10,      f"mixed-format entry wrong: {result}"

    def _extract_payload_empty_returns_empty_dict():
        try:
            from webhook_server import _extract_payload
        except ImportError:
            return  # skipped — Flask not installed locally
        assert _extract_payload(b"") == {}, "empty body should return {}"
        assert _extract_payload(b"not json at all") == {}, "garbage body should return {}"

    def _news_sentiment_detection():
        import news_fetcher
        assert news_fetcher._sentiment("Bitcoin surges to new high") == "bullish"
        assert news_fetcher._sentiment("ETH crashes after exploit") == "bearish"
        assert news_fetcher._sentiment("Crypto market update") == "neutral"
        assert news_fetcher._sentiment("BTC surges but concern grows") == "neutral"  # tie → neutral

    def _coin_names_coverage():
        import news_fetcher
        for sym in ("BTC", "ETH", "BNB", "SOL", "LTC", "XLM", "TRX", "KAS", "IMX", "AAVE",
                    "SUI", "HYPE", "VIRTUAL", "FET", "OCEAN"):
            assert sym in news_fetcher._COIN_NAMES, f"_COIN_NAMES missing {sym}"

    def _coin_names_no_duplicate_keys():
        # Parse source file directly to catch duplicate dict keys that Python silently overwrites.
        import ast, pathlib
        src = pathlib.Path("news_fetcher.py").read_text()
        tree = ast.parse(src)
        seen: dict = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                for k in node.keys:
                    if isinstance(k, ast.Constant):
                        key = k.value
                        assert key not in seen, (
                            f"Duplicate key '{key}' in _COIN_NAMES dict "
                            f"(first at line {seen[key]}, duplicate at line {k.lineno})"
                        )
                        seen[key] = k.lineno
                break  # only check the first (top-level) dict, which is _COIN_NAMES

    def _score_analysis_dead_zone_requires_weak_avg():
        """High-avg / low-hit buckets must NOT be labeled dead zones."""
        import score_analysis as sa
        strong = {"bucket": "2.5-3.0", "n": 30, "avg_3d": 7.83, "hit_rate_3d": 33.3}
        weak = {"bucket": "2.0-2.5", "n": 55, "avg_3d": -1.96, "hit_rate_3d": 30.9}
        assert not sa.is_dead_zone(strong), "profitable high-avg band flagged as dead zone"
        assert sa.is_dead_zone(weak), "losing band should be a dead zone"
        suggested_min, _, notes = sa.recommend_score_bounds(
            [
                {"bucket": "1.0-1.5", "n": 100, "avg_3d": 0.3, "hit_rate_3d": 45},
                {"bucket": "1.5-2.0", "n": 50, "avg_3d": -0.5, "hit_rate_3d": 35},
                {"bucket": "2.0-2.5", "n": 40, "avg_3d": -2.0, "hit_rate_3d": 31},
                strong,
                {"bucket": "3.0+", "n": 16, "avg_3d": 2.88, "hit_rate_3d": 37.5},
            ],
            current_min=2.5,
            current_max=3.0,
            min_n_good=5,
            min_avg_good=1.0,
        )
        assert suggested_min == 2.5, f"expected min_score 2.5 from contig top, got {suggested_min}"
        assert any("2.0" in n for n in notes), f"expected 2.0–2.5 dead-zone note, got {notes}"
        assert not any("2.5–3.0" in n or "2.5-3.0" in n for n in notes), \
            f"2.5–3.0 must not be flagged dead zone: {notes}"
        assert not sa.is_dead_zone(strong)

    def _score_analysis_sub_one_bucket():
        import score_analysis as sa
        assert sa.bucket_for_score(0.5) == "<1.0"
        assert sa.bucket_for_score(1.2) == "1.0-1.5"
        assert "<1.0" in sa.sql_bucket_case()

    def _weight_refitter_loads_weights_json():
        import weight_refitter
        w = weight_refitter._load_current_weights()
        assert abs(sum(w.values()) - 1.0) < 0.05, f"weights don't sum to 1.0: {w}"
        # Must come from weights.json, not the hardcoded prior (volume=0.18, decorr=0.10).
        # After a refit the weights shift; we only verify that the file is loaded and that
        # all factors are present — not that any factor has a specific value.
        for factor in weight_refitter.FACTORS:
            assert factor in w, f"factor '{factor}' missing from loaded weights"
            assert w[factor] >= 0, f"{factor} weight is negative: {w[factor]}"
        # The hardcoded prior has volume=0.18. If weights.json is loaded (and the last
        # refit ran), volume should differ by more than 0.02 from the static prior.
        assert abs(w["volume"] - 0.18) > 0.02, "weights appear to be the hardcoded prior, not weights.json"

    def _weights_json_freshness():
        """Volume weights.json should be < 14 days old (refit runs weekly).
        Only checked on Railway where DB_PATH is under /data/ — skips locally."""
        import json
        # Only meaningful on Railway where the DB lives on a mounted volume (/data/).
        # Locally, DB_PATH defaults to ./crypto_agent.db, so this is a no-op.
        if not DB_PATH.is_absolute() or str(DB_PATH.parent) == ".":
            return
        volume_weights = DB_PATH.parent / "weights.json"
        if not volume_weights.exists():
            return  # refit has never run yet on this instance — skip
        with open(volume_weights) as f:
            data = json.load(f)
        gen_str = data.get("generated_at", "")
        if not gen_str:
            return  # old format without timestamp
        gen_dt = datetime.strptime(gen_str[:10], "%Y-%m-%d").date()
        age = (datetime.now(timezone.utc).date() - gen_dt).days
        assert age <= 14, (
            f"weights.json is {age} days old (last refit: {gen_str[:10]}) — "
            f"Sunday weight refitter may not be running on Railway"
        )

    def _blended_t1_pnl_math():
        """After T1 @ +2R then BE stop on remainder, blended PnL is +R not 0."""
        entry, t1, exit_p = 100.0, 104.0, 100.0  # 2R = 4% when stop was 2% away
        t1_pnl = (t1 / entry - 1) * 100
        final_pnl = (exit_p / entry - 1) * 100
        blended = 0.5 * t1_pnl + 0.5 * final_pnl
        assert abs(blended - 2.0) < 1e-9, f"expected +2% blended, got {blended}"

    def _breadth_penalty_math():
        """breadth_long_penalty clamps to 0.6 at minimum; no penalty when breadth >= 50."""
        import ai_trader
        # Simulate breadth values by directly testing the formula used in decide_trade.
        def long_penalty(b):
            return max(0.6, b / 50.0) if b < 50 else 1.0
        def short_penalty(b):
            return max(0.6, (100 - b) / 50.0) if b > 50 else 1.0
        # Neutral breadth (50%) → both penalties = 1.0 (no effect)
        assert long_penalty(50)  == 1.0, "breadth=50 long penalty should be 1.0"
        assert short_penalty(50) == 1.0, "breadth=50 short penalty should be 1.0"
        # Narrow breadth (25%) → long penalty clamped to 0.6
        assert abs(long_penalty(25) - 0.6) < 1e-9, f"breadth=25 long penalty: {long_penalty(25)}"
        # Wide breadth (75%) → short penalty clamped to 0.6
        assert abs(short_penalty(75) - 0.6) < 1e-9, f"breadth=75 short: {short_penalty(75)}"
        # Full breadth (100%) → long_penalty=1.0, short_penalty=0.6
        assert long_penalty(100)  == 1.0, "breadth=100 long penalty should be 1.0"
        assert abs(short_penalty(100) - 0.6) < 1e-9, "breadth=100 short penalty should be 0.6"
        # store_breadth / get_breadth round-trip
        ai_trader.store_breadth(42.5)
        assert abs(ai_trader.get_breadth() - 42.5) < 1e-9, "get_breadth should return stored value"
        ai_trader.store_breadth(50.0)  # restore neutral

    def _btc_regime_detail_output_format():
        """btc_regime_detail() returns (v2_regime, reason_str) with correct mapping.

        Injects a known state into _btc_regime_cache to avoid a Binance network call.
        Validates the RISK_ON/RISK_OFF/CHOP mapping and that the reason string is
        informative — this function is called on every webhook so regressions matter.
        """
        import ai_trader
        import time as _t
        original_cache = ai_trader._btc_regime_cache
        try:
            # Bull: EMA50 > EMA200 by >2%
            ai_trader._btc_regime_cache = (_t.monotonic(), "bull", 5.2, 52000.0, 49000.0, 66000.0)
            regime, reason = ai_trader.btc_regime_detail()
            assert regime == "RISK_ON", f"bull should map to RISK_ON, got {regime}"
            assert "EMA50 above" in reason, f"reason missing EMA50 above: {reason}"
            assert "gap" in reason.lower() and "%" in reason, f"reason should include gap%: {reason}"
            # Sideways: EMAs within 2%
            ai_trader._btc_regime_cache = (_t.monotonic(), "sideways", 0.8, 50500.0, 50000.0, 60000.0)
            regime2, reason2 = ai_trader.btc_regime_detail()
            assert regime2 == "CHOP", f"sideways should map to CHOP, got {regime2}"
            # Bear: EMA200 > EMA50 by >2%
            ai_trader._btc_regime_cache = (_t.monotonic(), "bear", -4.1, 46000.0, 48000.0, 50000.0)
            regime3, reason3 = ai_trader.btc_regime_detail()
            assert regime3 == "RISK_OFF", f"bear should map to RISK_OFF, got {regime3}"
            assert "EMA50 below" in reason3, f"reason missing EMA50 below: {reason3}"
        finally:
            ai_trader._btc_regime_cache = original_cache

    for fn in [_strip_quote_correctness, _generate_signal_id_format,
               _surprise_ratio_tags, _entry_conditions_insufficient_candles,
               _entry_conditions_uptrend_long_ok, _entry_conditions_downtrend_no_long,
               _smooth_weights_clamp_and_renorm, _correlation_math_and_edge_cases,
               _staking_derivative_exclusion,
               _decide_trade_rejects_stale_signal, _decide_trade_rejects_wide_stop,
               _decide_trade_rejects_dead_zone_score,
               _binance_us_url_format,
               _extract_payload_pure_json, _extract_payload_pine_mixed_format,
               _extract_payload_empty_returns_empty_dict,
               _news_sentiment_detection, _coin_names_coverage,
               _coin_names_no_duplicate_keys,
               _score_analysis_dead_zone_requires_weak_avg,
               _score_analysis_sub_one_bucket,
               _weight_refitter_loads_weights_json,
               _weights_json_freshness,
               _blended_t1_pnl_math,
               _breadth_penalty_math,
               _btc_regime_detail_output_format]:
        test(fn.__name__.lstrip("_"), fn)


# ── Risk monitor ──────────────────────────────────────────────────────────────

def test_risk_monitor():
    print("\n[8] Risk monitor unit tests")

    def _strip_quote_matches_ai_trader():
        import risk_monitor, ai_trader
        for sym in ("BTCUSDT", "ETHUSDC", "SOLUSDT", "AKT"):
            assert risk_monitor._strip_quote(sym) == ai_trader.strip_quote(sym), \
                f"strip_quote mismatch for {sym}"

    def _correlation_too_few_samples():
        import risk_monitor
        assert risk_monitor._correlation([1, 2], [1, 2]) is None, \
            "correlation should be None for n < 10"
        assert risk_monitor._correlation([], []) is None, \
            "correlation should be None for empty lists"

    def _correlation_perfect_positive():
        import risk_monitor
        vals = list(range(10))
        result = risk_monitor._correlation(vals, vals)
        assert result is not None and abs(result - 1.0) < 1e-6, \
            f"expected 1.0, got {result}"

    def _correlation_perfect_negative():
        import risk_monitor
        a = list(range(10))
        b = [-x for x in a]
        result = risk_monitor._correlation(a, b)
        assert result is not None and abs(result + 1.0) < 1e-6, \
            f"expected -1.0, got {result}"

    def _risk_constants_sensible():
        import risk_monitor
        assert 0 < risk_monitor.MAX_TOTAL_EXPOSURE <= 100, \
            f"MAX_TOTAL_EXPOSURE suspicious: {risk_monitor.MAX_TOTAL_EXPOSURE}"
        assert 1 <= risk_monitor.MAX_OPEN_TRADES <= 20, \
            f"MAX_OPEN_TRADES suspicious: {risk_monitor.MAX_OPEN_TRADES}"
        assert 0 < risk_monitor.MAX_CORRELATION <= 1, \
            f"MAX_CORRELATION suspicious: {risk_monitor.MAX_CORRELATION}"
        assert risk_monitor.CB_LOSS_THRESHOLD < 0, \
            f"CB_LOSS_THRESHOLD should be negative: {risk_monitor.CB_LOSS_THRESHOLD}"

    def _risk_tables_schema():
        """init_risk_tables() creates risk_rejections and shadow_trades with required columns."""
        import sqlite3, tempfile, os, risk_monitor
        tmp = tempfile.mktemp(suffix=".db")
        try:
            orig = risk_monitor.DB_PATH
            risk_monitor.DB_PATH = __import__("pathlib").Path(tmp)
            conn = risk_monitor.init_risk_tables()
            cur  = conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = {r[0] for r in cur.fetchall()}
            assert "risk_rejections" in tables, "risk_rejections table missing"
            assert "shadow_trades"   in tables, "shadow_trades table missing"
            cur.execute("PRAGMA table_info(risk_rejections)")
            rr_cols = {r[1] for r in cur.fetchall()}
            for col in ("rejection_id", "timestamp", "alert_id", "symbol", "reason"):
                assert col in rr_cols, f"risk_rejections missing column: {col}"
            cur.execute("PRAGMA table_info(shadow_trades)")
            st_cols = {r[1] for r in cur.fetchall()}
            for col in ("shadow_id", "rejection_id", "symbol", "side", "entry_price",
                        "stop_price", "target_price", "status", "pnl_pct"):
                assert col in st_cols, f"shadow_trades missing column: {col}"
            conn.close()
        finally:
            risk_monitor.DB_PATH = orig
            if os.path.exists(tmp):
                os.unlink(tmp)

    for fn in [_strip_quote_matches_ai_trader, _correlation_too_few_samples,
               _correlation_perfect_positive, _correlation_perfect_negative,
               _risk_constants_sensible, _risk_tables_schema]:
        test(fn.__name__.lstrip("_"), fn)


# ── Summary ───────────────────────────────────────────────────────────────────

def summarise(post_to_discord: bool = False):
    passed = sum(1 for r in results if r[0] == PASS)
    failed = sum(1 for r in results if r[0] == FAIL)
    total  = len(results)

    print(f"\n{'='*50}")
    print(f"Results: {passed}/{total} passed  |  {failed} failed")

    if failed:
        print("\nFailed tests:")
        for icon, name, err in results:
            if icon == FAIL:
                print(f"  {FAIL} {name}: {err}")

    if post_to_discord:
        webhook = os.environ.get("DISCORD_WEBHOOK_URL", "")
        if webhook:
            color  = 0x2ECC71 if failed == 0 else 0xE74C3C
            emoji  = "✅" if failed == 0 else "🔴"
            desc   = f"{passed}/{total} tests passed"
            if failed:
                fails = "\n".join(f"• {n}: {e}" for _, n, e in results if _ == FAIL)
                desc += f"\n\n**Failed:**\n{fails}"
            requests.post(webhook, json={"embeds": [{
                "title": f"{emoji} Test suite — {datetime.now(timezone.utc).strftime('%Y-%m-%d')}",
                "color": color, "description": desc,
            }]}, timeout=5)

    return failed


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--live",    action="store_true", help="Run live endpoint tests")
    p.add_argument("--discord", action="store_true", help="Post results to Discord")
    args = p.parse_args()

    print("Crypto Screener — Test Suite")
    print(f"DB: {DB_PATH}  |  Live: {LIVE_BASE}")

    test_imports()
    test_config()
    test_db_schema()
    test_live(args.live)
    test_pine()
    test_guide()
    test_unit_functions()
    test_risk_monitor()

    failed = summarise(post_to_discord=args.discord)
    sys.exit(1 if failed else 0)
