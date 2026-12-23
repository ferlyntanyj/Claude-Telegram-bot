"""
Core logic for the global major-news Telegram alert. One call to run_cycle()
is one poll cycle.

Price-first (redesigned 2026-09-18): every cycle, scan_watchlist_moves()
batch-checks the ENTIRE curated watchlist (data/global_watchlist.csv, built
by global_watchlist_build.py) for price moves, rather than scanning
headlines first and trying to match them to watchlist names. The prior
headline-first design spent most of a session getting patched for exactly
the failure mode this replaces: a real move only got caught if a matching
headline was also seen AND correctly parsed (missed: Fujitsu -- headline
lacked finance vocabulary; Malaysia/Indonesia -- thin news feeds; a broad
semis selloff -- keyword list too narrow; Taiwan/Delta Electronics -- market
not even in the watchlist yet). Scanning price data directly makes detection
independent of whether any headline was ever found at all; a headline is now
only *looked up afterwards*, per qualifying mover, for display/grounding.

Two independent paths per cycle, both ending in the same alert shape:
  - Single-stock: any watchlist ticker whose move clears
    cfg.SINGLE_STOCK_MOVE_PCT. same_group_peers() finds up to
    cfg.MAX_DISPLAY_PEERS other watchlist names in the same industry
    (from the SAME scan, no extra fetch) purely for display.
  - Sector-wide: scanned movers are grouped by the watchlist's `industry`
    column; a group's MEDIAN move (not a plain average -- see
    major_news_alert_config's docstring) or breadth decides whether it
    qualifies, and the group's single biggest mover becomes the "primary"
    line. This replaces an LLM-inferred peer basket with real
    classification data -- deterministic, free, and not dependent on a
    sector-keyword prefilter ever matching.

Every alert therefore carries: headline, key (cooldown), metric_pct (the
number should_alert()/cooldown compares against), market_name, primary
({ticker, company, pct, last, prev, currency}), peers (up to
MAX_DISPLAY_PEERS {ticker, company, pct} dicts), and -- once write_analysis()
runs -- analysis ({sentiment, why_moved, read_across, memory}).
write_analysis() is the ONLY LLM (Groq) call left anywhere in the pipeline,
once per qualifying alert -- infer_peers() and its sector-keyword prefilter
are gone, which also removes the root cause behind a prior bug where
sector-candidate LLM calls fired before their own cooldown check and burned
through Groq's free-tier daily quota.

A headline is still useful context, just not the trigger: _find_headline()
does a targeted Google News search (gather_related_headlines(), reused from
the old sector-grounding step) per qualifying mover/industry, for the
Telegram card and as LLM grounding. If nothing turns up, the alert still
fires with a clear placeholder rather than being suppressed -- suppressing a
verified, real price move for lack of a headline was exactly the old
design's structural weakness.

State (data/alert_state.json) is a flat map of alert key -> {last_alert_utc,
last_move_pct}, used only to avoid re-sending the same story every cycle
(should_alert below), plus a top-level last_run_utc for observability.
"""
import datetime as dt
import json
import os
import re
import statistics
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

import pandas as pd

import brief_engine

UTC = dt.timezone.utc


# ---------------------------------------------------------------------------
# Watchlist
# ---------------------------------------------------------------------------
def _norm(text):
    text = (text or "").lower()
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def load_watchlist(cfg):
    """{ticker: {company_name, sector, industry, region, currency}} for the
    whole curated watchlist. No more name/alias regex-pattern building --
    price scanning keys directly off the ticker, and detection no longer
    depends on matching a headline's text against a company name at all."""
    try:
        df = pd.read_csv(cfg.WATCHLIST_CSV_PATH)
    except FileNotFoundError:
        print(f"ERROR: {cfg.WATCHLIST_CSV_PATH} not found. Run global_watchlist_build.py first.",
              file=sys.stderr)
        return {}

    watchlist = {}
    for _, r in df.iterrows():
        ticker = str(r["ticker"]).strip()
        watchlist[ticker] = {
            "company_name": str(r["company_name"]).strip(),
            "sector": str(r.get("sector") or "").strip(),
            "industry": str(r.get("industry") or "").strip(),
            "region": str(r.get("region") or "").strip(),
            "currency": str(r.get("currency") or "").strip(),
        }
    return watchlist


# ---------------------------------------------------------------------------
# Market name -- resolved from the ticker's own suffix rather than threaded
# through from the watchlist, so it works uniformly for watchlist hits AND
# for arbitrary tickers the LLM names as peers (which may not be on the
# curated watchlist at all).
# ---------------------------------------------------------------------------
_EXCHANGE_BY_SUFFIX = {
    ".T": "Japan · TSE", ".HK": "Hong Kong · HKEX", ".KS": "South Korea · KRX",
    ".SI": "Singapore · SGX", ".AX": "Australia · ASX", ".L": "UK · LSE",
    ".DE": "Germany · XETRA", ".PA": "France · Euronext Paris",
    ".AS": "Netherlands · Euronext Amsterdam", ".SW": "Switzerland · SIX",
    ".TO": "Canada · TSX", ".NS": "India · NSE", ".BO": "India · BSE",
    ".SS": "China · Shanghai", ".SZ": "China · Shenzhen", ".MI": "Italy · Borsa Italiana",
    ".KL": "Malaysia · Bursa Malaysia", ".JK": "Indonesia · IDX", ".BK": "Thailand · SET",
    ".VN": "Vietnam · HOSE", ".TW": "Taiwan · TWSE", ".TWO": "Taiwan · TPEx",
}


def market_name_for_ticker(ticker):
    if "." not in ticker:
        return "US · NYSE/Nasdaq"
    suffix = "." + ticker.rsplit(".", 1)[-1]
    return _EXCHANGE_BY_SUFFIX.get(suffix, f"International · {suffix.lstrip('.')}")


# ---------------------------------------------------------------------------
# Price scan -- the trigger itself now, not a lookup for a headline-matched
# handful of tickers. Has to cover the FULL ~1,400-name watchlist every
# cycle, which the old per-ticker check_price_moves() (one yf.Ticker()
# .fast_info call per name, sequential) was far too slow and rate-limit-
# fragile for at this volume -- uses chunked yf.download() batching instead
# (same idea as global_watchlist_build._download_fx_batch).
#
# A per-ticker fast_info-based rewrite was tried on 2026-09-18 in the belief
# that lastPrice/previousClose would "self-correct" to ~0% while a market is
# closed, unlike a daily-bar comparison -- verified false and reverted:
# fast_info's regularMarketPreviousClose (the field that actually matches
# real historical closes; bare previousClose does NOT and would have
# silently suppressed genuine moves) gives the IDENTICAL number to the
# daily-bar approach. There is no bug in this calculation -- "Intel is
# +7.67% versus its last real close" stays true and unchanged for as long as
# nothing has traded since that close, which is simply how prices work. See
# _tradeable_now() below for the actual fix to the real issue (WHEN a true,
# accurate figure like that should be allowed to trigger a new alert).
# ---------------------------------------------------------------------------
def _scan_chunk(chunk):
    import yfinance as yf

    data = yf.download(chunk, period="5d", interval="1d", group_by="ticker",
                        threads=True, progress=False)
    resolved, unresolved = {}, []
    for ticker in chunk:
        try:
            closes = data[ticker]["Close"].dropna() if len(chunk) > 1 else data["Close"].dropna()
            if len(closes) < 2:
                unresolved.append(ticker)
                continue
            prev, last = float(closes.iloc[-2]), float(closes.iloc[-1])
            if prev == 0:
                continue
            # asof (the LAST bar's own date) is what should_alert() dedupes
            # on -- confirmed 2026-09-22: Mitsui Mining & Smelting (5706.T)
            # alerted on the IDENTICAL last/prev close pair (22795.0 /
            # 21235.0) on Sep 18, 21 AND 22, and Isu Petasys (007660.KS) kept
            # the same stale `prev` across Sep 21/22 -- yfinance's trailing
            # daily bar for some names simply doesn't roll forward every
            # cycle. The 18h cooldown alone can't catch this (>18h had
            # elapsed each time), so the SAME already-alerted move kept
            # re-firing as if it were fresh news. Tagging the move with its
            # own bar date lets should_alert() refuse to re-alert the same
            # trading day's close twice, regardless of cooldown.
            resolved[ticker] = {
                "last": last, "prev": prev, "pct": (last / prev - 1.0) * 100.0,
                "asof": closes.index[-1].date().isoformat(),
            }
        except Exception:  # noqa: BLE001 -- one bad ticker must not sink the chunk
            unresolved.append(ticker)
    return resolved, unresolved


