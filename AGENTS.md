# Repository Guidelines

## Project Overview

**Deeply free AI API** is a single-process, OpenAI-compatible gateway in front of DeepAI Code
(`https://api.deepai.org/deepai_code`). It keeps many upstream keys in a local SQLite database,
tries them in database order (`enabled = 1 ORDER BY id ASC`), absorbs capacity (`409 session_busy`)
and quota (`403 …theos_insufficient`/`machine_bound`/`machine_required`) answers, rewrites chat
bodies into the lane's vocabulary, and serves a Flask dashboard for keys, live `/theos` balances and
pool state.

This file is the only design record in the repository. `ARCHITECTURE.md` and `PLAN.md` were removed
on 2026-12-10 after every checkable claim in them was re-tested against the code; the corrections are
listed under *Verified Claims and Corrections*. Claims that need the live upstream are marked
**unverified** there and must not be quoted as fact.

Hard rules that decide most review questions:

- **No `async`/`await` anywhere.** Synchronous `httpx` on Waitress worker threads.
- **No new runtime dependencies** unless unavoidable (`waitress` is the only accepted addition;
  Pillow is optional and only improves image sizing).
- **Rotation is dumb by design**: DB order, no scoring, randomness or cross-key splitting. The only
  process-local key state is the bounded quota cooldown in `src/proxy/upstream.py`.
- **Do not print full key values.** Note: `src/proxy/session.py` and `src/proxy/vision.py` log
  `api_key[:8]`; that is the existing (partial) exception, not a licence to log more.
- Branches: `stable` is the default and release branch (`v1.0.0`); land work on `alpha`, promote to
  `stable`.

## Architecture & Data Flow

```
POST /v1/chat/completions
  src/routes/proxy.py::proxy_v1  (or proxy_bare / catch-all /v1/<path>)
    └─ upstream.proxy_request(settings, repo, request, subpath, client_factory=…)
         ├─ repo.list_enabled_keys_in_order()        # read ONCE per request, id ASC
         ├─ _prepare_body → normalize.normalize_chat_request   # once; bytes reused on retries
         ├─ optional _order_keys_for_vision / _order_keys_for_reasoning  # stable groups
         └─ per key: headers → session.proof_for → shared httpx.Client.send(stream=True)
              ├─ 409 session_busy → next key; after the pass, sleep min(Retry-After), re-pass
              ├─ swappable 403     → next key (+ cooldown when the body names refresh_at)
              ├─ other ≥400        → returned unchanged, OpenAI envelope added if missing
              └─ 200 → Response(stream_with_context(_ensure_stream_terminator →
                                 log_reasoning_stream → mirror_reasoning_content))
```

Verified behaviour worth knowing before you touch the loop:

- Keys are read **once per request** and the same list drives every retry pass; the list may be
  reordered by measured vision/reasoning capability (stable within each group, never random).
- Every attempt in one request sends **byte-identical** bodies (snapshot taken before the first call).
- A quota cooldown is recorded **only when the error body yields a refresh timestamp**:
  future → `min(refresh_at, now + 120 s)`, already past → `now + 30 s`, absent → no cooldown.
  A success clears that key's cooldown.
- If a pass would skip every key, the cooldowns are cleared once and the pool is probed; a repeat of
  the *same* request shape within 15 s does not sweep again and is answered from the cooldowns.
- Capacity (`409`) never sets or reads a cooldown. All-busy waits the smallest `Retry-After`
  (clamped 0.25–30 s, default 2 s) inside `UPSTREAM_BUSY_MAX_WAIT_SECONDS` (120 s), then returns the
  last 409 as OpenAI `429` with `X-Upstream-Status: 409`. Terminal quota errors use `429` +
  `X-Upstream-Status: 403` and keep the upstream body inside the OpenAI envelope.
- Empty pool → `503` `no_api_keys_configured`. Non-retryable upstream errors keep their status and
  gain the OpenAI envelope when they lack one.

| Module | Responsibility |
|---|---|
| `src/main.py` | `create_app()` wiring, Waitress bind (`PORT=0` resolved), warm-up thread, shutdown |
| `src/config.py` | `.env`/`models.json` → `Settings`; every tunable and default |
| `src/db/sqlite.py` | stdlib `sqlite3` wrapper: schema, `secure_delete` purge, contiguous id compaction |
| `src/keys/repository.py`, `src/keys/profiles.py` | key CRUD/masking; per-key device identities |
| `src/files/store.py` | `file-<24 hex>` uploads in `data/files/`, resolved by `file_id` |
| `src/proxy/upstream.py` | rotation, cooldowns, capacity budget, streaming relay, 499 |
| `src/proxy/normalize.py` | chat-body shaping: images, files→text, audio, reasoning replay |
| `src/proxy/retry_policy.py` | classification, `Retry-After`, refresh parsing, error builders |
| `src/proxy/session.py` | check-in chain, proof minting, provisioning, capability verdicts |
| `src/proxy/{attest,deepai_headers,images,vision,replay,reasoning,credits,awaken}.py` | one concern each |
| `src/routes/{proxy,files,dashboard}.py` | `/v1/*`, `/v1/files`, dashboard + `/admin/api/*` |

