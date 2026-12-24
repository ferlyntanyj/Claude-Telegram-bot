"""
Tuning knobs for the global major-news Telegram alert. Consumed by
major_news_engine.py via the thin major_news_alert.py wrapper.

Unlike the scheduled digests (morning/evening/semis brief), this is meant to
be a near-real-time alert stream: one run = one poll cycle via GitHub Actions
(.github/workflows/major_news_alert.yml) so it doesn't depend on this machine
being on. It only sends a Telegram message when a qualifying move is found,
rather than always producing a digest.

Price-first (redesigned 2026-09-18, see major_news_engine's module
docstring for the full "why"): every cycle scans the ENTIRE curated
watchlist (data/global_watchlist.csv, built by global_watchlist_build.py)
for price moves via Yahoo Finance, rather than scanning headlines first and
trying to match them to watchlist names. A headline is only looked up
afterwards, per qualifying mover, for display/grounding -- it can no longer
suppress a real move just because it used unexpected phrasing or wasn't in
a covered feed, which was the old design's structural weakness.

Two trigger paths, both ending in the same Telegram format (market/time,
primary mover, a one-line business-model blurb (added 2026-09-18 -- price-
first detection surfaces far more, and far less familiar, names than
headline-matching ever did), a "Sentiment" line, an "Analysis" section with
why-it-moved + industry read-across, up to MAX_DISPLAY_PEERS peer movements,
and a "Memory" line citing earlier company/peer news (2-30 days prior) that
explains this move, if any was found (redefined 2026-12-23 -- used to be a
generic historical-volatility parallel; "Look out" also dropped the same
day to save tokens -- see major_news_alert.render_telegram):
  1. Single-stock: any watchlist ticker whose own move clears
     SINGLE_STOCK_MOVE_PCT. Peers shown alongside it come from other
     watchlist names in the same industry (major_news_engine.same_group_peers),
     computed for free from the same scan -- no LLM call.
  2. Sector-wide: this cycle's movers are grouped by the watchlist's real
     `industry` classification (not an LLM-guessed peer basket); if a
     group's MEDIAN move clears SECTOR_MEDIAN_MOVE_PCT (or enough of it
     individually clears SECTOR_BREADTH_MOVE_PCT), it qualifies. Median/
     breadth rather than a plain average, deliberately -- a single outlier
     in a large group shouldn't be able to drag a mean over the line. The
     group's biggest mover becomes the "primary" line; the rest become its
     peers.

write_analysis() (Groq) is the only LLM call left anywhere in this
pipeline, once per qualifying alert -- it also grounds sector-wide write-ups
in a handful of other recent headlines about the same story
(major_news_engine.gather_related_headlines), same as before.
"""

# ---------------------------------------------------------------------------
# Output / state
# ---------------------------------------------------------------------------
WATCHLIST_CSV_PATH = "../data/global_watchlist.csv"
STATE_JSON_PATH = "../data/alert_state.json"
OUT_LOG_JSON_PATH = "../output/major_news_alert_log.json"  # append-only run log, for auditing

GOOGLE_NEWS_LOCALE = ("en-US", "US", "US:en")