def scan_watchlist_moves(watchlist, cfg):
    """Returns {ticker: {last, prev, pct, currency}} for whatever resolves.
    Chunks the watchlist, retries a chunk's still-unresolved tickers (not
    the whole chunk) across up to cfg.PRICE_SCAN_MAX_PASSES passes with a
    cooldown, same shape as global_watchlist_build.enrich_with_market_cap --
    anything still unresolved after that is just skipped this cycle (picked
    up again next cycle), not fatal. Currency comes from the watchlist CSV
    itself (already captured at build time), not re-fetched here."""
    import time as _time

    tickers = list(watchlist.keys())
    chunk_size = cfg.PRICE_SCAN_CHUNK_SIZE
    pending = [tickers[i:i + chunk_size] for i in range(0, len(tickers), chunk_size)]
    results = {}

    for attempt in range(cfg.PRICE_SCAN_MAX_PASSES):
        still_missing = []
        for chunk in pending:
            try:
                resolved, unresolved = _scan_chunk(chunk)
            except Exception as e:  # noqa: BLE001 -- one bad chunk must not sink the scan
                print(f"  price scan: chunk download failed ({e}), will retry", file=sys.stderr)
                unresolved, resolved = chunk, {}
            results.update(resolved)
            if unresolved:
                still_missing.append(unresolved)
        pending = still_missing
        if not pending:
            break
        if attempt < cfg.PRICE_SCAN_MAX_PASSES - 1:
            _time.sleep(cfg.PRICE_SCAN_RETRY_COOLDOWN_SECONDS)

    for ticker, move in results.items():
        move["currency"] = watchlist[ticker].get("currency") or None
    print(f"  price scan: resolved {len(results)}/{len(tickers)} tickers")
    return results


# ---------------------------------------------------------------------------
# Trading-hours gate -- the actual fix for a real move (e.g. Intel's genuine
# +7.67% Sept 17 regular-session close) surfacing as a "new" alert hours
# into the FOLLOWING closed-market gap (confirmed 2026-09-18: fired at 08:02
# UTC, hours before NYSE's 13:30 UTC/9:30am ET open). The move itself was
# never wrong -- a stock's price relative to its last close is genuinely
# constant until new trading occurs, that's not a data bug. The real problem
# is that our own poll+cooldown timing has no relationship to when that
# market is actually live, so a real-but-day-old number can get surfaced at
# an arbitrary, misleadingly "breaking-news-looking" moment. Gating
# qualification (not the scan itself, which still needs every ticker's data
# for peer display) to "this ticker's home market is currently in its
# regular session" ties alert timing back to genuine market activity.
#
# Lunch breaks (several Asian markets) and holidays are NOT modeled -- a
# known simplification. The goal is "don't alert 5+ hours before/after a
# market's own session," not minute-perfect calendar accuracy.
# ---------------------------------------------------------------------------
_EXCHANGE_SESSIONS = {
    "": (dt.time(9, 30), dt.time(16, 0), "America/New_York"),        # bare ticker = US
    ".T": (dt.time(9, 0), dt.time(15, 0), "Asia/Tokyo"),
    ".HK": (dt.time(9, 30), dt.time(16, 0), "Asia/Hong_Kong"),
    ".KS": (dt.time(9, 0), dt.time(15, 30), "Asia/Seoul"),
    ".SI": (dt.time(9, 0), dt.time(17, 0), "Asia/Singapore"),
    ".AX": (dt.time(10, 0), dt.time(16, 0), "Australia/Sydney"),
    ".L": (dt.time(8, 0), dt.time(16, 30), "Europe/London"),
    ".DE": (dt.time(9, 0), dt.time(17, 30), "Europe/Berlin"),
    ".SS": (dt.time(9, 30), dt.time(15, 0), "Asia/Shanghai"),
    ".SZ": (dt.time(9, 30), dt.time(15, 0), "Asia/Shanghai"),
    ".KL": (dt.time(9, 0), dt.time(17, 0), "Asia/Kuala_Lumpur"),
    ".JK": (dt.time(9, 0), dt.time(15, 0), "Asia/Jakarta"),
    ".BK": (dt.time(10, 0), dt.time(16, 30), "Asia/Bangkok"),
    ".VN": (dt.time(9, 0), dt.time(15, 0), "Asia/Ho_Chi_Minh"),
    ".TW": (dt.time(9, 0), dt.time(13, 30), "Asia/Taipei"),
    ".TWO": (dt.time(9, 0), dt.time(13, 30), "Asia/Taipei"),
}


def _tradeable_now(ticker, now_utc, cfg):
    """Best-effort check: is ticker's home exchange currently inside its
    regular Mon-Fri trading session, AND past its own MARKET_OPEN_GRACE_MINUTES
    window since that session opened? Unknown suffix -> assumed tradeable
    (fails open, matching this module's general bias toward not silently
    dropping a real move over being maximally precise about market
    calendars).

    The open-grace window was added 2026-09-22 per user request: Yahoo's feed
    is ~15-20 min delayed (see the Telegram card's own disclaimer), so right
    at a session's own open the "last" print a daily-bar download returns can
    still be a stale pre-open indication or the first thin, unsettled trade
    -- not a real reflection of where the stock has actually opened. Holding
    off qualification for the first MARKET_OPEN_GRACE_MINUTES of every
    exchange's session (this table already covers all of them uniformly, so
    the gate applies globally, not just to the US) avoids alerting off that
    noise while it settles; the scan itself is untouched, only whether a move
    is allowed to QUALIFY a new alert."""
    import zoneinfo

    suffix = "." + ticker.rsplit(".", 1)[-1] if "." in ticker else ""
    session = _EXCHANGE_SESSIONS.get(suffix)
    if session is None:
        return True
    open_t, close_t, tz_name = session
    local = now_utc.astimezone(zoneinfo.ZoneInfo(tz_name))
    if local.weekday() >= 5:
        return False
    gate_open = (dt.datetime.combine(local.date(), open_t)
                 + dt.timedelta(minutes=cfg.MARKET_OPEN_GRACE_MINUTES)).time()
    return gate_open <= local.time() <= close_t


# ---------------------------------------------------------------------------
# US pre-market -- a deliberately narrow, bounded extension (2026-09-18) of
# the trading-hours gate above, not a general extended-hours feature. Scoped
# to the US only: it's the market this was verified against (Intel's real
# live pre-market move, +3.03% on top of its already-known regular-session
# close), and the only one confirmed to expose reliable pre/post-market data
# via yfinance at all. Deliberately regular-hours-only for every other
# market and for US after-hours too -- extending this further was
# considered and explicitly declined (thin extended-hours liquidity elsewhere
# makes the moves noisier, and checking .info -- a much heavier call than
# fast_info or a batched daily-bar download -- for every watchlist name
# every cycle isn't worth it for signal this marginal). Only runs the extra
# per-ticker fetch during the ~5.5h US pre-market window itself, not on
# every cycle of the day, keeping the added cost bounded to when it's
# actually useful.
# ---------------------------------------------------------------------------
_US_PREMARKET_OPEN = dt.time(4, 0)
_US_PREMARKET_CLOSE = dt.time(9, 30)


def _is_us_premarket_now(now_utc):
    import zoneinfo

    local = now_utc.astimezone(zoneinfo.ZoneInfo("America/New_York"))
    return local.weekday() < 5 and _US_PREMARKET_OPEN <= local.time() < _US_PREMARKET_CLOSE


def _fetch_premarket_move(ticker):
    """Only trusts Yahoo's own marketState=='PRE' confirmation rather than
    just checking whether preMarketPrice is present -- .info can carry a
    stale preMarketPrice field outside the actual pre-market window."""
    import time as _time

    import yfinance as yf
    from yfinance.exceptions import YFRateLimitError

    for attempt in range(2):
        try:
            info = yf.Ticker(ticker).info
            if info.get("marketState") != "PRE":
                return ticker, None
            last = info.get("preMarketPrice")
            prev = info.get("regularMarketPrice")
            pct = info.get("preMarketChangePercent")
            if last is None or prev is None or pct is None:
                return ticker, None
            return ticker, {"last": float(last), "prev": float(prev), "pct": float(pct)}
        except YFRateLimitError:
            if attempt == 0:
                _time.sleep(3)
                continue
            return ticker, None
        except Exception:  # noqa: BLE001 -- one bad ticker must not sink the scan
            return ticker, None
    return ticker, None