State tiers: immutable `Settings`; process globals (caches, cooldowns, locks — lost on restart);
`data/` files (`deeply_free_ai_api.db`, `key_profiles.json`, `key_sessions.json`,
`reasoning_cache.json`, `files/`) written atomically. One process, 16 Waitress threads, one shared
HTTP client.

## Key Directories

| Path | Purpose |
|---|---|
| `src/proxy/` | all upstream behaviour; the only code that talks to the lane |
| `src/routes/` | HTTP surface; thin handlers that delegate to `src/proxy` |
| `src/keys/`, `src/db/`, `src/files/` | persistence layer |
| `src/static/`, `src/templates/` | dashboard assets, model icons, `dashboard.html` |
| `tests/` | stdlib `unittest` suite, network-free |
| `data/` | runtime state only — git-ignored, never committed |
| `start.bat`, `start.sh` | one-shot setup (`.env`, `data/`, `.venv`, deps) and launch |

## Development Commands

```bash
# one-shot setup + run
start.bat                 # Windows
./start.sh                # Linux/macOS

# manual equivalent
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt      # POSIX: .venv/bin/python
.venv/Scripts/python -m src.main                             # PORT=0 → ephemeral port

# tests (the project's only quality gate)
python -m unittest discover -s tests -v        # 226 tests, ~3.5 s (20 skip without Pillow)
python -m unittest tests.test_proxy_retries    # one module
```

No build step, linter, formatter, type checker or CI exists (`.ruff_cache/`, `.pytest_cache/` are
stale artifacts). Don't invent commands.

## Code Conventions & Common Patterns

- **Naming.** `snake_case` modules/functions, one concern per module, `_private` helpers at the
  bottom; constants are module-level `SCREAMING_SNAKE` in `src/config.py`. Tests:
  `tests/test_<area>.py`, `SomethingTests(unittest.TestCase)`, `test_*`.
- **Injection.** `Settings` is passed explicitly into `src/proxy/*`; routes read
  `current_app.config["SETTINGS" | "KEY_REPO" | "FILE_STORE" | "PROFILES" | "AWAKENER"]`.
  `attest`, `deepai_headers`, `images` and `replay` use process globals.
- **Errors.** Classify once in `retry_policy` (`is_capacity_busy`, `is_swappable_403`,
  `retry_after_seconds`, `quota_refresh_at_epoch`) — never `if status == 403` inline. Terminal
  answers use the OpenAI envelope `{"error": {"message", "type", "code"}}`.
- **Streaming.** The generator owns the upstream response and any private client, closes them in
  `finally`, catches `GeneratorExit`/`httpx.HTTPError`, and `_ensure_stream_terminator` appends
  `data: [DONE]` when the upstream omitted it. Reasoning events gain `reasoning_content`; events
  without reasoning stay byte-identical.
- **Shared state.** Guard caches with `threading.Lock`; keep cooldowns ≤120 s and never let a cache
  reorder keys. Persist JSON with `tmp` + `os.replace`. Never touch `-wal`/`-shm` while the DB is
  open.
- **Optional capability.** Pillow is probed lazily (`images.available()`); without it sizing is
  skipped and byte budgets still apply. A missing attest helper means "unattested", never an error.
- **Docs.** Docs change in the same commit as the behaviour. Measured upstream facts go in this file
  under *unverified* until re-measured.

## Important Files

| File | Why it matters |
|---|---|
| `src/main.py` | app factory, `PORT=0` resolution, `/health`, Waitress entry, warm-up |
| `src/config.py` | every tunable and its default; `Settings` contract |
| `src/proxy/upstream.py` | rotation loop and cooldowns — read before changing retries |
| `src/proxy/retry_policy.py` | which upstream answers rotate and how they are reshaped |
| `src/proxy/normalize.py` | the only place chat bodies are rewritten (once per request) |
| `src/proxy/deepai_headers.py` | forced `User-Agent: node`, machine digest, instance id |
| `.env.example` | documented configuration surface (`HOST=127.0.0.1`, `PORT=6748`) |
| `tests/test_proxy_retries.py` | the fake-transport helpers the suite is built on |

## Runtime/Tooling Preferences

- **Runtime:** Python 3.11+ (dev venv 3.14); Flask 3 + Waitress only — never Flask's dev server,
  debugger or reloader, even with `DEBUG=true`.