# ---------------------------------------------------------------------------
# Per-market Google News locale override, keyed by ticker suffix -- added
# 2026-10-30 after the user flagged that almost every single-stock alert for
# a non-US name came back "(no specific news story found)" followed by
# generic filler. Root cause: every lookup ran against the en-US edition
# above, for every market. Verified empirically against news.google.com/rss
# (checked each combo's returned <link> to catch a silent fallback to
# US:en): most Asian markets have NO English-language edition of their own
# -- en-KR/en-TH/en-TW/en-VN/en-HK all silently redirect back to US:en -- but
# DO have a working native-language edition, and an English company-name
# query against that native edition still surfaces native-press coverage
# (confirmed: "Advantest" queried against ja/JP/JP:ja returned Nikkei's and
# Bloomberg Japan's actual earnings-upgrade story for 6857.T -- the exact
# alert that came back empty against en-US in the live log). Markets with a
# genuine working English edition (SG, MY, ID, IN, AU, GB, CA) use that
# instead, to keep results in English; everything else uses its native
# edition -- the LLM write-up handles non-English source text fine, it only
# needs to produce English output, not read English input.
# Any suffix not listed here falls back to GOOGLE_NEWS_LOCALE (en-US).
# ---------------------------------------------------------------------------
GOOGLE_NEWS_LOCALE_BY_SUFFIX = {
    ".T": ("ja", "JP", "JP:ja"),
    ".KS": ("ko", "KR", "KR:ko"),
    ".SI": ("en-SG", "SG", "SG:en"),
    ".HK": ("zh-HK", "HK", "HK:zh-Hant"),
    ".KL": ("en-MY", "MY", "MY:en"),
    ".JK": ("en-ID", "ID", "ID:en"),
    ".BK": ("th", "TH", "TH:th"),
    ".VN": ("vi", "VN", "VN:vi"),
    ".TW": ("zh-TW", "TW", "TW:zh-Hant"),
    ".TWO": ("zh-TW", "TW", "TW:zh-Hant"),
    ".SS": ("zh-CN", "CN", "CN:zh-Hans"),
    ".SZ": ("zh-CN", "CN", "CN:zh-Hans"),
    ".NS": ("en-IN", "IN", "IN:en"),
    ".BO": ("en-IN", "IN", "IN:en"),
    ".AX": ("en-AU", "AU", "AU:en"),
    ".L": ("en-GB", "GB", "GB:en"),
    ".TO": ("en-CA", "CA", "CA:en"),
}

# Peers shown in the Telegram message's "Peers movement" section, for BOTH
# alert types (see major_news_engine.same_group_peers / the sector-group
# ranking in run_cycle) -- not the same as SECTOR_MIN_PEERS below, which
# gates qualification, not display. Cut 4 -> 3 on 2026-10-30 (alongside the
# move-threshold tightening above) purely to shave a few tokens off
# write_analysis()'s peer_desc line in every single prompt -- a small,
# no-downside trim, unlike the threshold change which actually drops coverage.
MAX_DISPLAY_PEERS = 3

# ---------------------------------------------------------------------------
# Price scan -- chunked yf.download() batching over the full watchlist every
# cycle (major_news_engine.scan_watchlist_moves), not per-ticker calls; see
# that function's docstring for why (~1,400 names, every ~15-20 min, would
# be far too slow/rate-limit-fragile one ticker at a time). The real fix for
# a move firing outside its own market's hours is the _tradeable_now() gate
# in major_news_engine.py, not this scan mechanism -- a per-ticker
# fast_info-based alternative was tried and reverted 2026-09-18 (see that
# module's comments): it doesn't actually differ from this mathematically,
# just slower.
# ---------------------------------------------------------------------------
PRICE_SCAN_CHUNK_SIZE = 250
PRICE_SCAN_MAX_PASSES = 2          # retry only a chunk's still-missing tickers, not the whole chunk
PRICE_SCAN_RETRY_COOLDOWN_SECONDS = 20

# Added 2026-09-22 per user request: Yahoo's feed is ~15-20 min delayed, so
# the first few minutes of any exchange's own session can still show a
# stale pre-open indication or a thin, unsettled first print rather than a
# real reflection of where the stock has opened -- not a real move, just
# noise the delayed feed hasn't caught up on yet. major_news_engine.
# _tradeable_now() withholds qualification (not the scan itself) for this
# many minutes after EVERY exchange's own session open (the session table
# already covers all of them), so no new alert can fire on it, on any
# market. Raised from 15 to 30 on 2026-12-24 per user request, after an
# alert fired on a price that was still showing the prior day's close.
MARKET_OPEN_GRACE_MINUTES = 30

# ---------------------------------------------------------------------------
# US pre-market -- deliberately narrow, US-only (see
# major_news_engine.scan_premarket_moves's docstring for why not every
# market). Only runs during the ~5.5h pre-market window itself, threaded
# per-ticker .info calls (heavier than the regular scan's batched daily
# bars, which is why this isn't just folded into PRICE_SCAN_* above and
# isn't run outside that window). PREMARKET_COOLDOWN_HOURS is deliberately
# shorter than the regular COOLDOWN_HOURS (18h): a pre-market move and its
# later regular-session confirmation are different signals, tracked under a
# separate "premarket:{ticker}" key so one doesn't block the other.
# ---------------------------------------------------------------------------
PREMARKET_SCAN_MAX_WORKERS = 8
PREMARKET_COOLDOWN_HOURS = 12.0