def scan_premarket_moves(watchlist, cfg):
    """Same shape and retry pattern as scan_watchlist_moves, but restricted
    to US tickers (bare, no suffix) and only meaningful to call during
    _is_us_premarket_now() -- see that function and the section comment
    above for why."""
    import time as _time

    us_tickers = [t for t in watchlist if "." not in t]
    results = {}
    pending = list(us_tickers)
    workers = cfg.PREMARKET_SCAN_MAX_WORKERS
    for pass_num in range(cfg.PRICE_SCAN_MAX_PASSES):
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(_fetch_premarket_move, t): t for t in pending}
            for fut in as_completed(futures):
                ticker, move = fut.result()
                if move is not None:
                    results[ticker] = move
        pending = [t for t in pending if t not in results]
        if not pending:
            break
        if pass_num < cfg.PRICE_SCAN_MAX_PASSES - 1:
            _time.sleep(cfg.PRICE_SCAN_RETRY_COOLDOWN_SECONDS)
            workers = max(3, workers - 2)

    for ticker, move in results.items():
        move["currency"] = watchlist[ticker].get("currency") or None
    print(f"  pre-market scan: {len(results)}/{len(us_tickers)} US tickers actually in pre-market")
    return results


def _group_by_industry(watchlist, scanned_moves):
    """{industry: {ticker: move}} -- tickers with no industry classification
    (a stale watchlist row, or yfinance simply had none for that name) are
    skipped rather than lumped into one meaningless catch-all group."""
    groups = {}
    for ticker, move in scanned_moves.items():
        industry = watchlist.get(ticker, {}).get("industry")
        if not industry:
            continue
        groups.setdefault(industry, {})[ticker] = move
    return groups


# Hong Kong and mainland China deliberately bucketed together for the
# region-scoped grouping below -- the watchlist's `region` reflects listing
# exchange, not company nationality, and plenty of mainland companies list
# primarily or dual-list in Hong Kong. A strict "region == China" filter
# would miss exactly that pattern -- confirmed 2026-09-21: CSPC
# Pharmaceutical (HK-listed) was one of the biggest movers in a real
# "China pharma stocks rally on a Beijing five-year plan" story.
_REGION_GROUP_OVERRIDES = {"China": "Greater China", "Hong Kong": "Greater China"}


def _group_by_region_sector(watchlist, scanned_moves):
    """{(region_group, sector): {ticker: move}} -- a coarser, region-scoped
    companion to _group_by_industry(), added 2026-09-21. A country/policy-
    driven rally can span several fine GICS industries at once (that same
    real story split across Drug Manufacturers - General, Drug
    Manufacturers - Specialty & Generic, and Biotechnology -- no single fine
    industry bucket ever had enough members, even restricted to China),
    while sharing one coarser `sector` tag (Healthcare) throughout. Reuses
    the same SECTOR_* thresholds as the industry grouping rather than
    introducing a second set to tune."""
    groups = {}
    for ticker, move in scanned_moves.items():
        info = watchlist.get(ticker, {})
        sector, region = info.get("sector"), info.get("region")
        if not sector or not region:
            continue
        key = (_REGION_GROUP_OVERRIDES.get(region, region), sector)
        groups.setdefault(key, {})[ticker] = move
    return groups


def _median_breadth(moves, cfg):
    """moves: {ticker: {pct, ...}}. Same median/breadth math the old
    LLM-peer-basket evaluate_sector_move used, now fed a real industry
    group instead -- median rather than a plain average so one outlier
    can't drag a large group over the line."""
    signed = [m["pct"] for m in moves.values()]
    median_pct = statistics.median(signed)
    dominant_sign = 1 if median_pct >= 0 else -1
    concordant_at_bar = sum(1 for m in signed if (m * dominant_sign) >= cfg.SECTOR_BREADTH_MOVE_PCT)
    breadth_share_pct = 100.0 * concordant_at_bar / len(signed)
    qualifies = (
        abs(median_pct) >= cfg.SECTOR_MEDIAN_MOVE_PCT
        or breadth_share_pct >= cfg.SECTOR_BREADTH_SHARE_PCT
    )
    return {"median_pct": median_pct, "breadth_share_pct": breadth_share_pct, "qualifies": qualifies}


def same_group_peers(ticker, industry, watchlist, scanned_moves, max_count):
    """Other watchlist names in the same industry that also moved this
    cycle, ranked by |move| descending -- replaces the old LLM-guessed peer
    basket (infer_peers/top_peer_moves) with something deterministic and
    free, computed from data already fetched for the scan itself. Limited
    to names already on the curated watchlist, unlike an LLM's broader
    real-world knowledge of true competitors -- a known, accepted trade-off
    for consistency and zero extra cost."""
    if not industry:
        return []
    peers = [
        {"ticker": t, "company": watchlist[t]["company_name"], "pct": m["pct"]}
        for t, m in scanned_moves.items()
        if t != ticker and watchlist.get(t, {}).get("industry") == industry
    ]
    peers.sort(key=lambda p: -abs(p["pct"]))
    return peers[:max_count]


def _llm_client():
    from groq import Groq
    return Groq()  # reads GROQ_API_KEY from the environment


def _run_completion(prompt, cfg, max_tokens, json_object=False):
    """One Groq chat-completion call, retried with backoff on a 429 -- the
    price-first redesign's very first cycle surfaced 52 qualifying alerts at
    once (every cooldown key was new), which burned through Groq's free-tier
    limits (verified via their docs 2026-09-15: 30 RPM, 8,000 TPM) almost
    immediately and failed 60/66 write-ups that cycle. A burst that size is
    mostly a one-time cold-start effect (cooldown suppresses repeats for 18h
    after), but a genuinely volatile day could still produce a similar burst
    in steady state -- this alone can't fully absorb that (a sustained burst
    still exceeds TPM even paced), but combined with the pacing in run_cycle
    it meaningfully reduces how often a transient rate limit turns into a
    dropped write-up. Raises on any other failure (missing key, bad
    response) -- callers decide how to degrade, same defensive shape as the
    rest of this module.

    reasoning_effort="low" and max_completion_tokens (not the deprecated
    max_tokens) matter specifically for LLM_MODEL (a gpt-oss/qwen3
    reasoning model): confirmed 2026-10-30, on the earnings_analysis
    pipeline's own Groq calls, that a call can come back SUCCESSFULLY but
    with completely empty content -- these models spend part of the token
    budget on invisible internal reasoning before any visible content, and
    a demanding prompt can burn the whole budget on that reasoning alone.
    'low' effort leaves far more of the budget for the actual output; the
    empty-content check below treats that failure mode the same as a 429
    (retry, then raise) rather than silently returning nothing, which
    write_analysis's caller would otherwise treat as a normal empty
    result rather than a failure.

    Also retries on BadRequestError/json_validate_failed -- confirmed
    2026-12-18: this is a DIFFERENT failure mode from the empty-content one
    above (Groq's own server-side json_object validation rejects the call
    before any response comes back at all, with an empty failed_generation,
    rather than returning a response with empty .content) and was
    previously not retried, silently killing every qualifying alert for
    about 7 weeks straight (output/major_news_alert_log.json stopped
    updating 2026-10-30, the same day LLM_ANALYSIS_MAX_TOKENS was cut
    500->350 -- too tight a budget for this reasoning model, which spends
    part of max_completion_tokens on hidden reasoning before any visible
    JSON, left it cut off mid-object on this model/prompt combination
    essentially every time). See LLM_ANALYSIS_MAX_TOKENS for the other half
    of this fix -- more headroom, not just a retry on failure.

    Previously, on the FINAL attempt, a RateLimitError (caught, not
    re-raised, just flagged via a `rate_limited` bool) fell through to a
    bare `raise` several lines below with no exception still in flight,
    which crashed with "RuntimeError: No active exception to reraise"
    instead of the real RateLimitError -- fixed here by holding the actual
    exception object and re-raising IT, not a bare `raise`."""
    import time as _time

    from groq import BadRequestError, RateLimitError

    client = _llm_client()
    extra = {"response_format": {"type": "json_object"}} if json_object else {}
    last_exc = None
    for attempt in range(cfg.LLM_RATE_LIMIT_MAX_RETRIES + 1):
        try:
            resp = client.chat.completions.create(
                model=cfg.LLM_MODEL,
                messages=[{"role": "user", "content": prompt}],
                max_completion_tokens=max_tokens,
                reasoning_effort="low",
                **extra,
            )
            content = resp.choices[0].message.content
            if content and content.strip():
                return content
            last_exc = RuntimeError(f"{cfg.LLM_MODEL} returned empty content")
        except (RateLimitError, BadRequestError) as e:
            last_exc = e
        if attempt < cfg.LLM_RATE_LIMIT_MAX_RETRIES:
            _time.sleep(cfg.LLM_RATE_LIMIT_RETRY_SECONDS * (attempt + 1))
            continue
        raise last_exc


