# ai-multi-search

Capability-based multi-provider internet search microservice with HTTP API and MCP.

## Features

- Extensible capabilities: `web_search`, `person_search`, `company_search`, `scrape`, `search_and_scrape`, plus forced `linkedin_profile`
- Intent routing: cheap LLM (OpenAI-compatible) with soft heuristic fallback
- Optional/auto **structured entity extraction** (person/company) via a cheap OpenRouter chat model
- Opt-in **company enrich** (`enrich: true`): sequential engage-research facets (culture/hiring/funding/vendors/initiatives)
- Dynamic provider selection from currently available keys/URLs
- Providers: SearXNG, Brave, Serper, SerpAPI, Tavily, Firecrawl, Scrapingdog, Trafilatura, Crawl4AI
- Bearer API-key auth, Redis cache, request logs to stdout
- MCP tools mirrored from HTTP

## Quick start (Docker)

```bash
cp .env.example .env
# fill API_KEYS, provider keys, PUBLIC_BASE_URL, CADDY_DOCKER_NETWORK
docker compose up -d --build
curl -s -H "Authorization: Bearer YOUR_API_KEY" http://127.0.0.1:18100/health
```

Compose also starts a **private SearXNG** (`ai-multi-search-searxng`, config in `deploy/searxng/`) on the internal network. API uses `SEARXNG_URL=http://searxng:8080` by default; JSON search format is enabled. No host port is published.

Local debug port defaults to `127.0.0.1:18100` (container still listens on `8000` internally).

## HTTP API

All routes (including `/health`, `/docs`, `/openapi.json`, `/v1/*`, `/ready`, `/mcp`) require `Authorization: Bearer <key>`. Empty `API_KEYS` is fail-closed (503).

- `POST /v1/search` — `{ "query": "...", "type?": "web_search|person_search|...", "limit": 10, "structured?": true|false|null, "exclude_scrapingdog?": false, "enrich?": false, "enrich_facets?": ["funding", "vendors"], "enrich_context?": "software", "providers?": ["searxng"], "max_cost?": 5 }`
- `POST /v1/scrape` — `{ "url": "https://...", "formats": ["markdown"], "providers?": ["trafilatura"], "max_cost?": 5 }`
- `POST /v1/linkedin/profile` — forced Scrapingdog Profile API (see below)
- `GET /v1/capabilities`
- `GET /v1/usage` — provider counters + OpenRouter cost (all-time and today UTC)
- `GET /health` (requires Bearer)
- `GET /ready` (requires Bearer)
- `GET /docs`, `/redoc`, `/openapi.json` (requires Bearer)

### Provider selection filters (`providers` / `max_cost`)

`POST /v1/search`, `POST /v1/scrape`, and the MCP tools `search`, `search_web`, `scrape`, and `search_and_scrape` accept two optional filters:

| Field | Meaning |
|---|---|
| `providers` | `list[str] \| null` — allow-list of provider names (names from `GET /v1/capabilities`, e.g. `searxng`, `serper`, `trafilatura`, `crawl4ai`). `null`/omitted = no name filter; `[]` matches no provider. Chain order still follows provider priority. |
| `max_cost` | `int \| null` — maximum provider `cost` (same scale as `GET /v1/capabilities`); providers with `cost > max_cost` are not called. `null`/omitted = no cost filter. |

Both filters are applied together as an **intersection** (a provider must be named in `providers` when supplied and have `cost <= max_cost` when supplied). Providers outside the resulting chain are never called, including on empty results or errors, and there is no fallback to a paid/disallowed provider.

If the filters leave **no available provider** for the capability (for example an unknown name, `providers: []`, or a cost limit below every provider), the request fails with HTTP **400** and body `detail: {"code": "no_allowed_providers", "message": "...", "capability": "..."}`; MCP tools return `{ "error": "no_allowed_providers", "code": "no_allowed_providers", ... }`. If allowed providers run but return empty/error, the response is a normal `ok: false` empty result whose `usage.providers[]` and `failure.reasons[]` list only those allowed providers. Calls without either field keep the previous default chain behavior.

For `search_and_scrape` (MCP `search_and_scrape`, or `POST /v1/search` with `"scrape": true`), the same filters apply to **both** the `web_search` and `scrape` phases, and each phase must leave at least one allowed provider (otherwise 400 `no_allowed_providers` before any provider runs).

Cache keys for `/v1/search` include the canonical `providers` list and `max_cost`, so filtered and unfiltered requests can never share a cached response (a paid-provider answer is never returned for a `providers: ["searxng"]` request, and vice versa). `/v1/scrape` uses the same Redis/memory cache with its own TTL (`SCRAPE_CACHE_TTL_SECONDS`, default 86400). The scrape key includes the URL, canonical `formats`, `providers`, and `max_cost`. A cache hit returns the stored page with `usage.cache_hit=true` and `usage.cost_usd=0`.

