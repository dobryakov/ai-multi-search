# Spec: Firecrawl multi-account API keys

**Date:** 2026-11-30  
**Status:** implemented (v1 ordered failover + per-key cooldown)  
**Scope:** AMS providers `firecrawl_search`, `firecrawl_scrape`, `firecrawl_company`, `firecrawl_contact`

## Problem

Today Firecrawl is a single shared credential (`FIRECRAWL_API_KEY`). All three Firecrawl providers use it. On `401/402/429` (or quota text) AMS cools down the **provider name** (`firecrawl_search` etc.), so one exhausted account disables Firecrawl for the whole process even if another account still has credits.

We already hit soft limits on SearXNG / SerpAPI / Serper; Firecrawl is currently a primary paid fallback. Multi-key support is the cheapest way to raise headroom without changing vendor.

## Goal

Support **N Firecrawl API keys** with:

1. **Failover on quota/auth/rate-limit** — try next key before giving up / cooling the capability.
2. **Per-key cooldown** — exhaust one account without blocking the others.
3. **Backward compatibility** — single `FIRECRAWL_API_KEY` keeps working unchanged.
4. **No API/MCP contract change** — callers still see provider names `firecrawl_*`.

Non-goals for v1:

- Separate Firecrawl orgs with different `FIRECRAWL_BASE_URL` per key (one base URL is enough).
- Cross-vendor key pools (Serper/SerpAPI stay single-key).
- Admin UI / runtime key reload without process restart (env + restart is fine).
- Splitting scrape vs search credit accounting beyond what Firecrawl already bills.

## Proposed config

Keep existing:

```env
FIRECRAWL_API_KEY=fc-primary
FIRECRAWL_BASE_URL=https://api.firecrawl.dev
```

Add optional pool (comma-separated, order = preference):

```env
# Optional. If set, used as the full ordered pool.
# If empty, fall back to [FIRECRAWL_API_KEY] when that is non-empty.
FIRECRAWL_API_KEYS=fc-primary,fc-secondary,fc-tertiary
```

Resolution rule in `Settings`:

```text
resolved_firecrawl_keys() -> list[str]:
  if FIRECRAWL_API_KEYS non-empty:
    return unique stripped keys (preserve order, drop empties)
  if FIRECRAWL_API_KEY non-empty:
    return [FIRECRAWL_API_KEY]
  return []
```

`available()` for Firecrawl providers: `bool(resolved_firecrawl_keys())`.

Update `.env.example` + README one-liner.

## Design

### Key pool helper

New small module, e.g. `app/providers/key_pool.py` (Firecrawl-specific or generic):

- `FirecrawlKeyPool(settings, cooldown)`
- `async def acquire() -> str | None` — first key not on cooldown
- `async def mark_cooldown(key: str, reason: str, seconds: int | None = None)`
- Stable **key id** for logs/Redis (never log full key): e.g. `fc:` + last 6 chars, or sha256[:8]

### Cooldown keys

Do **not** cool the whole provider on first-key failure when siblings remain.

Redis keys:

```text
ams:cooldown:firecrawl_key:<key_id>
```

Optional aggregate (only when **all** keys are cooling):

```text
ams:cooldown:firecrawl_search
ams:cooldown:firecrawl_scrape
ams:cooldown:firecrawl_company
```

Manager behavior today skips by `provider.name`. Keep that for “all keys dead”, but inside Firecrawl `run()`:

1. Walk keys in config order, skip keys with active `firecrawl_key:*` cooldown.
2. On success → return as today; record attempt with `endpoint`/`extra` including `key_id`.
3. On cooldown-triggering error (`cooldown_reason_from_error`) → mark **that key** only, try next key in the same `run()`.
4. On non-cooldown errors (5xx timeout, 400 bad request) → either fail that attempt and try next key once, or fail immediately. **v1 recommendation:** try next key only for cooldown-class errors; other errors propagate (avoid burning N accounts on a bad URL/query).
5. If every key is cooling or failed with cooldown → raise / return empty so Manager can fall through to next provider (`scrapingdog_google`, etc.) and mark provider-level cooldown.

### Provider surface

Keep one logical provider per capability (names unchanged for metrics/MCP):