def _extract_json_object(text):
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise ValueError(f"no JSON object found in LLM response: {text[:200]!r}")
    return json.loads(match.group(0))


# ---------------------------------------------------------------------------
# Related-coverage gathering -- reuses the same
# Google News RSS search brief_engine already uses, just with the qualifying
# headline's own text as the query and a much looser source bar, since this
# is grounding context for the LLM to synthesize from, not the primary
# trust-gated trigger. Added 2026-09-14 per the user's request to have a
# wide sell-off checked against more than a single headline: "use news
# first... try to find more information online" -- this is that, done with
# the free infrastructure already in place rather than a paid search API.
# ---------------------------------------------------------------------------
# Segment/listicle titles that namedrop several unrelated tickers in one
# headline carry no actual information about any ONE of those companies --
# confirmed 2026-09-21: Datadog's alert grounded write_analysis() in
# "Final Trade: Uber, Micron, Natera and Datadog" (a recurring CNBC
# Halftime Report segment, not a story about Datadog at all), and the LLM
# then fabricated "reported quarterly earnings that exceeded expectations"
# out of thin air -- Datadog had no earnings release anywhere near that
# date. Filtering these out here means _find_headline() falls back to its
# "no specific news story found" placeholder instead, which is a strictly
# more honest result than a real-looking but content-free headline the LLM
# has to invent a reason around.
_ROUNDUP_TITLE_RE = re.compile(
    r"\b(final trade|stocks? to watch|market movers?|movers? to watch|"
    r"trending tickers?|options action|halftime report|biggest movers?|"
    r"stocks making the biggest moves|premarket movers?)\b",
    re.I,
)


def _looks_like_roundup(title):
    if _ROUNDUP_TITLE_RE.search(title):
        return True
    # A second, generic signal: 3+ names listed ("A, B, C and D") is the
    # shape of a listicle/segment, not a headline about a single event.
    return title.count(",") >= 2 and re.search(r"\band\b", title, re.I) is not None


def _locale_for_ticker(ticker, cfg):
    """(hl, gl, ceid) for ticker's own market, per
    cfg.GOOGLE_NEWS_LOCALE_BY_SUFFIX, falling back to the global en-US
    edition for a bare/unlisted suffix -- see that config's docstring for
    why this matters (most non-English markets have no English edition of
    their own, so searching en-US for e.g. a Korean small-cap finds
    nothing)."""
    if ticker and "." in ticker:
        suffix = "." + ticker.rsplit(".", 1)[-1]
        if suffix in cfg.GOOGLE_NEWS_LOCALE_BY_SUFFIX:
            return cfg.GOOGLE_NEWS_LOCALE_BY_SUFFIX[suffix]
    return cfg.GOOGLE_NEWS_LOCALE


def gather_related_headlines(query_text, cfg, max_results=5, lookback_hours=48,
                              min_lookback_hours=0, locale=None):
    """min_lookback_hours (added 2026-12-23): skip anything NEWER than this,
    the complement of lookback_hours -- lets a caller ask for a WINDOW
    (e.g. 48h-30d ago) instead of just "everything in the last N hours",
    used by _gather_prior_coverage() to look for earlier/root-cause news
    without re-surfacing the same recent items _gather_industry_peer_
    context() already found."""
    import urllib.parse

    hl, gl, ceid = locale or cfg.GOOGLE_NEWS_LOCALE
    url = (f"https://news.google.com/rss/search?q={urllib.parse.quote(query_text)}"
           f"&hl={hl}&gl={gl}&ceid={ceid}")
    try:
        feed = brief_engine._parse_feed(url, cfg.HTTP_TIMEOUT_SECONDS)
    except Exception as e:  # noqa: BLE001 -- context-gathering must not sink the alert
        print(f"  related-headline search failed: {e}", file=sys.stderr)
        return []
    if not feed:
        return []

    now = dt.datetime.now(UTC)
    seen = set()
    results = []
    for entry in feed.entries:
        title = (getattr(entry, "title", "") or "").strip()
        if not title:
            continue
        aged = brief_engine._entry_age_hours(entry, now)
        if aged is None:
            continue
        age_h, published = aged
        if age_h > lookback_hours or age_h < min_lookback_hours:
            continue
        source_name = brief_engine._source_name(entry, "Google News")
        weight = cfg.SOURCE_WEIGHTS.get(brief_engine._norm_source(source_name), cfg.DEFAULT_SOURCE_WEIGHT)
        if weight < cfg.MIN_SOURCE_WEIGHT:
            continue
        clean_title = brief_engine._TRAIL_SOURCE_RE.sub("", title).strip()
        if _looks_like_roundup(clean_title):
            continue
        key = _norm(clean_title)
        if key in seen:
            continue
        seen.add(key)
        results.append({
            "title": clean_title,
            "source": source_name,
            "url": getattr(entry, "link", "") or "",
            "published": published.isoformat(),
        })
        if len(results) >= max_results:
            break
    return results


_NO_HEADLINE_TITLE = "(no specific news story found — price move only)"


def _find_headline(query_text, cfg, locale=None, ticker=None):
    """Per-mover targeted lookup -- now that detection no longer depends on
    having already seen a matching headline, this reuses the same Google
    News search (gather_related_headlines) queried by the specific
    company/industry name instead of the triggering headline's own text.
    Always returns a usable headline dict, with a clear placeholder if
    nothing turns up, so a real, verified price move is never suppressed
    just because no story was found -- the whole point of this redesign.

    locale (added 2026-10-30): the mover's own Google News edition, from
    _locale_for_ticker -- see GOOGLE_NEWS_LOCALE_BY_SUFFIX's docstring for
    why searching every market in en-US was the main cause of the "no
    specific news story found" placeholder firing almost every time for
    non-US names. ticker, if given, is tried as a second, bare-symbol query
    when the company-name query comes back empty -- company names with a
    suffix like "Corp"/"Holdings" or a non-Latin native name sometimes match
    worse than the plain ticker symbol does."""
    related = gather_related_headlines(query_text, cfg, max_results=1, locale=locale)
    if not related and ticker:
        bare = ticker.split(".", 1)[0]
        if bare.lower() != query_text.strip().lower():
            related = gather_related_headlines(bare, cfg, max_results=1, locale=locale)
    if related:
        r = related[0]
        return {"title": r["title"], "source": r["source"], "url": r["url"], "published": r["published"]}
    return {
        "title": _NO_HEADLINE_TITLE, "source": "price data", "url": "",
        "published": dt.datetime.now(UTC).isoformat(),
    }


# ---------------------------------------------------------------------------
# Catalyst/memory grounding facts -- see major_news_alert_config's
# "Catalyst/memory grounding" section for why these exist. Both are
# best-effort and never raise; a miss just means write_analysis() gets one
# less fact to work with, same degrade-gracefully shape as the rest of this
# module.
# ---------------------------------------------------------------------------
def _recent_earnings_fact(ticker, now_utc, cfg):
    """Has `ticker` reported earnings within the last
    cfg.EARNINGS_LOOKBACK_HOURS (and not more than 24h in the future, to
    allow for timezone slop around an after-market report)? If so, returns
    a one-line fact string (date, EPS vs estimate, surprise%) for
    write_analysis() to use directly as the stated catalyst. Added
    2026-10-30: most of the "no specific catalyst" alerts in the log are
    exactly this -- a stock gapping >=5% the session right after reporting,
    which write_analysis() had no way to know without a news hit. Returns
    None on no match or any failure (ticker not covered, no estimate data,
    yfinance hiccup, etc.)."""
    try:
        import yfinance as yf

        dates = yf.Ticker(ticker).earnings_dates
        if dates is None or dates.empty:
            return None
        cutoff = now_utc - dt.timedelta(hours=cfg.EARNINGS_LOOKBACK_HOURS)
        reported = dates[dates["Reported EPS"].notna()]
        recent = reported[(reported.index >= cutoff) & (reported.index <= now_utc + dt.timedelta(hours=24))]
        if recent.empty:
            return None
        when = recent.index[0]
        row = recent.iloc[0]
        actual = row["Reported EPS"]
        if pd.isna(actual):
            return None
        parts = [f"Reported earnings on {when.date().isoformat()}: EPS {actual:.2f}"]
        est = row.get("EPS Estimate")
        if est is not None and not pd.isna(est):
            parts.append(f"vs {est:.2f} est")
        surprise = row.get("Surprise(%)")
        if surprise is not None and not pd.isna(surprise):
            parts.append(f"({surprise:+.1f}% surprise)")
        return " ".join(parts)
    except Exception:  # noqa: BLE001 -- best-effort grounding, never sinks the alert
        return None


