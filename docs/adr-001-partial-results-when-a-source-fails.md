# ADR-001: Partial results, labelled stale cache, when a source fails

Status: accepted, December 2026. Author: Georgia Harvey.

## Situation

`engagement_status` answers one question, "where is this customer engagement?",
from three systems that fail in different ways:

| Source | Limit that matters | How it fails in practice |
|---|---|---|
| GitHub REST | 5,000 requests/hour per token; 60/hour with no token. One brief costs 4 requests. Secondary limits on bursts. | 403 or 429 with `X-RateLimit-Remaining: 0` and a reset time up to an hour away. Occasional 502s. |
| Notion API | About 3 requests/second per integration. A brief costs 1 search plus 1 block read per decision log. | 429 with `Retry-After`. Slow responses on large pages. 404 when a page was not shared with the integration. |
| Sync-run database (Postgres) | Ours. Small, but it lives in the customer's network on some engagements. | Connection refused during maintenance windows; a schema change that adds a status value we have never seen. |

The caller is a model writing a brief for a person who is about to walk into a
customer call. Two outcomes are bad, and they pull in opposite directions:

- **An empty answer.** GitHub is rate limited for the next 40 minutes, so the
  person gets nothing, including the sync failures and the overdue decision that
  were sitting in the two healthy sources.
- **A confident wrong answer.** The model is handed 20-minute-old CI status
  without a clear marker, writes "CI is green", and the person repeats it to the
  customer while main is red.

Every option below trades one of these against the other.

## Options

**1. Fail the whole call if any source fails.** Simplest contract: if you got an
answer, it is complete. But the three sources fail independently, so the brief
is only as available as the product of the three. With GitHub's hourly limit in
the mix, the most likely outcome during a busy day is "no brief". It also
punishes the user for a limit hit by someone else's script using the same token.

**2. Partial results with a per-source status.** Call all three concurrently,
each with its own timeout and deadline; return whatever answered plus a
`sources` block such as `{"github": "rate_limited", "notion": "ok", "postgres": "ok"}`.
Availability is now per source. The cost is that the absence of data becomes
ambiguous: "no GitHub section" could be read by the model as "nothing on GitHub".

**3. Serve a last-known-good cache when the live call fails.** Keep the last
successful answer per source and customer; on failure, return it. This removes
most empty sections. The cost is exactly the confident-wrong-answer risk: cached
data looks identical to fresh data unless something forces the difference to be
visible, and the cache can hide an outage for as long as it lives.

**4. Queue and call back.** Return a job id at once; fetch in the background and
deliver the full brief when every source has answered or given up. Correct and
complete, and it isolates slow sources well. But MCP tool calls in today's
clients are request/response: a stdio client has nowhere to receive the
callback, the model has to poll, and a rate limit that resets in 40 minutes
means a 40-minute wait for a brief the person needed now.

## Decision

Options 2 and 3 together, with the staleness made impossible to miss:

- Each source runs behind its own `SourceGuard` (`src/engagement_mcp/resilience.py`):
  per-attempt timeout, an overall deadline (GitHub 10s, Notion 12s, Postgres 8s),
  retries with jittered backoff only for retryable errors (timeouts, connection
  failures, 5xx), and a circuit breaker that opens after 3 consecutive failures
  for 30 seconds.
- GitHub rate limits are treated as a fact, not an error to retry. When GitHub
  reports the budget is spent, the guard records the reset time and does not call
  GitHub again until then. The section says `rate_limited` with `retry_at`.
- On any failure, the guard serves the last good answer for that exact key if it
  is younger than **10 minutes**, and the section carries `stale_as_of` and
  `served_from: last_known_good_cache`. The status stays the real status
  (`rate_limited`, not `ok`), so the `sources` block never claims health it does
  not have.
- The envelope adds a plain-language note per degraded source ("github is
  rate_limited; showing cached github data from 18:32Z. Say that it may be out of
  date.") and `complete: false`. `open_risks` adds an explicit
  `severity: "unknown"` entry for any source with no data, so "no risks found"
  can only mean the sources were actually checked, and marks each risk derived
  from cached data with `from_stale_data: true`.
- The agent skill (`skill/engagement-status/SKILL.md`) tells the model to name
  every non-ok source, attach the age to cached figures, and never turn "unknown"
  into "none".

Why 10 minutes: long enough to cover a burst of repeated asks during one meeting
prep and most Notion 429 windows (seconds) and GitHub 5xx blips; short enough
that CI status, the most volatile field, is unlikely to have flipped twice. It
does **not** cover a full GitHub rate-limit window (up to an hour). That is
deliberate: an hour-old CI result during an incident is worse than saying "I
could not check".

## What we gave up

- **Rejecting option 1** means the server will sometimes return a brief that is
  missing a third of the picture. We rely on the `sources` block, the notes, and
  the skill to keep the model honest about it. A client that ignores all three
  will under-report.
- **Taking option 3** means a model can still present stale data confidently. The
  labels make it detectable, not impossible. Tests check that the label is
  present (`tests/test_fault_matrix.py`); nothing in the server can check what
  the model then writes.
- **Rejecting option 4** means a slow source costs the caller up to its deadline
  (12 seconds worst case) on every call until the breaker opens. We accept that
  latency to keep a synchronous tool contract that works in every MCP client.
- The cache is in-process. A restarted stdio server starts cold, and two HTTP
  replicas do not share cache, breaker or rate-limit state.

## What would make us revisit this

- **Evidence that stale data is being repeated as current.** If audit logs or
  user reports show briefs quoting cached CI status without its age, shorten the
  TTL for volatile fields (CI) separately from stable ones (releases, docs), or
  stop serving cached CI entirely.
- **Clients that support MCP long-running tasks.** If the clients in use can
  receive a task result later, option 4 becomes cheap, and the slow-source
  latency cost goes away.
- **More than one HTTP replica.** Move cache, breaker state and the GitHub reset
  time to a shared store, or one replica will happily spend the rate limit that
  another has already hit.
- **A fourth or fifth source.** Partial results get harder to read as the number
  of sections grows; at that point a summary field ranking what is missing by
  importance would earn its place.