Search with only the free SearXNG provider:

```json
{"query":"site:hh.ru/vacancy сметчик Екатеринбург","providers":["searxng"]}
```

Scrape with only Trafilatura:

```json
{"url":"https://example.com/vacancy/123","providers":["trafilatura"]}
```

### Structured response (`structured`)

After providers return hits, a cheap OpenRouter model can normalize them into a single entity object on `structured`:

| `structured` | Behavior |
|---|---|
| omitted / `null` | **auto**: on for `person_search` / `company_search`, off otherwise |
| `true` | force (works for web too) |
| `false` | never run |

Model: `STRUCTURE_MODEL` (default `google/gemini-2.5-flash-lite`). Uses the same `OPENROUTER_API_KEY`. Failure is soft — search hits still return; see `meta.structure_error`.

Example person payload:

```json
{
  "structured": {
    "kind": "person",
    "name": "Grigoriy Dobryakov",
    "headline": "Head of AI Engineering",
    "organization": "",
    "role": "Head of AI Engineering",
    "location": "",
    "linkedin_url": "",
    "website": "https://www.dobryakov.net/",
    "summary": "...",
    "confidence": 0.82,
    "evidence_urls": ["https://www.dobryakov.net/"]
  }
}
```

Company uses `kind: "company"` (`name`, `domain`, `industry`, `headquarters`, `linkedin_url`, …). OpenRouter intent + structure costs are summed in `usage.openrouter` (`parts` lists each call).

### Company enrich (`enrich`)

Opt-in engage research for `company_search` only (`enrich: true`, default **false**). The primary lookup becomes a funding/news-first web SERP (`"{company}" company news OR funding OR acquisition`); `enrich_context` adds a quoted industry hint for short or ambiguous names. It then runs fixed EN facet SERPs **sequentially** (short delay between calls) for:

| facet | focus |
|---|---|
| `culture` | culture / values / WLB |
| `hiring` | interview / careers |
| `funding` | funding / investment / valuation |
| `vendors` | contractors / consultants / professional services |
| `initiatives` | RFP / procurement / transformation / consulting engagements |

`enrich_facets` optionally limits the fan-out; omitted means all five facets. `limit` applies only to the primary lookup; each facet uses `ENRICH_FACET_LIMIT` (default 3). Merged `results` may exceed `limit`; primary funding/news hits and facet hits carry `extra.facet`. Structure extraction gets extra fields (`culture`, `hiring`, `funding`, `vendor_engagement`, `initiatives`, `pros`/`cons`, …). See `meta.enrich`, `meta.facets`, and `meta.enrich_primary_query`.

## MCP

Streamable HTTP endpoint: `{PUBLIC_BASE_URL}/mcp`  
Local: `http://127.0.0.1:18100/mcp`

Tools: `search`, `search_web`, `search_person`, `search_company`, `scrape`, `search_and_scrape`, `linkedin_profile`, `list_capabilities`, `get_usage`

`search`, `search_web`, `scrape`, and `search_and_scrape` accept the optional `providers` and `max_cost` filter arguments described above (`providers: string[] | null`, `max_cost: integer | null`); the remaining tool arguments are unchanged.

Each search/scrape/MCP tool response includes a top-level `usage` block for **this request**:

```json
{
  "usage": {
    "cache_hit": false,
    "latency_ms": 1234.5,
    "provider_used": "serper_person",
    "providers": [
      {"provider": "serper_person", "outcome": "ok", "latency_ms": 1050.1}
    ],
    "openrouter": {
      "model": "typesafe/jev-1.14-...",
      "ok": true,
      "input_tokens": 430,
      "output_tokens": 62,
      "cost_usd": 0.000018
    },
    "cost_usd": 0.000018
  }
}
```

`cost_usd` is known billed USD for the request (OpenRouter/Jev). Provider calls are listed in `providers[]` even when the upstream API does not return a dollar amount. Aggregates: `GET /v1/usage` / MCP `get_usage`.

### Provider cooldown

After provider-API `401/402/429` (or quota/auth-like error text), a provider is skipped for `PROVIDER_COOLDOWN_SECONDS` (default 900). **`403` is not a cooldown** — for scrapers like Trafilatura that is usually the *target page*, not provider auth. A bare **`400` is not a cooldown** either. HTTP `400` whose body looks like quota exhaustion (Serper: `Not enough credits`) cools that API key and the pool tries the next key.