# ---------------------------------------------------------------------------
# Structured analysis write-up (Groq) -- five named sections rather than one
# blob, so the Telegram render can lay them out under fixed headers.
# (Was six until "look_out" was dropped 2026-12-23 per user request to save
# tokens -- it was the least load-bearing field, a generic forward-looking
# line, while why_moved/read_across/memory are what readers actually use.)
# ---------------------------------------------------------------------------
_ANALYSIS_UNAVAILABLE = "(unavailable — LLM call failed; see logs.)"
_NO_MEMORY = "No earlier company/peer news was found that explains this move."
_ANALYSIS_FIELDS = ("business_model", "sentiment", "why_moved", "read_across", "memory")


def _identify_supply_chain_terms(alert, cfg):
    """One small, cheap extra Groq call per write_analysis() call -- added
    2026-12-23 per explicit user request that why_moved check three things:
    the primary ticker's own news, its industry's news, AND its supply
    chain (upstream suppliers, downstream customers, a key raw-material/
    input cost, or its closest competitor) -- e.g. a Pentagon ban on
    Chinese magnets moving Lynas, or Advantest's competing product moving
    AEM. There's no supplier/customer relationship data anywhere in this
    pipeline's watchlist (ticker/industry/sector/region only) to look this
    up for free, so this asks the model itself, using only its general
    knowledge of the company. That answer is NOT trusted as a fact --
    it's only used as search TERMS, fed into free Google News searches
    right after (see _gather_industry_peer_context/_gather_prior_coverage)
    -- so a wrong or vague guess here just means an empty/irrelevant
    search, not a hallucinated claim in the alert itself.
    Returns a list of 0-4 short strings, or [] on any failure or
    low-confidence response -- best-effort grounding, never sinks the
    alert, same shape as _recent_earnings_fact."""
    primary = alert["primary"]
    prompt = (
        f'In 2-4 short search terms (specific company names or precise themes, not generic '
        f'words), name what could most plausibly move {primary["company"]} ({primary["ticker"]})\'s '
        f'stock via its supply chain or competitive landscape: a specific raw material/input cost, '
        f'a major customer or customer industry, a key supplier, or its closest competitor and any '
        f'competing product. Reply with ONLY the terms, comma-separated, nothing else. If you are '
        f'not confident in anything specific to this company, reply with exactly "none".'
    )
    try:
        text = _run_completion(prompt, cfg, max_tokens=300)
    except Exception:  # noqa: BLE001 -- best-effort grounding, never sinks the alert
        return []
    text = text.strip().strip(".")
    if not text or text.lower() == "none":
        return []
    terms = [t.strip() for t in text.split(",") if t.strip() and t.strip().lower() != "none"]
    return terms[:4]


def _gather_industry_peer_context(alert, cfg, supply_chain_terms=()):
    """A few extra, free (non-Groq) Google News fetches beyond the one
    headline that triggered the alert: the primary mover's own industry
    (to catch a macro/policy story -- a government bill, tariff, rate
    decision -- that explains the move but would never turn up searching
    just the company's own name), each displayed peer's own name (to
    catch a competitor's product launch, earnings beat/miss, or
    stronger/weaker guidance that reads across to the primary mover), and
    each supply-chain term from _identify_supply_chain_terms (a raw
    material, a major customer, a key supplier, or a closest competitor
    the model itself named for this specific ticker).
    Added 2026-12-23 per user feedback: a real alert's why_moved missed
    that the actual driver was a US bill hitting the whole industry, and
    the user asked specifically that peers' own news -- and, separately,
    the company's actual supply chain -- be checked too, not just the
    primary company's. Runs for every alert type now (previously
    sector-only); cost is a handful of free HTTP fetches, not Groq tokens,
    so it doesn't touch LLM_ANALYSIS_MAX_TOKENS's budget, only the
    prompt's own input size. Returns "" if nothing new turns up."""
    primary = alert["primary"]
    seen_titles = {_norm(alert["headline"]["title"])}
    lines = []
    locale = _locale_for_ticker(primary["ticker"], cfg)

    industry = alert.get("industry")
    industry_query = f"{industry} stocks" if industry else None
    if industry_query:
        for r in gather_related_headlines(industry_query, cfg, max_results=3, locale=locale):
            key = _norm(r["title"])
            if key in seen_titles:
                continue
            seen_titles.add(key)
            lines.append(f'- "{r["title"]}" ({r["source"]}) [industry-wide]')

    for p in alert["peers"]:
        peer_locale = _locale_for_ticker(p["ticker"], cfg)
        for r in gather_related_headlines(p["company"], cfg, max_results=1, locale=peer_locale):
            key = _norm(r["title"])
            if key in seen_titles:
                continue
            seen_titles.add(key)
            lines.append(f'- "{r["title"]}" ({r["source"]}) [peer: {p["company"]}]')

    for term in supply_chain_terms:
        for r in gather_related_headlines(term, cfg, max_results=1, locale=locale):
            key = _norm(r["title"])
            if key in seen_titles:
                continue
            seen_titles.add(key)
            lines.append(f'- "{r["title"]}" ({r["source"]}) [supply chain: {term}]')

    if not lines:
        return ""
    return (
        "\nOther recent coverage (industry-wide, peers, and supply chain) -- check this for "
        "an industry-wide driver (policy, tariff, macro data), a peer's own news (competitor "
        "product launch, earnings, guidance), or a supply-chain driver (raw material/input "
        "cost, a major customer's demand, a key supplier) that explains or reads across to "
        f"this move:\n{chr(10).join(lines)}\n"
    )


# 48h floor = don't re-surface what _gather_industry_peer_context already
# found; 30d ceiling = old enough to plausibly be a slow-building root
# cause, not so old it's no longer connected to today's move.
_PRIOR_COVERAGE_MIN_HOURS = 48
_PRIOR_COVERAGE_MAX_DAYS = 30


def _gather_prior_coverage(alert, cfg, supply_chain_terms=()):
    """Looks 2-30 days BEFORE this alert for earlier news about the primary
    company itself, its displayed peers, or its supply chain (see
    _identify_supply_chain_terms) that could be the real root cause of
    today's move only now showing up in the price -- a supplier's earlier
    earnings warning, a customer's guidance cut, a product issue flagged
    weeks ago. Added 2026-12-23 per explicit user correction: "memory" was
    pattern-matching against past VOLATILITY (has a move like this
    happened to this ticker/industry before -- see the now-removed
    _historical_move_fact), which the user said is NOT what they want --
    they want the actual earlier news that explains THIS move, not a
    generic "this kind of thing happens" analogy. Same cost shape as
    _gather_industry_peer_context: free Google News fetches (the supply-
    chain terms themselves cost one shared Groq call, not an extra one per
    function). Returns "" if nothing turns up."""
    primary = alert["primary"]
    locale = _locale_for_ticker(primary["ticker"], cfg)
    seen_titles = {_norm(alert["headline"]["title"])}
    lines = []

    for r in gather_related_headlines(
        primary["company"], cfg, max_results=2,
        lookback_hours=_PRIOR_COVERAGE_MAX_DAYS * 24,
        min_lookback_hours=_PRIOR_COVERAGE_MIN_HOURS, locale=locale,
    ):
        key = _norm(r["title"])
        if key in seen_titles:
            continue
        seen_titles.add(key)
        lines.append(f'- "{r["title"]}" ({r["source"]}, {r["published"][:10]}) '
                      f'[about {primary["company"]} itself]')

    for p in alert["peers"]:
        peer_locale = _locale_for_ticker(p["ticker"], cfg)
        for r in gather_related_headlines(
            p["company"], cfg, max_results=1,
            lookback_hours=_PRIOR_COVERAGE_MAX_DAYS * 24,
            min_lookback_hours=_PRIOR_COVERAGE_MIN_HOURS, locale=peer_locale,
        ):
            key = _norm(r["title"])
            if key in seen_titles:
                continue
            seen_titles.add(key)
            lines.append(f'- "{r["title"]}" ({r["source"]}, {r["published"][:10]}) '
                          f'[peer: {p["company"]}]')

    for term in supply_chain_terms:
        for r in gather_related_headlines(
            term, cfg, max_results=1,
            lookback_hours=_PRIOR_COVERAGE_MAX_DAYS * 24,
            min_lookback_hours=_PRIOR_COVERAGE_MIN_HOURS, locale=locale,
        ):
            key = _norm(r["title"])
            if key in seen_titles:
                continue
            seen_titles.add(key)
            lines.append(f'- "{r["title"]}" ({r["source"]}, {r["published"][:10]}) '
                          f'[supply chain: {term}]')

    if not lines:
        return ""
    return (
        "\nEarlier coverage from before this move (2-30 days prior) -- check whether any "
        "of this is the real root cause only now showing up in the price (a supplier's "
        "earlier warning, a customer's guidance cut, a product issue flagged weeks ago, or "
        f"other supply-chain news):\n{chr(10).join(lines)}\n"
    )


