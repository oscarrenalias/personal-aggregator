# Personal Aggregator — JSON API reference

Self-contained reference for building a **client** against the aggregator's JSON
API (mobile/iOS app, the terminal `aggregator-tui`, scripts). The API is a
read-mostly REST surface mounted at **`/api/v1`** inside the `web` service.

> For deeper architecture (services, state machine, clustering) see
> [`architecture.md`](architecture.md). This file is the client-facing contract;
> the [server-side implementation map](#server-side-implementation-map) at the end
> is for developers working on `aggregator-api` itself.

## Base URL

```
https://<host>/api/v1
```

- **Self-hosted behind Cloudflare Access** (recommended public access): e.g.
  `https://aggregator-api.renaliaslabs.net/api/v1`.
- **Local / LAN**: `http://<host>:8000/api/v1` (default `http://localhost:8000/api/v1`).

## Authentication

The API itself is **unauthenticated** — it relies on the network perimeter.
For public access it is published behind **Cloudflare Access** with a
**service-token (Service Auth) policy**. Clients send the token on **every**
request as two headers:

```
CF-Access-Client-Id:     <client-id>.access
CF-Access-Client-Secret: <client-secret>
```

Cloudflare validates them at the edge; requests without valid headers get an
HTTP `403` and an HTML Cloudflare Access error page (not JSON). Create the token
in the Zero Trust dashboard under **Access → Service Auth → Service Tokens**, and
attach it to the API application via a policy whose **Action is "Service Auth"**.

Store the secret securely (iOS **Keychain**, never in source or `Info.plist`).
A single shared service token suits a personal, single-user app; for per-user
identity use Cloudflare Access OIDC via `ASWebAuthenticationSession` instead.

### iOS (URLSession) sketch

```swift
var req = URLRequest(url: URL(string: "\(baseURL)/articles?limit=20")!)
req.setValue(clientId,     forHTTPHeaderField: "CF-Access-Client-Id")
req.setValue(clientSecret, forHTTPHeaderField: "CF-Access-Client-Secret")
let (data, resp) = try await URLSession.shared.data(for: req)
```

Prefer generating a typed client with
[`swift-openapi-generator`](https://github.com/apple/swift-openapi-generator)
from [`openapi.json`](./openapi.json), and inject the two headers via a transport
middleware so every request carries them.

## Response conventions

- **Pagination envelope.** Every list endpoint returns
  `{ "items": [...], "next_cursor": "<opaque-string>" | null }`.
  - `next_cursor` is an **opaque** base64 string. Pass it **verbatim** as the
    `cursor` query param to fetch the next page. `null` means no more pages.
    Never parse, construct, or compare cursors.
- **Passive reads.** `GET` endpoints never mutate state. In particular,
  `GET /threads/{id}` does **not** stamp "last viewed" / clear the unread
  indicator — that is intentional, so a client polling the API doesn't reset the
  web UI's update markers. Use `POST /threads/{id}/viewed` to record a human view.
- **Thread `last_viewed_at` flow.** `GET /threads/{id}` returns `last_viewed_at`
  (the timestamp of the *previous* view, or `null` if never viewed). Compare
  `deltas` entries with this timestamp to render "New since your last visit". Then
  call `POST /threads/{id}/viewed` to advance the marker.
- **Thread `deltas` shape.** `ThreadResponse.deltas` is `List[ThreadDelta]` — a
  heterogeneous array with two variants: fact deltas (`article_id`, `label`,
  `new_facts`, `reason`, `timestamp`) and merge deltas (`type`, `absorbed_id`,
  `timestamp`). The model uses `extra="allow"` so future keys are never silently
  dropped. `known_facts` is `List[str]`; `source_list` is `List[int]` (source IDs).
- **Errors.** Application errors are FastAPI-style JSON: `{ "detail": "..." }`
  with the appropriate 4xx/5xx status (`404` unknown id, `422` bad params).
  A `403` with an **HTML** body is the Cloudflare Access layer, not the API —
  it means the token headers are missing/invalid.
- **Content type.** `application/json` for all API responses.
- **Version.** `info.version` in the OpenAPI doc is the package version, not the
  deployed release. For the running version call `GET /healthz`
  (`{ "version": "v0.1.43", "db": "ok" }`).

## Endpoints

### Reads

| Method & path | Purpose | Key query params |
|---|---|---|
| `GET /healthz` | Liveness + running version | — |
| `GET /articles` | List articles | `view` (`all`\|`unread`\|`important`\|`saved`\|`today`\|`uncategorized`, default `all`), `sort` (`importance`\|`recent`, default `importance`), `category`, `source_id`, `unread_only`, `limit`, `cursor` |
| `GET /articles/search` | Full-text search | `q` (required), `category`, `source_id`, `limit`, `cursor` |
| `GET /articles/{id}` | Single article | — |
| `GET /threads` | List story threads | `sort`, `show_dismissed`, `limit`, `cursor` |
| `GET /threads/{id}` | Single thread (passive) | — |
| `GET /threads/{id}/members` | Articles in a thread | — |
| `GET /brief/today` | Today's generated brief (alias for newest ready brief) | — |
| `GET /briefs` | Paginated list of ready briefs, newest-first | `limit`, `cursor` |
| `GET /briefs/{id}` | Single brief by id (404 if not ready) | — |
| `GET /sources` | All feed sources; each item includes `has_new` (bool) and `has_priority` (bool) activity signals matching the web sidebar | — |
| `GET /categories` | All categories; each item includes `has_priority` (bool) and `last_activity` (ISO-8601 string or null) activity signals matching the web sidebar | — |
| `GET /interest-profile` | Current interest-profile text | — |
| `GET /podcasts` | Ready podcast episodes, newest-first; each includes `artwork_url` | `limit`, `cursor` |
| `GET /podcasts/latest` | Most recent ready episode (404 if none) | — |
| `GET /podcasts/by-date/{YYYY-MM-DD}` | Episode for a date (400 malformed date, 404 not found) | — |
| `GET /podcasts/{id}` | Single episode by integer id (404 if not found) | — |
| `GET\|HEAD /podcasts/{id}/audio` | Stream MP3; supports `Range` (206); 404 if audio absent | — |
| `GET\|HEAD /podcasts/{id}/script` | Episode script JSON; 404 if not generated | — |

### Writes

| Method & path | Purpose |
|---|---|
| `POST /articles/{id}/read` | Mark article read |
| `POST /articles/{id}/unread` | Mark article unread |
| `POST /articles/{id}/save` | Save article |
| `POST /articles/{id}/unsave` | Unsave article |
| `POST /threads/{id}/dismiss` | Dismiss thread |
| `POST /threads/{id}/restore` | Restore dismissed thread |
| `POST /threads/{id}/viewed` | Record a human view — stamps `last_viewed_at` (server-owned); returns updated `ThreadResponse` |

Write endpoints take no body; the resource is identified by the path. They are
**unauthenticated at the app layer** — they are protected only by the perimeter
(Cloudflare Access / Tailscale / localhost). Do not expose them publicly without
that perimeter.

### Enumerations

- **`view`** (on `GET /articles`): `all` · `unread` · `important` · `saved` ·
  `today` · `uncategorized`.
- **`sort`** (on `GET /articles` and `GET /threads`): `importance` (default) · `recent`.
  For articles, `recent` orders by `feed_published_at DESC` independent of importance score.
- **`unread_only`**, **`show_dismissed`**: boolean (`true`/`false`).
- **`limit`**: page size (server default ~50).

> **Note on the OpenAPI spec:** `view` and `sort` are typed as plain `string`
> in `openapi.json` (no `enum`) — the allowed values above are validated
> server-side, and an unrecognized value returns **`400`**. Treat the lists in
> this section as the authoritative set of accepted values; don't infer them
> from the spec's parameter type alone.

The exact field-level **response** schemas for every object live in
[`openapi.json`](./openapi.json) — treat that as the source of truth for
response shapes.

## Examples

All examples assume the two CF-Access headers are set (omitted for brevity).

```bash
BASE=https://aggregator-api.renaliaslabs.net/api/v1
H=(-H "CF-Access-Client-Id: $CF_ACCESS_CLIENT_ID" -H "CF-Access-Client-Secret: $CF_ACCESS_CLIENT_SECRET")

# Health + running version
curl -sS "${H[@]}" "$BASE/healthz"

# First page of unread articles
curl -sS "${H[@]}" "$BASE/articles?view=unread&limit=20"

# Saved / starred articles (toggle with POST /articles/{id}/save | /unsave)
curl -sS "${H[@]}" "$BASE/articles?view=saved&limit=20"

# Next page (pass next_cursor verbatim)
curl -sS "${H[@]}" "$BASE/articles?view=unread&limit=20&cursor=<next_cursor>"

# Articles from one source
curl -sS "${H[@]}" "$BASE/articles?source_id=5&limit=20"

# Full-text search
curl -sS "${H[@]}" "$BASE/articles/search?q=anthropic&limit=10"

# Threads, most recent first
curl -sS "${H[@]}" "$BASE/threads?sort=recent&limit=10"

# A thread and its members
curl -sS "${H[@]}" "$BASE/threads/42"
curl -sS "${H[@]}" "$BASE/threads/42/members"

# Mark an article read / save it
curl -sS -X POST "${H[@]}" "$BASE/articles/14522/read"
curl -sS -X POST "${H[@]}" "$BASE/articles/14522/save"
```

## The OpenAPI spec

- **In this repo:** [`docs/openapi.json`](./openapi.json) — a committed snapshot,
  regenerated and attached to every GitHub release as `openapi.json` so a client
  repo can pin the contract to a release tag.
- **Live:** `GET /api/v1/openapi.json` (and Swagger UI at `/api/v1/docs`),
  reachable through Cloudflare Access with the token headers.
- **Regenerate locally:**
  ```bash
  uv run --package aggregator-api python -c \
    "import json; from aggregator_api.app import app; \
     open('docs/openapi.json','w').write(json.dumps(app.openapi(), indent=2))"
  ```

## Server-side implementation map

JSON REST API sub-app (`packages/aggregator-api/`) mounted at `/api/v1` inside the web service (`app.mount("/api/v1", api_app)` in `aggregator_web/app.py`). Provides a JSON interface for mobile and TUI clients. All paginated list responses use the `PaginatedResponse[T]` envelope: `{ "items": [...], "next_cursor": str | null }`; `next_cursor` is an opaque base64 string — pass it verbatim as the `cursor` query param to fetch the next page; `null` means no further pages. **No authentication** — the API must remain behind the network perimeter (Tailscale / `127.0.0.1`) until the Cloudflare Access auth phase lands; the write endpoints are unauthenticated and would expose read/save/dismiss mutations to any caller on the network if publicly reachable. CORS is controlled by `API_CORS_ALLOW_ORIGINS` (default `*`, acceptable only behind the perimeter).

**Read endpoints:**
- `GET /api/v1/articles` — list articles; params: `view` (`all`|`unread`|`important`|`saved`|`today`|`uncategorized`), `category`, `source_id`, `unread_only`, `limit`, `cursor`; backed by `queries.list_articles()`
- `GET /api/v1/articles/search` — full-text search; params: `q`, `category`, `source_id`, `limit`, `cursor`; backed by `queries.search_articles()`
- `GET /api/v1/articles/{id}` — single article; backed by `queries.get_article()`
- `GET /api/v1/threads` — list threads; params: `sort` (`importance`|`recent`), `show_dismissed`, `limit`, `cursor`; backed by `queries.list_threads()`
- `GET /api/v1/threads/{id}` — single thread (does **not** stamp `last_viewed_at` — API reads are passive and must not clear the unread indicator); returns `ThreadResponse` including `last_viewed_at` (previous view timestamp or null) and typed `deltas: List[ThreadDelta]` (heterogeneous: fact deltas + merge deltas, `extra="allow"` keeps future keys); backed by `queries.get_thread()`
- `GET /api/v1/threads/{id}/members` — thread article members; backed by `queries.get_thread_members()`
- `GET /api/v1/brief/today` — today's generated brief; backed by `queries.get_latest_brief()`
- `GET /api/v1/sources` — list all sources with sidebar activity signals; `SourceResponse` includes `has_new` (source has ≥1 unread ready article) and `has_priority` (has ≥1 unread ready article with `importance_score ≥ WEB_IMPORTANT_THRESHOLD`); backed by `queries.list_sources()`
- `GET /api/v1/categories` — list all categories with sidebar activity signals; `CategoryResponse` includes `has_priority` (category has ≥1 unread ready article above the threshold) and `last_activity` (ISO-8601 timestamp of most-recent ready article in that category); backed by `queries.list_categories()`
- `GET /api/v1/interest-profile` — current interest profile text; reads `InterestProfile` model directly
- `GET /api/v1/healthz` — liveness check; returns `{ "version": "...", "db": "ok"|"error" }`
- `GET /api/v1/podcasts` — list ready podcast episodes newest-first with keyset cursor pagination; params: `limit`, `cursor`; backed by `queries.list_podcast_episodes()`; each `PodcastEpisodeResponse` includes `artwork_url` (nullable URL of the lead-story header image used as episode artwork)
- `GET /api/v1/podcasts/latest` — most recent ready podcast episode; 404 if none; backed by `queries.get_latest_podcast_episode()`; returns `PodcastEpisodeResponse` including `artwork_url`
- `GET /api/v1/podcasts/by-date/{YYYY-MM-DD}` — episode for a specific date; 400 on malformed date; 404 if not found; backed by `queries.get_podcast_episode_by_date()`; returns `PodcastEpisodeResponse` including `artwork_url`
- `GET /api/v1/podcasts/{id}` — single episode by integer id (canonical handle); 404 if not found; backed by `queries.get_podcast_episode()`; returns `PodcastEpisodeResponse` including `artwork_url`
- `GET|HEAD /api/v1/podcasts/{id}/audio` — stream MP3 audio; supports `Range` requests (206); HEAD returns headers + `content-length` with no body; 404 if audio file absent
- `GET|HEAD /api/v1/podcasts/{id}/script` — episode script JSON; 404 if not generated

**Write endpoints (unauthenticated — perimeter-only until auth phase lands):**
- `POST /api/v1/articles/{id}/read` — mark article read; backed by `queries.mark_read()`
- `POST /api/v1/articles/{id}/unread` — mark article unread; backed by `queries.mark_unread()`
- `POST /api/v1/articles/{id}/save` — save article; backed by `queries.save_article()`
- `POST /api/v1/articles/{id}/unsave` — unsave article; backed by `queries.unsave_article()`
- `POST /api/v1/threads/{id}/dismiss` — dismiss thread; backed by `management.set_thread_dismissed(db, id, True)`
- `POST /api/v1/threads/{id}/restore` — restore dismissed thread; backed by `management.set_thread_dismissed(db, id, False)`
- `POST /api/v1/threads/{id}/viewed` — record a human view; stamps `Thread.last_viewed_at = now(UTC)` via `management.mark_thread_viewed`; returns updated `ThreadResponse`; 404 if not found. **`GET /threads/{id}` stays passive** — only this explicit POST advances `last_viewed_at`.