| Name | Capability |
|------|------------|
| `firecrawl_search` | `web_search` |
| `firecrawl_company` | `company_search` |
| `firecrawl_scrape` | `scrape` |

All three share the same key pool and per-key cooldowns (one Firecrawl account shares search+scrape credits).

### Selection policy (v1)

**Ordered failover** (config order), not round-robin.

Rationale: predictable “primary until exhausted”, simpler ops, matches current single-key mental model. Round-robin can be a follow-up (`FIRECRAWL_KEY_STRATEGY=failover|round_robin`).

### Observability

- Log line / attempt field: `firecrawl_key=<key_id>` (suffix only).
- `ProviderAttemptUsage` / attempt dict: add optional `key_id` when present (schema: optional field or stuff into existing `endpoint` / leave in attempt `error` only — prefer optional `key_id` on attempt if cheap; otherwise `meta` / raw only for v1).
- `/v1/capabilities` (or usage snapshot): optional `firecrawl_keys: [{id, cooldown, remaining_seconds}]` — nice-to-have; minimum is log+Redis inspectable keys.
- Usage tracker: continue `record_provider(provider="firecrawl_search", ...)`; do not explode cardinality with per-key provider names in v1.

### Cache

Response cache keys stay capability+query based (no key id). Cache hit must not pin a key.

## Sequence (search)

```text
Manager.execute(web_search)
  → … earlier providers …
  → firecrawl_search.run(req)
       for key in pool if not key_cooldown(key):
         POST /v1/search Authorization: Bearer <key>
         if ok + results → return
         if 429/402/… → cooldown(key); continue
         else → raise (Manager may try next provider)
       if all keys cooling → raise/empty + provider cooldown
  → scrapingdog_google …
```

Same pattern for scrape/company.

## Acceptance criteria

- [ ] One key in `FIRECRAWL_API_KEY` only → behavior identical to today.
- [ ] `FIRECRAWL_API_KEYS=a,b`: with `a` forced 429, request succeeds via `b` in the **same** request; provider not globally cooled while `b` is free.
- [ ] Both keys 429 → provider attempt fails; Manager continues fallback chain; both keys show Redis cooldown; provider-level cooldown optional but consistent with current Manager.
- [ ] Full API keys never appear in logs (only `key_id`).
- [ ] Unit tests: pool resolution, skip cooling key, failover on 429, no failover on 400 (per v1 rule), single-key backward compat.
- [ ] `.env.example` documents both vars.

## Test plan

1. Unit: `resolved_firecrawl_keys()` precedence and dedupe.
2. Unit: mock httpx — key A 429, key B 200 with organic/scrape body → provider returns ok; Redis has cooldown only for A.
3. Unit: all keys 429 → exception/empty; Manager integration test still reaches next stub provider.
4. Manual: set two real keys, burn/cooldown first (or fake via Redis `ams:cooldown:firecrawl_key:…`), confirm live search uses second.

## Implementation sketch

1. `Settings.firecrawl_api_keys: str = ""` + `resolved_firecrawl_keys()`.
2. `FirecrawlKeyPool` + Redis key helpers (reuse `ProviderCooldownout` with namespaced provider id `firecrawl_key:<id>`, or thin wrapper).
3. Refactor three Firecrawl classes to call shared `_firecrawl_request(method, path, json, formats…)` that loops keys.
4. Tests + `.env.example` / short README note.
5. Deploy: set `FIRECRAWL_API_KEYS`, restart API; no migration.

## Risks / notes

- **ToS / account abuse:** rotating personal free tiers may violate Firecrawl terms; treat as ops choice, not something AMS advertises.
- **Shared IP:** vendor may rate-limit by IP as well as key; multi-key helps credits more than IP bans.
- **Cost:** failover still burns credits on the failing key’s rejected calls if the vendor charges them — prefer detecting 429 without retry storms (one attempt per key per request).
- **Serper 400s are unrelated** — multi-key Firecrawl does not fix Serper query validation.

## Out of scope follow-ups

- Generic `ProviderKeyPool` for Serper/SerpAPI/Brave.
- Round-robin / least-cooldown scheduling.
- Hot reload of keys from Redis without restart.
- Per-capability key subsets (`FIRECRAWL_SEARCH_KEYS` vs scrape).