def write_analysis(alert, cfg):
    """Returns {business_model, sentiment, why_moved, read_across, memory},
    all strings. On any failure returns the same shape with a clear
    unavailable marker in each field rather than raising -- a bad LLM call
    must not drop the alert itself, only degrade its commentary.

    business_model added 2026-09-18 per user request -- price-first
    detection surfaces far more, and far less familiar, names than the old
    headline-matching design ever did (small/mid-caps across 14 markets,
    not just the companies that happened to make trusted-source news), so a
    reader often has no idea what the primary mover even does.

    Sector-wide alerts get extra same-story grounding: gather_related_
    headlines() on the triggering headline's own text pulls a handful of
    other recent headlines about that SAME story (not just the one that
    triggered the alert). _gather_industry_peer_context() runs for every
    alert type (see its own docstring) and looks wider: the mover's
    industry, its peers' own names, and its supply chain (per
    _identify_supply_chain_terms). _gather_prior_coverage() looks further
    BACK (2-30 days before this alert) for earlier company/peer/supply-
    chain news that "memory" can cite as this move's real root cause --
    see that function's docstring for why this replaced the old
    volatility-pattern framing."""
    headline = alert["headline"]
    primary = alert["primary"]
    peer_desc = "; ".join(
        f'{p["company"]} ({p["ticker"]}) {p["pct"]:+.1f}%' for p in alert["peers"]
    ) or "none identified"

    context_block = ""
    if alert["type"] == "sector":
        locale = _locale_for_ticker(primary["ticker"], cfg)
        # max_results cut 5 -> 3 on 2026-10-30: trims this block's own
        # contribution to the prompt (and hence token use) a bit; 3 other
        # datapoints is still enough for write_analysis() to triangulate a
        # sector story from, same reasoning as MAX_DISPLAY_PEERS below.
        related = gather_related_headlines(headline["title"], cfg, max_results=3, locale=locale)
        if related:
            lines = "\n".join(f'- "{r["title"]}" ({r["source"]})' for r in related)
            context_block = f"\nOther recent coverage of this story:\n{lines}\n"
    # One shared supply-chain-terms call feeds both gather functions below
    # rather than each making its own -- one extra Groq call per alert, not two.
    supply_chain_terms = _identify_supply_chain_terms(alert, cfg)
    context_block += _gather_industry_peer_context(alert, cfg, supply_chain_terms)
    context_block += _gather_prior_coverage(alert, cfg, supply_chain_terms)

    facts_block = ""
    if alert.get("earnings_fact"):
        facts_block += (
            f"\nKnown recent corporate event -- treat this as the stated catalyst if it fits "
            f"the move: {alert['earnings_fact']}\n"
        )

    # Instruction text below trimmed ~35% on 2026-10-30 (reworded, not
    # re-scoped -- every behavioral rule it enforced, especially the
    # anti-hallucination constraint on why_moved and the
    # prefer-real-data-over-invented-analogy rule on memory, is still here
    # verbatim in substance) per user request to cut token use: this fixed
    # instruction block is repeated on EVERY call regardless of alert
    # content, so shaving it is pure savings with no behavior change.
    prompt = (
        f'Headline: "{headline["title"]}" (source: {headline["source"]})\n'
        f"{context_block}{facts_block}\n"
        f'Primary mover: {primary["company"]} ({primary["ticker"]}) {primary["pct"]:+.1f}% '
        f'intraday (last {primary["last"]:.2f} {primary.get("currency") or ""}, '
        f'prior close {primary["prev"]:.2f}).\n'
        f"Peers: {peer_desc}\n\n"
        "Return ONLY a JSON object with exactly these five string keys. Be specific, no "
        "preamble or filler. Ground every claim strictly in the text above -- never invent "
        "events, dates, or figures not present in it.\n"
        "{\n"
        f'  "business_model": "1-2 sentences: what {primary["company"]} actually does -- '
        'core business/revenue driver, not history or stock performance -- for someone who '
        'has never heard of it",\n'
        '  "sentiment": "One word (Bullish/Bearish/Mixed/Neutral), dash, reason clause under '
        '12 words, e.g. Bearish - investors reassessing AI capex growth assumptions",\n'
        '  "why_moved": "1-2 sentences on why the price moved. Check three things, in order: '
        '(1) the primary company\'s own news -- the headline, coverage, or a known corporate '
        'event (earnings, guidance, M&A, up/downgrade, regulatory action); (2) its industry -- '
        'a government bill/tariff/macro print hitting the whole sector; (3) its supply chain or '
        'competitive landscape, from the coverage below -- a raw material/input cost, a major '
        'customer\'s demand, a key supplier, or a competitor\'s own news (product launch, '
        'earnings beat/miss, guidance). Name a specific catalyst ONLY if explicitly stated in '
        'one of those three, and say which one. Never say \'reported earnings\'/\'beat '
        'expectations\' unless literally stated there. If none of the three gives anything, say '
        'so plainly and describe price action/sector flows instead",\n'
        '  "read_across": "1-2 sentences on the read-across for domestic/international peers, '
        'supply chain, or the wider industry",\n'
        '  "memory": "1-2 sentences: does the earlier coverage above (if given) explain or '
        'foreshadow this move -- cite the SPECIFIC earlier item (a supplier\'s earlier '
        'warning, a customer\'s guidance cut, a product issue flagged weeks ago) and how it '
        'connects. This is about this company\'s own or its peers\' PRIOR news, not a '
        '\'has this kind of thing happened before in general\' analogy -- never invent a '
        'historical parallel that is not grounded in the earlier coverage given. If no '
        f'earlier coverage was given above, or none of it explains the move, say exactly '
        f'\'{_NO_MEMORY}\'"\n'
        "}"
    )
    try:
        text = _run_completion(prompt, cfg, cfg.LLM_ANALYSIS_MAX_TOKENS, json_object=True)
        data = _extract_json_object(text)
        result = {f: str(data.get(f) or "").strip() for f in _ANALYSIS_FIELDS}
        if not result["memory"]:
            result["memory"] = _NO_MEMORY
        for f in _ANALYSIS_FIELDS:
            if f != "memory" and not result[f]:
                result[f] = _ANALYSIS_UNAVAILABLE
        return result
    except Exception as e:  # noqa: BLE001
        print(f"  LLM analysis write-up failed: {e}", file=sys.stderr)
        return {f: _ANALYSIS_UNAVAILABLE for f in _ANALYSIS_FIELDS}


# ---------------------------------------------------------------------------
# Dedup / cooldown state
# ---------------------------------------------------------------------------
def load_state(cfg):
    try:
        with open(cfg.STATE_JSON_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"alerts": {}}