# ---------------------------------------------------------------------------
# Move thresholds -- SINGLE_STOCK_MOVE_PCT raised 5.0 -> 6.0 and
# SECTOR_MEDIAN_MOVE_PCT/SECTOR_MIN_PEERS tightened 2026-10-30 per user
# request to cut total Groq token use (each qualifying alert = one
# write_analysis() call). Checked against the real 428-entry alert log
# before picking 6.0: raising the single-stock bar from 5% to 6% would have
# dropped ~48% of logged alerts (423 of 428 cleared 5%, only 222 cleared
# 6%) -- roughly halves call volume for a one-point move in the bar, a much
# bigger lever than trimming any one prompt. Go higher (7.0 drops ~72% of
# the same set) if the free-tier budget is still tight after this.
# ---------------------------------------------------------------------------
SINGLE_STOCK_MOVE_PCT = 6.0
SECTOR_MEDIAN_MOVE_PCT = 3.5
SECTOR_BREADTH_MOVE_PCT = 2.0     # per-peer bar used for the breadth check
SECTOR_BREADTH_SHARE_PCT = 60.0   # % of the industry group that must clear it
SECTOR_MIN_PEERS = 4              # fewer than this and "median"/"breadth" isn't meaningful

# Cooldown: one alert per story/ticker per this many hours, full stop -- even
# a further-deepening move doesn't re-trigger within the window (that used to
# be allowed via a delta-escalation bypass; removed 2026-09-14 after it caused
# Fujitsu and Applied Materials to each fire multiple times in one day as they
# drifted further past the threshold intraday). Set to span a full trading
# day (not exactly 24h, so a fresh move at the next day's open isn't blocked
# by an alert that fired late in the prior session) so "once per day, unless
# it moves >=5% again the next day" is the practical behaviour.
COOLDOWN_HOURS = 18.0

# Added 2026-10-30: a separate, much shorter backoff for a story whose
# write_analysis() call FAILED (vs. COOLDOWN_HOURS above, which only starts
# once an alert is actually sent). Without this, a ticker whose price move
# keeps qualifying every cycle while its analysis keeps failing (a sustained
# Groq 429, for example) retried that same failing call every single
# ~15-20 min poll cycle indefinitely -- the likely cause of one model's
# 200K-tokens/day quota being burned by ~3,500 calls/24h against a log of
# only a handful of real sends. 2h backs off well past any transient
# per-minute/per-day quota blip while still retrying several times within
# the same trading day.
FAILED_ANALYSIS_RETRY_HOURS = 2.0