Upstream `5xx` on paid search endpoints also cools that provider so every `person_search` does not keep hitting a dead hop.

Status appears in `GET /v1/capabilities` (`cooldown`, `cooldown_remaining_seconds`, `cooldown_reason`) and in per-request `usage.providers[].outcome = "skipped_cooldown"`.

### Outbound proxies (optional)

An optional proxy pool routes **only the providers that fetch third-party hosts themselves** through rotating proxies. Authenticated SaaS APIs (Brave, Serper, SerpAPI, Tavily, Firecrawl, Scrapingdog, Apollo, Hunter, Dropcontact) and LLM calls are **never** proxied — they manage their own egress, and sending your key from a random proxy IP risks anti-fraud blocks.

Off by default. Enable in `.env`:

```bash
PROXY_ENABLED=true
PROXY_LIST_FILE=secrets/proxies.txt     # git-ignored secret
PROXY_COOLDOWN_SECONDS=600               # per-proxy quarantine; separate from PROVIDER_COOLDOWN_SECONDS
```

`secrets/proxies.txt` holds one proxy per line (git-ignored — never commit real credentials). Accepted formats:

```
host:port
host:port:user:pass            # Webshare "Download list" format
user:pass@host:port
http://user:pass@host:port
```

Blank lines and `#` comments are ignored. **Fail-open:** a missing/unreadable file, malformed lines, or an exhausted pool never crash anything — requests just run with direct egress.

**How each scrape path is proxied** (three different cases):

| Provider | Who fetches the target | Mechanism |
|---|---|---|
| `trafilatura` | this process, directly | picks a proxy from the pool per request (round-robin + per-proxy cooldown) |
| `crawl4ai` | the separate crawl4ai service | the chosen proxy is injected into the crawl request payload (our hop to crawl4ai is not proxied) |
| SearXNG | the separate SearXNG service | a one-shot init container renders `outgoing.proxies` into its `settings.yml` from the same secret file |

The pool is a small state machine — `LOAD` (lazy, once) → `READY`/`EMPTY`/`DISABLED`, `acquire()` rotates round-robin, `mark_failed()` quarantines a dead proxy for `PROXY_COOLDOWN_SECONDS`, and it re-enters rotation once the TTL lapses.

**Rotating endpoint.** For a Webshare rotating backbone (username suffixed with `-rotate`), use a single line — Webshare then picks a fresh IP from your plan per request:

```
p.webshare.io:80:USERNAME-rotate:PASSWORD
```

For a rotating endpoint, per-proxy cooldown is **skipped automatically** (quarantining the one endpoint would just fall back to direct), so you do not need to touch `PROXY_COOLDOWN_SECONDS`.

> Note on free/datacenter proxies: datacenter IPs get CAPTCHA'd fast against Google/Bing (so they're weak for the SearXNG → engine path, fine for scraping specific sites), and Webshare's free tier (10 IPs, 1 GB/mo) can only rotate among those IPs — it can't auto-replace them with fresh ones (that refresh is a paid add-on).

### Scrapingdog

`scrapingdog_google` (`GET /google`) is **disabled**. Search chains use SearXNG / Brave / Serper / SerpAPI / Tavily / Firecrawl and stop there. The manager drops any `scrapingdog_google` hop even if a custom registry still lists it.

**People by name:** Scrapingdog has no people-by-name search (`/linkedin/search?type=people` is broken upstream). `person_search` with a free-text name runs the normal cheap search chain (`serper_person` / SearXNG / Serper / …) with `site:linkedin.com/in` appended.

**People by LinkedIn id (expensive):** `scrapingdog_people` uses Profile API `GET /profile/?type=profile&id=<linkedin_id>` when the query is a LinkedIn person URL (`linkedin.com/in/rbranson`) or a bare vanity id (`rbranson`). **Cost: 50–100 Scrapingdog credits per successful request.** Free-text names skip this provider with no HTTP call. Prefer SERP discovery first; use Profile only when you already have the id and need full profile JSON.

`scrapingdog_company` uses Profile API `GET /profile/?type=company&id=<linkedin_slug>` (docs example is by LinkedIn universal name like `amazon`, **not** free-text name search). Expensive (~50 credits) — runs only after cheaper company/web providers. Skips when no slug/URL can be derived.

Both Profile providers send `premium=true` when `SCRAPINGDOG_LINKEDIN_PREMIUM` is on (default **true**).

### Forced LinkedIn Profile (`POST /v1/linkedin/profile`)

Use this when you already have a LinkedIn vanity id or URL and need the **full Scrapingdog Profile JSON** (`experience`, `activities`, company roster/geo, …) — not SERP search hits. MCP mirror: `linkedin_profile`.