- **Packaging:** `pip` + `requirements.txt` (floors only, no lockfile), no `pyproject.toml` or app
  packaging. `Pillow` is optional (`pip install Pillow` for image down-scaling and `test_images`).
- **Database:** fixed local `data/deeply_free_ai_api.db`; `TURSO_*` env vars are ignored
  (`src/config.py`). Attachments live in `data/files/`.
- **Configuration:** `.env` is read **once at import** (python-dotenv resolves it from the project
  directory via `find_dotenv`, not from the current working directory); the process environment wins.
  `models.json` is an optional override of the built-in DeepAI defaults. A malformed `PORT` raises
  `ValueError` at startup.
- **Platforms:** Windows and Linux/macOS scripts must stay equivalent (interpreter probe, `.env`,
  `data/`, venv, dependency check, then run).

## Testing & QA

`tests/` uses stdlib `unittest` only: no pytest, no network, no real keys, no database.

- `tests/test_proxy_retries.py` — `make_settings()`, `FakeRepo`, `make_keys()`, `scripted_transport()`
  (sequenced `httpx.MockTransport` recording key/machine/body/url), `call_proxy()`.
  `test_reasoning.py` and `test_session.py` reuse these helpers.
- `tests/test_awaken.py`, `test_vision.py`, `test_session.py` — `mock.Mock` settings, patched
  `httpx.Client`, `tempfile.TemporaryDirectory` + `addCleanup` for stores.
- `tests/test_files.py` — registers `files_bp` on a bare Flask app with a temp `FileStore`.
- `tests/__init__.py` sets `REASONING_REPLAY_CACHE=false` so tests never touch `data/`.

Assertions are behavioural: status, JSON `error.code`/`message`, `X-Upstream-Status`, `Retry-After`,
attempted **key order**, and byte-identical retry bodies. Never require credentials or network.

## Verified Claims and Corrections

Checked 2026-12-10 by a throwaway harness that drove the real Flask app, rotation loop, normaliser
and stores against fake transports (50 checks; 48 passed; the two misses were harness artifacts —
image-budget env injection and an expected `200` where the form endpoint answers `302`). The suite
also passes (222 tests). Verified true, including: module roles; the data-flow chain; rotation order
and byte-identical retries; cooldown skip and forced probe; 409 budget → `429`/`X-Upstream-Status`;
all-quota → `429` with the upstream body; envelope on non-retryable errors; empty pool → `503`;
SSE terminator; reasoning mirroring; `/responses` verbatim with no proof; image-dialect conversion,
preamble insertion, identity preservation when unchanged, audio→note, `file_id` placeholder,
`reasoning_content` replay for listed models only, newest-first image budget; `User-Agent: node`,
stripped client auth, 64-hex machine digest; model list normalisation, 30 s cache, `?refresh=1`,
first-key-only defect; `404 model_not_found`; files CRUD and id shape; dashboard token auth (header,
query, form) and open-by-default; DB schema, id compaction, secure delete (a plain `DELETE` *does*
leave the key bytes in the file); all documented config defaults; empty
`/v1/models` no-keys `503`; upstream timeouts `10/300/30/10`.

Corrections to the removed record:

| Was written | Actually |
|---|---|
| A quota error with **no** refresh timestamp rests the key 30 s | No cooldown is recorded at all; only an already-past timestamp gets 30 s |
| Keys are read from the DB "for every pass" | Read once per request; the same list drives all passes |
| `compact_api_key_ids()` also runs from `remove_all_keys()` | It does not; `wipe_api_keys()` deletes rows and resets the sequence |
| `key_profiles.json` writes happen under the `RLock` | A dedicated save lock is held across the snapshot, the write and the replace, so two threads cannot drop one update |
| `Cache-Control: no-store` on models responses | Only list responses set it; `/v1/models/<id>` sets none |
| No keys → `503 no_keys` | True for `/v1/models`; `/v1/models/<id>` answers `404 model_not_found` |
| "Never log a key value" | `session.py`/`vision.py` log `api_key[:8]` |
| "Never reorders; rotation stays id ASC" | Vision/reasoning routing reorders the candidate list (stable within groups) before the loop |
| Bare aliases forward "exactly like `/v1/…`" | Same handler, but `/completions` and `/embeddings` are POST-only |

Unverified (needs the live lane; do not restate as fact): upstream error bodies/codes and
`Retry-After` semantics; image-token plateau numbers; which image dialects the lane rejects;
reasoning-text measurements and per-account capability; `User-Agent`/firmware-UUID effects; vision
prerequisites and verdict measurements; daily-grant amounts; the desktop-app behaviour table; Theos
costs; the Terms-of-Service text; measured request-path timings.