# ---------------------------------------------------------------------------
# LLM (Groq API -- free tier, no credit card required; needs GROQ_API_KEY
# set, from a key created at console.groq.com. Gemini's free tier was tried
# first but requires paid billing for requests originating from the EEA/UK/
# Switzerland, which GitHub Actions runners can't reliably avoid.)
#
# llama-3.3-70b-versatile was deprecated by Groq on 2026-06-17 (confirmed via
# a live 404 model_not_found from the API on 2026-09-11 -- Groq's own docs
# pages were still claiming it was current when checked the same day, so
# trust runs against the real API over their docs if this drifts again).
# ---------------------------------------------------------------------------
# Switched from openai/gpt-oss-120b -> qwen/qwen3.8-27b on 2026-10-30. Groq's
# free-tier rate limits are tracked per model, not per account -- this alert
# and earnings_analysis.py share one GROQ_API_KEY but were both calling
# openai/gpt-oss-120b, so they drew from the same 200K-tokens/day bucket and
# could starve each other (confirmed via a real 429 during testing).
# earnings_analysis.py stays on openai/gpt-oss-120b; putting this alert on a
# different model (identical free-tier limits: 30 RPM/1K RPD/8K TPM/200K TPD,
# per console.groq.com/docs/rate-limits checked live the same day -- no
# DeepSeek model is offered on Groq's free tier) gives each pipeline its own
# separate quota instead.
LLM_MODEL = "qwen/qwen3.8-27b"
# The analysis call returns 5 JSON-structured sections (business_model/
# sentiment/why_moved/read_across/memory -- "look_out" dropped 2026-12-23)
# instead of one blob -- more headroom than the old single-paragraph
# LLM_SIGNIFICANCE_MAX_TOKENS=300.
# Sector-wide alerts' prompt also grows with related-coverage context
# (gather_related_headlines), so this has a bit of margin beyond that.
# Trimmed from 800 -> 500 on 2026-09-22, then 500 -> 350 on 2026-10-30 to
# cut token use -- raised back to 900 on 2026-12-18 after that 350 cut
# turned out to silently break EVERY alert for ~7 weeks straight
# (output/major_news_alert_log.json stopped updating the exact day of the
# cut; confirmed via live GitHub Actions logs: every qualifying alert
# failing with Groq's json_object mode itself rejecting the call --
# json_validate_failed, empty failed_generation -- before any content ever
# came back). Root cause: LLM_MODEL is a reasoning model, and
# max_completion_tokens is spent on its HIDDEN reasoning tokens before any
# visible JSON content, even at reasoning_effort="low" -- 350 total wasn't
# enough headroom to also finish a full six-field JSON object once
# reasoning ate into it, where the pre-reasoning-model 500 had been. This
# is a ceiling against a runaway response, not the normal length (six short
# fields plus JSON punctuation is ~200-300 tokens of VISIBLE content), but
# it has to cover the invisible reasoning spend too, which doesn't shrink
# just because this field does -- the real token-use lever is the prompt's
# own instruction text (trimmed separately in write_analysis) and, far
# more, the number of calls made at all (see SINGLE_STOCK_MOVE_PCT above).
LLM_ANALYSIS_MAX_TOKENS = 900
# Free tier is 8,000 tokens/minute (verified via Groq's docs 2026-09-15) --
# tighter than the 30 requests/minute cap once each call's ~700-token max
# output plus its prompt is counted. Confirmed 2026-09-18: the price-first
# redesign's very first cycle surfaced 52 qualifying alerts at once (every
# cooldown key was new that first time), firing write_analysis() back-to-back
# and failing 60/66 write-ups that cycle to 429s. Cooldown means a burst
# that size should be rare going forward, but a genuinely volatile day could
# still produce a similar one -- pacing calls (run_cycle) and retrying a 429
# with backoff (_run_completion) together absorb that instead of silently
# degrading most of a busy cycle's alerts.
LLM_CALL_PACING_SECONDS = 10
# Cut from 2 -> 1 on 2026-09-22, alongside major_news_engine.run_cycle now
# dropping (not sending) any alert whose analysis still fails: re-hitting
# the SAME per-minute quota window a second and third time in immediate
# succession (previously up to 3 attempts per alert: 1 + 2 retries) was
# pure waste whenever a burst had genuinely exhausted that window --
# confirmed 2026-09-22, 48% of logged alerts had failed analysis despite
# those in-call retries. A failed alert is now cheaply retried a whole
# cycle later instead (~15-20 min, well past any per-minute reset), so one
# immediate retry is enough to absorb a single transient blip without
# spending extra tokens chasing a quota that's still exhausted.
LLM_RATE_LIMIT_MAX_RETRIES = 1
LLM_RATE_LIMIT_RETRY_SECONDS = 20

