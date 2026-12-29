# Breakout diagnostics for a new paper run

The default is off. For a separately approved paper release, set
`PAPER_BREAKOUT_DIAGNOSTICS=true` in the **process environment** of both
the collector and the pattern worker. Leave `LIVE_TRADING_ENABLED=false`.
Use a fresh paper cohort. The release changes the frozen file fingerprints.
Keep the existing journals on their original release. To stop recording,
unset the diagnostic flag at the next safe start. The logger has no API client.

Each process appends to a local JSONL file beside its own journal. Use a
private writable state directory with one writer per role. Each file rotates
at 16 MiB with one previous segment. Preserve both segments privately before
they rotate. The daemon writer has a 256-event queue. Errors, queue drops,
restarts and a crash before draining may lose observations. Files use public
market identifiers, integer timestamps, counts and fixed labels. Keep both
files off Git and out of the container build context.

## Pinned collector compatibility

Use `deploy/collector-3b5a5c2a.patch` only for the collector whose unmodified
`strategy_lab.py` has SHA-256
`3b5a5c2a15b4e777441a2a8de75901659b66db5f4df7af828808aea24226fa00`.
Apply in a scratch tree with LF line endings via
`git -c core.autocrlf=false apply --unidiff-zero`. The resulting file must hash to
`5ee5ab2e80c481a5b249a6d2649d2618007c623e3435c2f142c6d06ed38d3293`.
These are the same logging calls, anchored around the collector's existing
pool overrides. Verify the installed OHLCV client matches the original
release base. Keep existing read-only mounts and replace only these two
modules, adding the diagnostic logger and offline reader. Check the old
Compose recipe, original image and mount hashes before starting. Retain
them for rollback. Do not restart the pattern or alert containers. If
startup verification fails, restore the original worker recipe and verify
the original image, module hashes, application health and paper positions.
Never rewind the journal to roll back a code change.

## Interpreting evidence

* `breakout-decisions.jsonl` records evaluated 1m failures before paper journal
  insertion. Match the confirmed journal outcome by source sequence, mint and
  signal before counting. Match the pool and strategy cutoff as well. Use
  `as_of` in Unix seconds, not the log time. The condition mirrors the frozen
  check over the last 11 bars, oldest first. For stale results it also records
  the latest open and most recent closed minute. A later revision cannot
  explain a rejection retroactively.
* `breakout-collector.jsonl` records the plan after any watch-only reservation,
  schedule backoff, selected polls, attempted HTTP calls after pacing, HTTP
  status (0 for a transport exception), failure or rate limit, cache use,
  the ten most recent returned opens, the return from journal storage and
  cycle end. A dispatch means the client was called, not confirmed network
  delivery. Retry attempts start at 1. A 200 response can still fail parsing.
  A stored event can represent an upsert and does not prove visibility to a
  reader in another transaction. The plan's independent DEX Screener tuples
  contain mint, pool and either null or [receipt_ms, rolling_5m_buys,
  rolling_5m_sells]. Unknown counts remain null.
* Use monotonically increasing serials within each process session and UTC
  `at_ms` across processes. Exclude incomplete cycles, gaps, increases in
  drops, missing pool identity, clock ambiguity and unverified intervals
  from any negative inference. Match the active pool and all closed minutes
  that could have passed the existing freshness check. Watch-only returns do
  not establish strategy storage.
* Prove **no trades** independently with complete same-pool swap history
  covering the interval. A rolling count, missing bar, or empty page is
  insufficient. For an independently verified swap, distinguish a matching
  request whose qualifying candle returned after the deadline from a late
  write, and distinguish failed attempts from successful retries. Only infer
  **never requested** from uninterrupted schedule and dispatch coverage.
  Do not infer it from an absent log line. Preserve unknown or conflicting cases.

## Predeclared interpretation for the 24-hour paper observation