| | |
|---|---|
| Path | `POST /v1/linkedin/profile` |
| Upstream | **only** Scrapingdog `GET /profile/?type=profile\|company&id=…` |
| No | Serper / SearXNG / Firecrawl / search fallback chain |
| Auth | same bearer as other `/v1/*` |
| Env | `SCRAPINGDOG_API_KEY`, `SCRAPINGDOG_LINKEDIN_PREMIUM` (default `true`) |

**Request** — provide exactly one of `id` or `url` (`type` required):

```json
{ "type": "person", "id": "dobryakov" }
```

```json
{ "type": "company", "url": "https://www.linkedin.com/company/jetbrains" }
```

Optional `premium: true|false` overrides the env default. Free-text (`"JetBrains CEO"`, `"who is X"`) → **400** (this is not a search endpoint).

**Response** — lossless upstream JSON in `profile`:

```json
{
  "type": "person",
  "id": "dobryakov",
  "url": "https://www.linkedin.com/in/dobryakov",
  "provider_used": "scrapingdog_profile",
  "premium": true,
  "profile": { "experience": [], "activities": [], "location": "...", "public_identifier": "dobryakov" },
  "usage": {
    "provider_used": "scrapingdog_profile",
    "providers": [{ "provider": "scrapingdog_profile", "outcome": "ok", "latency_ms": 1200.0 }]
  }
}
```

Upstream HTTP errors are propagated (status + detail). Cooldown is shared with `scrapingdog_people` / `scrapingdog_company`. `person_search` / `company_search` stay unchanged (SERP + optional Profile inside the chain).

```bash
curl -s -X POST http://127.0.0.1:18100/v1/linkedin/profile \
  -H "Authorization: Bearer YOUR_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"type":"person","id":"dobryakov"}'
```

`company_search` runs the ordinary `web_search` chain first (SearXNG, Serper, …). Specialized hops such as `firecrawl_company` run only after that chain returns nothing. `scrapingdog_company` stays last.

Scrape stops the fallback chain when Trafilatura reports a DNS miss (`dns_unresolved`) or an SSRF block (`blocked_url`). Firecrawl is not called for a host that does not resolve.

`contact_enrich` uses Apollo, then Hunter, then Dropcontact. Firecrawl Alexandria contact lookup is off unless `FIRECRAWL_CONTACT_ENRICH_ENABLED=true`; when enabled it runs after those providers. A successful Anymail Finder decision-maker hit currently lists **17 Firecrawl credits per Anymail Finder credit**.

`search_and_scrape` is a composite of available `web_search` + `scrape` providers (no dedicated provider class).

### Cursor (`~/.cursor/mcp.json` or project `.cursor/mcp.json`)

Local debug:

```json
{
  "mcpServers": {
    "ai-multi-search": {
      "url": "http://127.0.0.1:18100/mcp"
    }
  }
}
```

Through a public reverse proxy:

```json
{
  "mcpServers": {
    "ai-multi-search": {
      "url": "https://search.example.com/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_API_KEY"
      }
    }
  }
}
```

Replace `search.example.com` / `YOUR_API_KEY` with your `PUBLIC_BASE_URL` host and a key from `API_KEYS`.  
Every HTTP path (health, docs, OpenAPI, `/v1/*`, `/ready`, `/mcp`) requires the bearer key; empty `API_KEYS` refuses requests (fail-closed).

## Reverse proxy checklist

1. Point DNS for your public hostname at the server
2. Attach the API container to your proxy Docker network via `CADDY_DOCKER_NETWORK` in `.env`
3. Add the site block from `docs/caddy-snippet.caddy` (replace `search.example.com`)
4. Reload the reverse proxy
5. Verify `curl -H "Authorization: Bearer <key>" https://<your-host>/health`

## Local tests

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
pytest -q
```

### Running tests inside the Kanban OpenCode runner

The runner image is Alpine (musl, Python 3.14), incompatible with the host's
glibc/3.12 `.venv` (compiled deps like lxml/asyncpg/uvloop won't load there).
A separate `.venv-runner` is built once against the runner image and used only
inside it; `scripts/test.sh` picks whichever venv matches the current platform,
so the same command works on the host and inside the container:

```bash
./scripts/test.sh -q
```

To (re)build `.venv-runner` after a dependency change:

```bash
docker run --rm -v "$PWD":/workspace -w /workspace kanban-opencode-runner:2.6.7 \
  sh -c 'rm -rf .venv-runner && python3 -m venv .venv-runner && .venv-runner/bin/pip install -e .[dev]'
```