# ---------------------------------------------------------------------------
# Source trust -- gather_related_headlines() (the only news-fetching this
# alert does now, used for both the display headline and sector-wide LLM
# grounding) has no other quality signal of its own: it's a raw, targeted
# Google News search per mover/industry, which surfaces whatever exists
# regardless of quality. The old headline-first design's SOURCE_WEIGHTS
# allowlist was dropped as part of the 2026-09-18 redesign on the
# assumption it was only needed for that design's broad, unscoped headline
# scan -- wrong: confirmed the same day that a *targeted* per-company search
# just as readily surfaces Seeking Alpha, 24/7 Wall St., marketscreener.com,
# Moneycontrol.com, and Dalal Street Investment Journal (opinion/contributor
# or low-tier aggregator content, not primary reporting) ahead of any real
# wire in Google News' own ranking. Restored here, same allowlist shape and
# roughly the same tier as before. Being strict has no functional downside
# now that a headline is display/grounding only, not the trigger: on a miss,
# _find_headline() already falls back to its "no specific news story found"
# placeholder, which is a better outcome than a clickbait source.
# ---------------------------------------------------------------------------
SOURCE_WEIGHTS = {
    # Primary tier
    "Bloomberg": 10, "bloomberg": 10, "Bloomberg Technology": 10, "Reuters": 10, "Reuters Technology": 10,
    "Nikkei Asia": 10, "Nikkei Asian Review": 10, "Nikkei": 9,
    "South China Morning Post": 10, "SCMP": 10, "scmp": 10,
    "Wall Street Journal": 10, "WSJ": 10, "The Wall Street Journal": 10,
    "Washington Post": 10, "The Washington Post": 10, "washingtonpost": 10,
    "Financial Times": 10, "ft": 10,
    # Secondary tier -- major wires / desks, kept for global breadth
    "Associated Press": 7, "AP News": 7, "AP Business": 7,
    "Yonhap": 6, "Yonhap News Agency": 6, "Kyodo News": 6,
    "Japan Wire by Kyodo News": 6,  # Kyodo's own sub-brand; doesn't exact-match "Kyodo News"
    "Caixin": 6, "Caixin Global": 6,
    "The Straits Times": 6, "Straits Times": 6, "The Business Times": 6, "Business Times": 6,
    "CNBC": 6, "CNBC Markets": 6, "MarketWatch": 6, "Barron's": 6,
    "The Economist": 7,
    "Jakarta Post - Home": 6, "Jakarta Post": 6, "Star": 6, "Edge Malaysia": 6,
    # Native-script equivalents for the markets switched to a native-language
    # Google News edition above (GOOGLE_NEWS_LOCALE_BY_SUFFIX) -- the same
    # outlets as the English-named entries, as they actually appear in that
    # edition's own <source> tag. Best-effort initial pass (major national
    # papers/wires only), not exhaustive -- refine as real misses show up in
    # output/major_news_alert_log.json. Global wires (Reuters/Bloomberg/SCMP)
    # keep their English brand name even inside these editions, so they
    # already match the entries above without needing a native-script copy.
    "日本経済新聞": 9,  # Nikkei
    "共同通信": 6,  # Kyodo News
    "朝日新聞": 7,  # Asahi Shimbun
    "読売新聞": 7,  # Yomiuri Shimbun
    "연합뉴스": 6,  # Yonhap
    "조선일보": 6,  # Chosun Ilbo
    "중앙일보": 6,  # JoongAng Ilbo
    "한국경제": 6,  # Korea Economic Daily
    "财新": 6, "財新": 6,  # Caixin (simplified/traditional)
    "南华早报": 10, "南華早報": 10,  # South China Morning Post (simplified/traditional)
}
DEFAULT_SOURCE_WEIGHT = 0   # unknown source -> dropped
MIN_SOURCE_WEIGHT = 6       # higher bar than the digests -- this is an alert, not a scan

# ---------------------------------------------------------------------------
# Catalyst grounding -- added 2026-10-30 per user feedback that
# write_analysis()'s "why_moved" is almost always generic filler. Rather
# than asking the LLM to find a catalyst unaided, run_cycle() hands it a
# cheap, deterministic fact when it exists, computed before the Groq call:
# whether the mover reported earnings recently (_recent_earnings_fact, a
# very common real catalyst that no news search is required to confirm).
#
# A second fact, _historical_move_fact (whether this ticker/industry had
# crossed this alert's own threshold before, per our own alert log), used
# to ground "memory" the same way -- removed 2026-12-23 per explicit user
# correction: "memory" isn't supposed to be about past VOLATILITY at all,
# it's supposed to cite actual earlier news about the company/its peers
# that explains THIS move. See major_news_engine._gather_prior_coverage.
# ---------------------------------------------------------------------------
EARNINGS_LOOKBACK_HOURS = 72  # how recent a reported-earnings date counts as this move's catalyst

# ---------------------------------------------------------------------------
# HTTP -- used by gather_related_headlines()'s targeted per-mover/per-industry
# Google News search (the only news-fetching this alert does now).
# ---------------------------------------------------------------------------
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
HTTP_TIMEOUT_SECONDS = 15