Freeze this rule before starting the observation. Record the UTC start after
healthy startup and use the next 86,400 seconds, excluding the end instant.
Count consecutive successful, parsed, nonempty, uncached 1m fetch returns
by exact mint. Use unrounded gaps to decide, in this order.

| Observed median and nearest-rank p95 | Next investigation |
| --- | --- |
| Median > 180 seconds | Capacity or scheduling is a major suspect. Recommend the four-token cohort for a separate run. |
| Median < 120 seconds and p95 > 180 seconds | Trace slow spells against retries, cooldowns and monitoring interruptions. |
| Both < 120 seconds and stale results still common | Check independent pool trading activity and provider publication delay. |
| All other cases, including equality at the boundaries | Inconclusive. Read alongside the per-token stale rate. |

No numeric definition of “many stale results” was specified. Show the stale
counts and denominator and leave that judgement to review. No automatic
reallocation or strategy change. Incomplete coverage, interruptions and
small samples must be disclosed. Do not treat missing data as zero.

Report one row per mint with the number of usable intervals, median, p95,
empty network returns, retries, cache hits, interruptions and stale checks
over comparable breakout evaluations. Keep interruptions separate from
empty results. Distinguish collector-wide interruptions from per-token
delays and unexplained time without a successful return. Do not silently
bridge missing events, restarts or reversed clocks. Exclude the pre-run
restart gap and record it separately. Preserve the same request budget,
strategy settings, breaker and live lock throughout.

Set `PAPER_BREAKOUT_WINDOW_START` to the approved UTC Unix start second
for this run. Recording stops automatically 86,400 seconds later even
after a restart. Invalid bounds suppress logging. Without a bound, the
opt-in flag alone records until disabled. To protect the existing frozen
pattern runs, the collector can be instrumented on its own. In this case
use the original breakout decisions for the matching window and report
any unavailable stale denominator explicitly. Never infer it from returns.

The columns `empty_returns`, `retry_attempts` and `recording_interruptions`
are separate. The last counts breaks between the first and last sightings
of the mint, including plans. It does not detect every worker outage.
List independently verified worker health interruptions separately.
Use `nonempty_returns` for the table above.

## 1m fetch intervals by token

Use a stable, private copy of the collector log and its previous segment, if
present. The collector alone supplies this measurement. Run the report
offline from the release with the monotonic timestamps. For example, to
analyse a single UTC day, replace the example dates with a captured day.

```sh
python -m memecoin_bot.fetch_intervals /path/to/private/logs \
  --start 2026-12-30T00:00:00Z --end 2026-12-31T00:00:00Z
```

Omit both bounds to use all retained records. The report groups by exact
mint across pools. Check the pool count before using a result for a single
pool. Catalogue names are display labels. All `*_ms` times are Unix
milliseconds. The start is inclusive and the end exclusive. Inspect
`first_observed_ms`, `last_observed_ms`, `segments` and `breaks` before
interpreting the results. Rotation and crashes can truncate either end.
An empty window supplies no evidence about how frequently a token was polled.

* **fetch_starts** measures consecutive first HTTP attempts, after pacing.
  This measures the actual collector request cadence, including attempts
  that ultimately fail. It excludes cache hits, selections and retries.
* **http_attempts** includes every retry, for checking request consumption.
* **successful_returns** measures the time between parsed network returns,
  including empty results. **nonempty_returns** excludes empty results.
  Unchanged candles can still count here. Neither statistic proves freshness.
  Cache hits are counted separately and never create fetches.

Each series reports events, measured gaps, median seconds and nearest-rank
p95 seconds, using the value at rank ceil(0.95 × gaps) starting at 1.
The median averages the middle two values for an even count. Fewer than
two comparable observations give null percentiles. Small samples can have
a p95 equal to the maximum. Gaps use monotonic time with no clipping.
Only endpoints in the requested window count. Restarts, missing serials,
drop counter changes and backwards clocks break continuity for every mint.
Corrupt or incompatible logs require a new intact sample. This is an
observational report and never changes the schedule or trading rules.