def save_state(state, cfg):
    os.makedirs(os.path.dirname(cfg.STATE_JSON_PATH), exist_ok=True)
    with open(cfg.STATE_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def should_alert(state, key, cfg, cooldown_hours=None, move_asof=None):
    """One alert per story/ticker per cooldown_hours (defaults to
    cfg.COOLDOWN_HOURS), full stop -- no same-day re-alert on a deepening
    move, even a large one. Confirmed 2026-09-14: the old same-day
    delta-escalation bypass (re-alert if the move deepened by
    RE_ALERT_DELTA_PCT further) was exactly what caused Fujitsu and Applied
    Materials to each fire multiple times in one day as they drifted further
    past the threshold intraday -- unwanted noise, not a feature.
    COOLDOWN_HOURS is set long enough to span a full trading day, so a fresh
    move the next day still alerts normally once it expires.

    The override lets a distinct key namespace (e.g. "premarket:{ticker}",
    added 2026-09-18) run its own, shorter cooldown independent of that
    ticker's regular single:{ticker} cooldown -- a pre-market move and its
    later regular-session confirmation are different signals worth tracking
    separately, not one blocking the other.

    move_asof (the triggering bar's own close date, from _scan_chunk) is a
    second, independent gate added 2026-09-22: confirmed the same day that
    Mitsui Mining & Smelting (5706.T) and Isu Petasys (007660.KS) each
    re-alerted on the literal same last/prev close pair days apart, days
    that a plain time-based cooldown can't catch once it has expired (18h <
    24h between daily cycles). If this key's stored move was already for
    this exact bar date, it is not new news -- refuse regardless of how
    much cooldown time has passed."""
    entry = state["alerts"].get(key)
    if entry is None:
        return True
    if move_asof is not None and entry.get("last_move_asof") == move_asof:
        return False
    last_time = dt.datetime.fromisoformat(entry["last_alert_utc"])
    hours_since = (dt.datetime.now(UTC) - last_time).total_seconds() / 3600.0
    return hours_since >= (cfg.COOLDOWN_HOURS if cooldown_hours is None else cooldown_hours)


def _ticker_alerted_today(state, ticker, now):
    """True if `ticker` already went out as some alert's PRIMARY mover today
    (UTC calendar date). Added 2026-12-23 per explicit user request: a
    ticker shouldn't alert twice in the same day, full stop -- even across
    different alert types/keys that don't naturally block each other
    (single:{ticker} vs sector:{group} vs premarket:{ticker}), which
    COOLDOWN_HOURS alone doesn't catch since each key has its own cooldown
    clock. This deliberately overrides the earlier premarket design note
    that a pre-market move and its regular-session confirmation were worth
    tracking as separate signals -- the user's instruction takes precedence."""
    return state.get("ticker_alert_dates", {}).get(ticker) == now.date().isoformat()


def _record_alert(state, alert):
    state["alerts"][alert["key"]] = {
        "last_alert_utc": dt.datetime.now(UTC).isoformat(),
        "last_move_pct": alert["metric_pct"],
        "last_move_asof": alert.get("move_asof"),
    }
    now = dt.datetime.now(UTC)
    state.setdefault("ticker_alert_dates", {})[alert["primary"]["ticker"]] = now.date().isoformat()


def _recently_failed_analysis(state, key, cfg):
    """True if this key's write_analysis() call failed within the last
    FAILED_ANALYSIS_RETRY_HOURS. A short, independent backoff from the full
    COOLDOWN_HOURS cooldown (which only starts once mark_sent() is called,
    i.e. an alert was actually delivered) -- without this, a story whose
    analysis keeps failing (a sustained Groq 429, a malformed response,
    anything) was retried every single ~15-20 min poll cycle forever, since
    should_alert() never blocks a dropped/unsent alert. Confirmed 2026-10-30
    as the likely cause of one model's 200K-tokens/day quota being consumed
    by ~3,500 calls/24h against a log of only a handful of real sends."""
    entry = state.get("failed_analysis", {}).get(key)
    if entry is None:
        return False
    last_time = dt.datetime.fromisoformat(entry["last_attempt_utc"])
    hours_since = (dt.datetime.now(UTC) - last_time).total_seconds() / 3600.0
    return hours_since < cfg.FAILED_ANALYSIS_RETRY_HOURS


def _record_failed_analysis(state, key):
    state.setdefault("failed_analysis", {})[key] = {
        "last_attempt_utc": dt.datetime.now(UTC).isoformat(),
    }


def _clear_failed_analysis(state, key):
    state.setdefault("failed_analysis", {}).pop(key, None)


# ---------------------------------------------------------------------------
# Audit log -- output/ (unlike data/, this is meant to be human-browsable /
# committed, same convention as the other briefs' output/*.md and *.json)
# ---------------------------------------------------------------------------
_LOG_MAX_ENTRIES = 2000


def _log_entry(alert):
    return {
        "alert_utc": dt.datetime.now(UTC).isoformat(),
        "type": alert["type"],
        "headline": alert["headline"]["title"],
        "source": alert["headline"]["source"],
        "url": alert["headline"]["url"],
        "market_name": alert["market_name"],
        "primary": alert["primary"],
        "peers": alert["peers"],
        "analysis": alert.get("analysis"),
    }


def append_log(alerts, cfg):
    if not alerts:
        return
    try:
        with open(cfg.OUT_LOG_JSON_PATH, "r", encoding="utf-8") as f:
            log = json.load(f)
    except FileNotFoundError:
        log = []
    log.extend(_log_entry(a) for a in alerts)
    log = log[-_LOG_MAX_ENTRIES:]
    os.makedirs(os.path.dirname(cfg.OUT_LOG_JSON_PATH), exist_ok=True)
    with open(cfg.OUT_LOG_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(log, f, indent=2, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Shared by both sector-wide groupings in run_cycle() (industry-level and
# region+sector-level) -- same qualify/threshold/cooldown/append logic
# either way, just fed a different group. Appends to `alerts` in place
# rather than returning anything; a no-op if the group doesn't qualify.
# ---------------------------------------------------------------------------
def _build_sector_alert(group_label, moves, watchlist, cfg, state, alerts, headline_query, now, industry=None):
    if len(moves) < cfg.SECTOR_MIN_PEERS:
        return
    result = _median_breadth(moves, cfg)
    if not result["qualifies"]:
        return
    # The group has no single "subject" the way a single-stock ticker does
    # -- use its biggest mover as the primary line, and the rest (up to
    # MAX_DISPLAY_PEERS) as the peers list. Median/breadth can qualify a
    # group even when no single member has cleared 5% itself (confirmed
    # 2026-09-18: Petronas Chemical at -3.29%, Symrise at -2.51% both
    # surfaced as a sector alert's "primary" mover) -- per user request,
    # only show a sector story whose biggest mover is itself a genuine
    # >=5% move, same bar as a single-stock alert.
    ranked = sorted(moves.items(), key=lambda kv: -abs(kv[1]["pct"]))
    top_ticker, top_move = ranked[0]
    if abs(top_move["pct"]) < cfg.SINGLE_STOCK_MOVE_PCT:
        return
    # Skip if this ticker is already another alert's primary this cycle --
    # the industry and region+sector groupings can both catch the same
    # underlying story, and a near-duplicate write-up isn't worth a second
    # Groq call.
    if any(a["primary"]["ticker"] == top_ticker for a in alerts):
        return
    key = f"sector:{_norm(group_label)}"
    if not should_alert(state, key, cfg, move_asof=top_move.get("asof")):
        return
    if _ticker_alerted_today(state, top_ticker, now):
        return
    peers = [
        {"ticker": t, "company": watchlist[t]["company_name"], "pct": m["pct"]}
        for t, m in ranked[1:1 + cfg.MAX_DISPLAY_PEERS]
    ]
    headline = _find_headline(headline_query, cfg, locale=_locale_for_ticker(top_ticker, cfg), ticker=top_ticker)
    alerts.append({
        "type": "sector", "headline": headline, "key": key,
        "metric_pct": result["median_pct"], "move_asof": top_move.get("asof"),
        "market_name": market_name_for_ticker(top_ticker),
        "primary": {
            "ticker": top_ticker, "company": watchlist[top_ticker]["company_name"],
            "pct": top_move["pct"], "last": top_move["last"], "prev": top_move["prev"],
            "currency": top_move.get("currency"),
        },
        "peers": peers,
        "industry": industry,
        "median_pct": result["median_pct"],
        "breadth_share_pct": result["breadth_share_pct"],
        "earnings_fact": _recent_earnings_fact(top_ticker, now, cfg),
    })


# ---------------------------------------------------------------------------
# Main cycle
# ---------------------------------------------------------------------------
def run_cycle(cfg):
    """Evaluate one poll cycle and return (alerts, state). Does NOT persist
    anything -- the caller must call mark_sent() for each alert Telegram
    actually delivered, then persist() once, so a failed send doesn't burn
    the cooldown on a story the user never actually received."""
    watchlist = load_watchlist(cfg)
    state = load_state(cfg)
    now = dt.datetime.now(UTC)
    state["last_run_utc"] = now.isoformat()

    scanned = scan_watchlist_moves(watchlist, cfg)
    # Qualification only looks at tickers whose home market is currently in
    # its regular session (_tradeable_now) -- a move's size relative to its
    # last close is real and correct even while that market is shut, but
    # letting it qualify a NEW alert at an arbitrary point during the
    # following closed-market gap is what actually needs fixing (see that
    # function's docstring). scanned (unfiltered) is still used below for
    # peer DISPLAY, so a qualifying alert can still show a same-industry
    # name whose own market happens to be closed right now.
    tradeable = {t: m for t, m in scanned.items() if _tradeable_now(t, now, cfg)}

    alerts = []

    # -- Single-stock: any watchlist ticker that itself cleared the bar -----
    for ticker, move in tradeable.items():
        if abs(move["pct"]) < cfg.SINGLE_STOCK_MOVE_PCT:
            continue
        key = f"single:{ticker}"
        if not should_alert(state, key, cfg, move_asof=move.get("asof")):
            continue
        if _ticker_alerted_today(state, ticker, now):
            continue
        info = watchlist[ticker]
        headline = _find_headline(info["company_name"], cfg, locale=_locale_for_ticker(ticker, cfg), ticker=ticker)
        peers = same_group_peers(ticker, info["industry"], watchlist, scanned, cfg.MAX_DISPLAY_PEERS)
        alerts.append({
            "type": "single_stock", "headline": headline, "key": key,
            "metric_pct": move["pct"], "move_asof": move.get("asof"),
            "market_name": market_name_for_ticker(ticker),
            "primary": {
                "ticker": ticker, "company": info["company_name"], "pct": move["pct"],
                "last": move["last"], "prev": move["prev"], "currency": move.get("currency"),
            },
            "peers": peers,
            "industry": info["industry"],
            "earnings_fact": _recent_earnings_fact(ticker, now, cfg),
        })

    # -- US pre-market: a live, still-forming move, not a regular-session ---
    # one -- only checked during the pre-market window itself (see
    # scan_premarket_moves's docstring for the cost reasoning), and tracked
    # under its own "premarket:{ticker}" cooldown key so a repeat pre-market
    # move isn't blocked by that ticker's regular single:{ticker} cooldown.
    # It's still subject to _ticker_alerted_today like every other alert
    # type, though -- the user does not want the same ticker twice in one
    # day even if one appearance was a pre-market move and the other its
    # regular-session confirmation.
    if _is_us_premarket_now(now):
        premarket = scan_premarket_moves(watchlist, cfg)
        for ticker, move in premarket.items():
            if abs(move["pct"]) < cfg.SINGLE_STOCK_MOVE_PCT:
                continue
            key = f"premarket:{ticker}"
            if not should_alert(state, key, cfg, cooldown_hours=cfg.PREMARKET_COOLDOWN_HOURS):
                continue
            if _ticker_alerted_today(state, ticker, now):
                continue
            info = watchlist[ticker]
            headline = _find_headline(info["company_name"], cfg, locale=_locale_for_ticker(ticker, cfg), ticker=ticker)
            peers = same_group_peers(ticker, info["industry"], watchlist, scanned, cfg.MAX_DISPLAY_PEERS)
            alerts.append({
                "type": "single_stock", "headline": headline, "key": key,
                "metric_pct": move["pct"],
                "market_name": f"{market_name_for_ticker(ticker)} (pre-market)",
                "primary": {
                    "ticker": ticker, "company": info["company_name"], "pct": move["pct"],
                    "last": move["last"], "prev": move["prev"], "currency": move.get("currency"),
                },
                "peers": peers,
                "industry": info["industry"],
                "earnings_fact": _recent_earnings_fact(ticker, now, cfg),
            })

    # -- Sector-wide: two independent groupings over `tradeable`, both fed
    # through _build_sector_alert (shared qualify/threshold/cooldown logic,
    # factored out below to avoid duplicating it twice). Industry-level
    # catches a tight, genuinely global story (e.g. a semis-wide selloff);
    # region+sector-level (added 2026-09-21) catches a country/policy-driven
    # rally that spans several fine industries within one broad sector but
    # wouldn't reach SECTOR_MIN_PEERS in any single fine industry bucket on
    # its own -- confirmed real: "China pharma stocks rally on a Beijing
    # five-year plan" split across three separate GICS industries. Both
    # grouped from `tradeable`, not `scanned` -- a group spans many
    # markets/regions at once, so without this a story could "qualify" on
    # the strength of several already-closed markets' stale prior-session
    # moves rather than anything actually live right now.
    #
    # _build_sector_alert skips a ticker already used as another alert's
    # primary this cycle -- when both groupings catch overlapping ground
    # (e.g. one company's move counted toward both its fine industry and
    # its region+sector group), that's the same underlying story, so it
    # doesn't need (and shouldn't burn) a second Groq write-up.
    for industry, moves in _group_by_industry(watchlist, tradeable).items():
        _build_sector_alert(industry, moves, watchlist, cfg, state, alerts, f"{industry} stocks",
                             now, industry=industry)

    for (region_group, sector), moves in _group_by_region_sector(watchlist, tradeable).items():
        _build_sector_alert(f"{region_group}:{sector}", moves, watchlist, cfg, state, alerts,
                             f"{region_group} {sector} stocks", now)

    # Paced, not back-to-back -- Groq's free tier is 8,000 tokens/minute
    # (verified via their docs), tighter than it sounds once you count each
    # call's ~700-token max output plus its prompt: more than ~6-8 calls in
    # a minute reliably 429s. A quiet cycle (the common case, cooldown
    # suppresses repeats for 18h) pays nothing extra; a busy one spends time
    # here rather than silently degrading most of its write-ups.
    #
    # Alerts whose write_analysis() still failed after its own in-call
    # retries are dropped here rather than sent -- confirmed 2026-09-22:
    # 98 of the last 206 logged alerts (48%) had failed analysis, each one
    # still sent to Telegram as a card full of "(unavailable)" lines, and
    # each failed attempt had already burned up to
    # 1 + LLM_RATE_LIMIT_MAX_RETRIES calls' worth of prompt tokens against
    # the same exhausted per-minute quota for nothing. Dropping a failed
    # alert here means should_alert()'s key never gets recorded (mark_sent
    # is only called for what's actually returned) -- but a key whose price
    # move keeps qualifying every cycle (e.g. a multi-day selloff) would
    # then retry the SAME failing call every single ~15-20 min cycle
    # forever, with nothing to stop it. _recently_failed_analysis() is that
    # stop: a short, independent backoff (FAILED_ANALYSIS_RETRY_HOURS) that
    # skips even attempting the call again until it expires, separate from
    # the full-length COOLDOWN_HOURS that only starts on an actual send.
    import time as _time
    sendable = []
    calls_made = 0
    for alert in alerts:
        key = alert["key"]
        if _recently_failed_analysis(state, key, cfg):
            print(f"  Skipping {alert['primary']['company']} ({alert['primary']['ticker']}) "
                  f"-- its last analysis attempt failed within the last "
                  f"{cfg.FAILED_ANALYSIS_RETRY_HOURS}h, backing off", file=sys.stderr)
            continue
        if calls_made > 0:
            _time.sleep(cfg.LLM_CALL_PACING_SECONDS)
        calls_made += 1
        alert["analysis"] = write_analysis(alert, cfg)
        if alert["analysis"]["why_moved"] == _ANALYSIS_UNAVAILABLE:
            print(f"  LLM analysis failed for {alert['primary']['company']} "
                  f"({alert['primary']['ticker']}) -- skipping send, will retry after backoff",
                  file=sys.stderr)
            _record_failed_analysis(state, key)
            continue
        _clear_failed_analysis(state, key)
        sendable.append(alert)

    print(f"Qualifying alert(s) this cycle: {len(sendable)} "
          f"({len(alerts) - len(sendable)} dropped for failed LLM analysis or backoff)")
    return sendable, state


def mark_sent(alert, state):
    """Call once an alert has actually been delivered to Telegram -- this is
    what starts its cooldown. Never call this for an alert whose send failed."""
    _record_alert(state, alert)


def persist(state, sent_alerts, cfg):
    """Save cooldown state and append the audit log -- call once per cycle,
    after all sends have been attempted, with only the alerts that mark_sent
    was called for."""
    save_state(state, cfg)
    append_log(sent_alerts, cfg)
