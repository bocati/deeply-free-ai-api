# Deeply free AI API

An OpenAI-compatible proxy that puts a pool of DeepAI "DeepAI Code" API keys behind a local endpoint, rotating through them deterministically, and adds a web dashboard to manage keys and inspect live daily quota ("Theos").

Point any OpenAI-compatible client (Pi harness, `openai` SDK, `curl`, Cline, etc.) at `http://127.0.0.1:8000/v1` and talk to paid DeepAI models (`kimi-k3.1-pro`, `claude-opus-5-5`, …) and free flash models without shipping any key in the client.

```
OpenAI client ──▶ Flask app ──▶ key rotation ──▶ https://api.deepai.org/deepai_code
                    │
                    └──▶ dashboard /  + /admin/api/keys/*  ──▶ data/deeply_free_ai_api.db
```

> Not affiliated with DeepAI. This is a local middleman for keys you already own; it does not grant quota, create accounts or bypass the upstream's own limits.

## Quick start

Requirements: Python 3.11+ (the current venv runs 3.14), Windows or Linux/macOS.

### 1. Start the server

`start.bat` / `start.sh` are self-contained: on first run they create a local `.env` from `.env.example` (if missing), ensure `data/` exists, create `.venv`, and install `requirements.txt`. Later runs reuse the existing `.venv` and only reinstall when a dependency is missing. Then they launch `python -m src.main`.

**Windows (cmd/PowerShell):**
```bat
start.bat
```

**Linux/macOS:**
```bash
chmod +x start.sh
./start.sh
```

After the first run, edit `.env` if you want to change `HOST`, `PORT`, `DASHBOARD_TOKEN`, or other options (see [Configuration](#configuration)). The bundled `.env.example` defaults to `PORT=6748`.

Or run manually after activating `.venv`:
```bash
python -m src.main
```

On startup the log prints the bound address:
```text
2026-11-19 12:39:58,514 INFO main: Deeply free AI API starting; upstream=https://api.deepai.org/deepai_code
2026-11-19 12:39:58,521 INFO main: Serving with waitress (production mode), threads=16
Running on http://127.0.0.1:6748
2026-11-19 12:39:58,523 INFO main: Chat completions API ready at http://127.0.0.1:6748/v1/chat/completions
```

The ready line is printed after the socket is bound, so a client can connect at that moment. Read the port from it — if `PORT=0` you get a free ephemeral port each start.

### 3. Add keys and use the proxy

Open the dashboard at the printed URL, add at least one DeepAI API key, then point an OpenAI-compatible client at the proxy:

```bash
curl http://127.0.0.1:6748/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d "{\"model\":\"kimi-k3.1-pro\",\"stream\":false,\"messages\":[{\"role\":\"user\",\"content\":\"Say OK\"}]}"
```

`models.json` is **optional**: if it exists in the working directory it overrides the built-in upstream settings (base URL, static headers, `compat` flags and the model catalogue). Without it the proxy runs on the built-in DeepAI defaults (see [Data model](#data-model)).

## Configuration

Environment variables are read from `.env` (via `python-dotenv`) and from the process environment.

| Variable | Default | Meaning |
| --- | --- | --- |
| `HOST` | `127.0.0.1` | Interface to bind. Keep loopback unless you intentionally expose the proxy. |
| `PORT` | `8000` | Port to bind. `0` picks a free port, logged at startup. |
| `DEBUG` | `false` | Only raises log verbosity to `DEBUG`. It never enables Flask debug mode. |
| `DASHBOARD_TOKEN` | *(unset)* | If set, every dashboard page and `/admin/*` call needs `X-Dashboard-Token` header, `?token=` query or the form field. |
| `UPSTREAM_BUSY_MAX_WAIT_SECONDS` | `120` | Total time a request may spend waiting out `409 session_busy` capacity rejections before OpenAI `429` is returned to the client. |
| `MODELS_JSON_PATH` | `models.json` | Optional upstream override file (relative to the working directory); built-in defaults are used when it is absent. |
| `DEEPAI_LANE_VERSION` | `9` | `X-DeepAI-Code-Theos` value sent upstream (the lane version the current desktop client reports). |
| `REQUEST_IMAGE_MAX_BYTES` | `1048576` | Per-image cap. A bigger image is replaced by a short text placeholder instead of failing the turn. |
| `REQUEST_IMAGES_TOTAL_BYTES` | `20971520` | Aggregate image budget for one request. |
| `REQUEST_IMAGE_MAX_COUNT` | `50` | Maximum images kept in one request (oldest are offloaded first). |
| `REQUEST_IMAGE_MAX_PIXELS` | `1600000` | Pixel budget for the newest image. The upstream tokenises ~1.6 MP and ignores the rest, so bigger screenshots are scaled down (faster upload, same tokens, same answer). `0` disables. |
| `REQUEST_IMAGE_LOW_DETAIL_PIXELS` | `250000` | Pixel budget for images sent with `detail: "low"`. |
| `REQUEST_IMAGE_HISTORY_PIXELS` | `250000` | Pixel budget for the older images of a conversation. Agents resend their whole history every turn; only the newest image keeps full resolution. `0` keeps every copy full size. |
| `FILE_TEXT_MAX_CHARS` | `200000` | Cap on the text inlined from a file attachment. |
| `INLINE_REMOTE_IMAGES` | `true` | Fetch `http(s)` image URLs and inline them as data URLs before forwarding. |
| `VISION_KEY_ROUTING` | `true` | Probe each key once per process and try the ones that actually receive image pixels first. |
| `VISION_REFRESH_SECONDS` | `86400` | How often the key pool's vision verdicts are re-measured (in the background, after an awakening pass). `0` disables. |
| `IMAGE_SYSTEM_PREAMBLE` | `You are a helpful assistant.` | System message added to a chat turn whose client sent none (the lane sends reasoning text only with one; images are rejected without one). |
| `LOG_REASONING` | `true` | Print the reasoning text of each chat response to the server log. The line names the field that carried it (`reasoning`, `reasoning_details` or `reasoning_content`); when more than one carries text it names each (`reasoning+reasoning_details`). The response itself is unchanged. Set `false` to keep reasoning out of the log. |
| `REASONING_LOG_MAX_CHARS` | `4000` | How many reasoning characters one log line shows; `0` hides the text but keeps the character count. |
| `REMOTE_IMAGE_TIMEOUT_SECONDS` | `10` | Timeout for that fetch. |
| `DEEPAI_ATTEST_HELPER` | *(unset)* | Path to the desktop app's `t3-resource-monitor.exe`. Looked up in its default install location when unset; without it the proxy runs unattested (text works, but short turns lose reasoning text; images fall back to a placeholder). |
| `REASONING_KEY_ROUTING` | `true` | For a chat turn that asks for reasoning, try the keys measured to publish reasoning text first; stable database order is kept inside both groups. |
| `REASONING_REPLAY_CACHE` | `true` | Keep the reasoning text each turn received and replay it as `reasoning_content` on the next turn. The lane stops reasoning for the rest of a conversation when one assistant turn carries a missing or empty field. |
| `REASONING_SESSION_BOOTSTRAP` | `true` | Before a reasoning turn on a capable key, replay the desktop app's start-up handshake once per key per process. Non-reasoning turns never bootstrap. |
| `DEEPAI_APP_VERSION` | `0.3.59` | Version string reported in the check-in beacon and proof payload. |
| `AWAKEN_ENABLED` | `true` | Boot every pooled key at startup and again on the timer (each key under its own persisted device identity). |
| `AWAKEN_INTERVAL_SECONDS` | `600` | Seconds between awakening passes; the dashboard counts this down. Minimum 60, matching the 600 s check-in window. |
| `AWAKEN_CONCURRENCY` | `2` | Keys booted in parallel per pass. |
| `AWAKEN_DELAY_MS` | `250` | Stagger between starting each key in a pass. |
| `AWAKEN_MACHINE_STYLE` | `uuidv4` | Shape of each key's synthetic device id: `uuidv4`, `smbios` or `linux`. |
| `AWAKEN_SKIP_MODELS` | `false` | Skip the per-key model-catalogue call during a boot. |

`TURSO_DATABASE_URL` / `TURSO_AUTH_TOKEN` are **ignored by design**: the key store is always the local workspace file `data/deeply_free_ai_api.db`. That keeps keys on this machine only.

## HTTP API

### Proxy (client-facing)

| Method | Path | Notes |
| --- | --- | --- |
| `GET` | `/v1/models` | Upstream models, cached 30 s (`?refresh=1` forces a fetch). Always `Cache-Control: no-store`. |
| `GET` | `/v1/models/<id>` | One model, or an OpenAI-style `404 model_not_found`. |
| `POST` | `/v1/files` | Upload an attachment (multipart `file`, optional `purpose`, default `assistants`); returns an OpenAI file object with a `file-…` id you can reference from a chat body. |
| `GET` | `/v1/files`, `/v1/files/<id>`, `/v1/files/<id>/content`, `DELETE /v1/files/<id>` | List (optional `?purpose=` filter), fetch metadata, fetch bytes, delete. |
| `GET/POST/PUT/PATCH/DELETE/OPTIONS` | `/v1/<path>` | Passed through to `…/deepai_code/<path>`; `/v1` is not duplicated. |
| same verbs | `/chat/completions`, `/completions`, `/responses`, `/embeddings`, `/models` | Aliases for SDKs whose `base_url` omits `/v1`. |

Chat bodies are **reshaped** before they are forwarded, because the upstream only speaks the vocabulary
of its own desktop client:

- Images in any dialect (OpenAI `image_url` object/string, Anthropic `image.source`, Responses
  `input_image`) become the one shape the lane accepts; `http(s)` URLs are fetched and inlined; the
  media type is corrected from magic bytes.
- Files (`{"type":"file", …}`, with `file_data`, a `file_id` from `POST /v1/files`, or an Anthropic
  document) are converted to **text** — text formats verbatim, PDFs via their text layer, `.docx` via
  its XML — because the lane rejects file parts outright.
- Audio/video parts and unknown part types become a short text note, since the lane rejects them.
- Assistant turns on models that require it get a **non-empty** `reasoning_content`.
  The lane stops reasoning for the whole conversation when one assistant turn carries a
  missing or empty field, even with an explicit effort (measured 2026-12-11). The proxy
  first uses the client's `reasoning` / `reasoning_details`, then the reasoning text it
  recorded for that exact assistant message when it served it (content plus tool calls),
  and only then a single-space placeholder for history it never saw. This is what keeps
  reasoning on for every turn of an agent loop, not just the first.
- The desktop app signs every chat turn with `X-DeepAI-Code-Proof` and sends a system
  message. The proof is necessary but not sufficient: the lane publishes reasoning text
  only for a key whose account completed the app's start-up handshake (privacy
  preferences, usage, model catalogue, three chained check-ins, `session_turn`). Other
  keys can report reasoning tokens and still send no text. The proxy replays that
  handshake once per key (`REASONING_SESSION_BOOTSTRAP`) and routes reasoning turns to
  keys measured to publish text (`REASONING_KEY_ROUTING`); a background scan classifies
  the pool after start-up and keys measured as unable to see images are skipped, since
  vision and reasoning share the same account gate. Only an explicit reasoning request
  (`reasoning_effort`, `reasoning` or `thinking`) is routed: the same model with no
  effort field returned zero reasoning tokens in a live run. A reasoning turn served by
  a key that cannot publish text carries `X-Reasoning-Capable: no` and logs a warning;
  `yes` means the capable key served it. The harness controls `reasoning_effort`: the
  proxy forwards the value exactly as sent, adds nothing when the field is absent, and
  does not remap it. The lane's `reasoning` field — or its
  `reasoning_details`, when `reasoning` is absent — is mirrored to `reasoning_content`
  so OpenAI clients see the text; other bytes are unchanged.
- Images beyond the per-image/aggregate/count budgets are replaced by a text placeholder, oldest first,
  exactly like the desktop client's own image offloading.
- Oversized images are scaled to what the upstream actually tokenises (~1.6 MP) before the byte
  budgets, with the desktop client's own `[Image: original WxH, displayed at wxh. …]` note in front, so
  a 2560×1440 screenshot uploads in 450 KB instead of 1.6 MB for the same answer.

Minimal examples:

```bash
# text
curl -s http://127.0.0.1:6748/v1/chat/completions -H 'Content-Type: application/json' \
  -d '{"model":"kimi-k3.1-pro","messages":[{"role":"user","content":"hi"}]}'

# image (base64 data URL, or an http(s) URL, or an Anthropic image block)
curl -s http://127.0.0.1:6748/v1/chat/completions -H 'Content-Type: application/json' \
  -d '{"model":"qwen-3.8-flash","messages":[{"role":"user","content":[
        {"type":"text","text":"what is this"},
        {"type":"image_url","image_url":{"url":"data:image/png;base64,iVBORw0KGgo…"}}]}]}'

# file: upload once, reference the id
FILE_ID=$(curl -s http://127.0.0.1:6748/v1/files -F file=@notes.md | python -c 'import json,sys;print(json.load(sys.stdin)["id"])')
curl -s http://127.0.0.1:6748/v1/chat/completions -H 'Content-Type: application/json' \
  -d "{\"model\":\"qwen-3.8-flash\",\"messages\":[{\"role\":\"user\",\"content\":[
        {\"type\":\"text\",\"text\":\"summarise the attachment\"},
        {\"type\":\"file\",\"file\":{\"file_id\":\"$FILE_ID\"}}]}]}"
```

Error responses use OpenAI-ish shapes:

| Status | When | Body |
| --- | --- | --- |
| `503` | no enabled keys | `{"error":{"code":"no_api_keys_configured", …}}` |
| `502` | upstream connection failed | `{"error":{"code":"upstream_request_error", …}}` |
| `429` | every key refused for quota (`X-Upstream-Status: 403`) | OpenAI `{"error": …}` envelope with the upstream fields (`theos_insufficient`, `machine_bound`, `machine_required`); headers kept |
| `429` | capacity budget exhausted (`X-Upstream-Status: 409`) | OpenAI `{"error": …}` envelope + `Retry-After` |
| `499` | client went away mid-rotation | empty body (logged, no further upstream calls) |
| other | any single non-retryable upstream error | status and headers kept; the body gets the OpenAI `{"error": …}` envelope when the upstream omitted it |

An upstream body that already has a complete `{"error": {message, type, code}}` is passed through byte-identical. A top-level `{message, type, code}` body (the lane's busy/grant shape), an incomplete error object, or a plain-text body is completed/wrapped, so OpenAI clients that read only `error.message`/`error.code` still see it.

Terminal quota and capacity errors use `429`, OpenAI's retryable status, instead of the upstream `403`/`409`; the original status is in `X-Upstream-Status` and the upstream `code`/message are unchanged.

### Dashboard and admin

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/` | Dashboard HTML. |
| `GET` | `/health` | `{"status":"ok","product":"Deeply free AI API","attest":{…},"reasoning_replay_cache":N}`. `attest` reports the helper's availability, drops and pause window; the number is how many assistant messages the replay cache holds. |
| `GET` | `/admin/api/keys` | JSON list (masked key). |
| `POST` | `/admin/api/keys` | Add one key (`api_key`, optional `label`). Form posts redirect. |
| `POST` | `/admin/api/keys/import` | Multipart upload (`keys_file`), JSON or text, duplicates skipped, returns counts. |
| `POST` | `/admin/api/keys/<id>/toggle` | Flip `enabled`. |
| `POST`/`DELETE` | `/admin/api/keys/<id>` | Remove one key (`POST` needs `_method=DELETE`) and purge its value from the file. |
| `POST`/`DELETE` | `/admin/api/keys/clear` | **Remove every key** and purge the freed pages from the database file, returns `{"ok":true,"removed":n}`. |
| `GET` | `/admin/api/keys/<id>/credits` | Live `/theos` for that key: `balance`, `granted`, `refresh_at`, `check_in`; `502` when the upstream refuses. |

Removing keys is a **wipe**, not just a `DELETE` — this applies to the per-row **Remove** button as well as **Remove all keys**. The server sets `PRAGMA secure_delete=ON`, deletes the row(s), checkpoints the WAL (`wal_checkpoint(TRUNCATE)`) and runs `VACUUM`, so the values are not left readable in the database file's free pages. A plain `DELETE` does leave them there — a previously deleted pool was fully recoverable from `data/deeply_free_ai_api.db` with a byte scan.

The `-wal`/`-shm` sidecar files are never rewritten while the database is open (that corrupts SQLite); they are only cleaned up after the client closes, and the checkpoint is what empties the WAL content.

## Key rotation rules

The same request body, headers and query are reused for every attempt; only `Api-Key` changes.

1. Load enabled keys ordered by `id ASC` (stable, insertion order). No key reordering, ever.
2. For each key: check whether the client has disconnected; then send the request.
3. On the retryable errors below, close that response and try the next key.
4. On any other response, stream or return it to the client immediately — no further keys are tried.
5. If a whole pass consisted only of `409 session_busy`, sleep for the smallest `Retry-After` seen (clamped to 0.25–30 s, default 2 s) and start another pass, until `UPSTREAM_BUSY_MAX_WAIT_SECONDS` runs out; then return the last upstream 409 as OpenAI `429`, headers and `X-Upstream-Status: 409` included.
6. If every key refused for quota, return the last upstream 403 as OpenAI `429`, headers and `X-Upstream-Status: 403` included.
7. A key that refused for quota is rested for a bounded cooldown (at most `QUOTA_SKIP_MAX_SECONDS`, 120 s — 30 s when the error's own refresh time has already passed), then it is probed again. A refresh timestamp a day out never removes a key from rotation.

This is deliberately dumb: deterministic order plus retry. Adding scores, health checks or "smart" selection would break the project's core constraint.

## Upstream error catalogue

These are the real bodies DeepAI returns, and how the proxy reacts.

| Upstream response | Meaning | Proxy behaviour |
| --- | --- | --- |
| `200` | success | streamed to client, client connection closed when the stream ends |
| `403` `machine_required` — "Free daily Theos are not available right now. Restart DeepAI Code to try again." | no daily grant for this (machine, account) | next key |
| `403` `machine_bound` — "Free daily Theos are not available right now. Try again at <time>." | the device's daily grant is spent | next key; if every key says this, the last body is returned as OpenAI `429` with `X-Upstream-Status: 403` |
| `403` `theos_insufficient` — "You do not have enough Theos left for this request. Start a new conversation, or wait for your Theos to refresh at <time>." | balance exists but is smaller than this request's cost | next key; that key then rests at most 120 s (never until the named refresh time); the last body is returned as OpenAI `429` in the error envelope (so the client sees the refresh time) |
| `409` `session_busy` — "Your coding requests are using the available capacity. Waiting for a slot." (+ `Retry-After`) | capacity lane is full | next key, then wait and re-pass, up to the budget; the last body is returned as OpenAI `429` with `X-Upstream-Status: 409` |
| any other `4xx`/`5xx` | e.g. `400 model_not_found` | status and headers returned; OpenAI error envelope added if missing, no key swap |
| transport failure | DNS/timeout/socket | `502 upstream_request_error`, no key swap |

`theos_insufficient` is **per request, not per account**: cost grows with the conversation, so a key with a positive balance happily answers a short request and refuses a long one, and all keys can refuse the same turn at once. The upstream's own advice — "start a new conversation" — is the cheapest fix when that happens.

The refresh time inside that error is **not** a statement that the key is empty: in a pool of 15 keys, all 15 reported `theos_insufficient` — some naming a refresh time three days in the past — while `/theos` reported balances of 11.8–169.3 Theos on every single key. Treating that timestamp as "skip this key until then" parked keys that still had Theos for 11–21 hours. Hence the bounded cooldown: the key leaves the current pass, rests a couple of minutes, and is then available again for turns it can afford.

The charge is per turn and covers the **whole prompt**, checked before anything is generated. Measured on this machine: a ~32k-token turn on `kimi-k3.1-pro` costs ≈1.5–3.6 Theos with a warm prompt cache and ~8–10 cold, and a 50k-token prompt is already unaffordable on an 11-Theos key. So a single turn larger than the biggest key balance is refused by **every** key at once — balances cannot be tarpaulined together for one request, and no rotation order fixes that. When it happens the proxy now logs one line with the request's `model` and approximate prompt size, and the upstream message itself says to start a new conversation.

## The dashboard

`http://127.0.0.1:<port>/` is a single page with these cards:

- **Add API Key** — label + key, stored immediately.
- **Import API Keys from File** — JSON (`["k1","k2"]`, `{"keys":[…]}`, `[{"api_key":"…"}]`, lenient set-like `{"k1","k2"}`) or plain text (one key per line, `#` comments and blank lines ignored). Reports added / duplicates / invalid counts.
- **Configured Keys** — one row per key: id, label, blurred key with an eye toggle, **Check** for live Theos, **Provision** in the *Session* column, **Enabled/Disabled** toggle, **Remove**, and a section-level **Remove all keys** button that asks for confirmation and then empties the table.
- **API Endpoints** and **Connect to Pi Harness** — the base URL to paste into a client, plus an **Open models.json** button. Clicking it expands a colour-coded `models.json` inside the card: it fetches the live catalogue from `/v1/models` and writes the `deepai` provider (base URL of this server, dummy `apiKey`, `openai-completions`) with every model's `name`, `reasoning`, `input`, `contextWindow` and `maxTokens`, ready to copy or save as `~/.pi/agent/models.json` (verify with `pi --list-models`). Clicking again collapses it.

The banner at the top of the page is the awakening timer: `Keys awakening in 9:57`, how many keys are awake, and an **Awaken now** button. The server boots the whole pool on startup and again every `AWAKEN_INTERVAL_SECONDS`, each key under its own persisted device identity (`data/key_profiles.json`), which is what lets the upstream grant each account its own daily allowance instead of one shared device grant. The countdown comes from the server's deadline; the page only ticks it.

The **Provision** button replays the desktop app's start-up/sign-in for that key — privacy preferences, usage summary, model catalogue, three chained `/theos` check-ins, a `session_turn` registration — and then measures whether the upstream hands it image pixels. The result stays next to the button (`vision: images` / `vision: placeholder`) and its tooltip lists every step and its answer; the verdict is stored in `data/key_sessions.json` and used to route later image requests.

The **Check** button renders the `/theos` payload as `balance Theos left / granted granted · refresh <local time>`; a non-200 answer is shown in red with the upstream message.

## Quota, Theos and cost model

- DeepAI meters usage in **Theos**. The free daily grant is issued per **(machine fingerprint, account)** — one device can only claim it once per day, so in a pool of keys usually exactly one account holds a balance and the rest report `balance=0` and are skipped by rotation.
- A request is rejected up front (`theos_insufficient`) when its estimated cost exceeds the key's remaining balance; nothing is charged for that rejection.
- Measured on this project (November 2026, for orientation only — upstream pricing changes):

  | Case | Observed |
  | --- | --- |
  | `kimi-k3.1-pro`, 307 prompt + 14 completion tokens | ≈ `0.0796` Theos |
  | `claude-opus-5-5`, same token counts | ≈ `0.1595` Theos (≈2× kimi) |
  | `kimi`, ~26k-token prompt, tiny completion | ≈ `7` Theos |
  | a full agent turn (~40k-token context) on `kimi` | ≈ `11` Theos |
  | prompt-cache hits | roughly 3–4× cheaper than fresh prompt tokens |

- `models.json` declares `theosPerRequest` per model (3–50), which is a useful relative price signal: `kimi-k3.1-pro` = 3, `claude-opus-5-5` = 15. Cheaper models plus shorter conversations are the only ways to stretch a grant.

## Data model

Local libsql database (Turso-compatible driver, `file:` URL) at `data/deeply_free_ai_api.db`:

```sql
CREATE TABLE IF NOT EXISTS api_keys (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  api_key TEXT NOT NULL UNIQUE,
  label TEXT,
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_api_keys_enabled_id ON api_keys(enabled, id);
```

The schema is created automatically at startup. `KeyRepository` exposes `list_keys`, `list_enabled_keys_in_order`, `add_key`, `remove_key`, `remove_all_keys`, `set_key_enabled`, `get_key`.

The upstream provider comes from built-in defaults — `baseUrl` (`https://api.deepai.org/deepai_code`), `api` (`openai-completions`), `compat` (`supportsDeveloperRole=false`, `sendSessionAffinityHeaders=true`), static headers (`X-DeepAI-Code-Theos` lane version and a persisted `X-DeepAI-Code-Instance`) — and an optional `models.json` in the working directory can override any of it, including the model catalogue. Any `Api-Key` in that file is dropped at load time: keys only ever come from the database.

## Project layout

```
src/
  main.py               # app factory, logging, Waitress entrypoint, FileStore wiring
  config.py             # .env + models.json loading, Settings dataclass, request budgets, error signatures
  db/turso.py           # libsql client wrapper + schema
  files/store.py        # uploaded attachments (POST /v1/files)
  keys/repository.py    # key CRUD, masking
  proxy/
    upstream.py         # forwarding, rotation loop, streaming relay, disconnect detection
    normalize.py        # chat-body shaping: images, files, audio, reasoning replay
    reasoning.py        # reasoning text parser + relay log line
    retry_policy.py     # 403/409 classification, Retry-After parsing, error builders
    deepai_headers.py   # static headers + machine fingerprint + per-attempt key
    credits.py          # /theos quota lookups
  routes/
    proxy.py            # /v1/*, bare-path aliases and the models cache
    files.py            # /v1/files upload/list/get/delete
    dashboard.py        # dashboard page + /admin/api/* endpoints
  templates/dashboard.html
  static/app.css, app.js
tests/test_proxy_retries.py, test_normalize.py, test_vision.py, test_session.py,
test_files.py, test_reasoning.py
data/deeply_free_ai_api.db
data/files/            # uploaded attachments
models.json           # optional upstream override
start.bat, start.sh   # create .venv/.env/data, install deps, then run python -m src.main
```

## Tests

```bash
python -m unittest discover -s tests -v
```

The suite (222 tests) uses scripted fake upstream transports and a fake repository, so it needs no network and no keys. It covers: 403/409 classification and `Retry-After`/refresh parsing, machine fingerprint/header composition, capacity wait and budget exhaustion, quota rotation and bounded cooldown behavior, stale/future refresh handling, upstream quota bodies and plain-text errors wrapped in the OpenAI envelope, request-shape logging, non-retryable passthrough, the "no keys configured" case, the OpenAI file object (`purpose`, `status`) and `?purpose=` filtering, and request shaping (image dialects, image budgets, file→text for text/PDF/DOCX, `file_id` resolution, audio removal, reasoning replay, chat attestation (every chat turn carries a proof;
text turns without a system message get the preamble), reasoning intent and capability routing (effort on/off, stable order, no probe on the request path, bootstrap caching and disable switch, probe verdicts, vision-false skip, and a reasoning turn that reaches the capable key), stream terminator, and reasoning logging (SSE events split across chunks, CRLF events, a streamed and a non-streamed response, byte-identical relay, the missing-reasoning line, `LOG_REASONING=false`, and the `reasoning` → `reasoning_content` mirror, including split events, an empty existing field, and a `reasoning_details`-only event whose text also reaches the log (details with no text stay byte-identical)). The normaliser also tests that the client's `reasoning_effort` (including `medium`) is forwarded unchanged and that an absent field is not added; a proxy-level test checks the exact upstream body.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `503 no_api_keys_configured` | key table empty (or all disabled) | add or enable keys in the dashboard |
| `429 machine_bound` / `machine_required` (`X-Upstream-Status: 403`) | daily device grant already claimed or spent | wait for the refresh time in the message, or use the account that owns the grant |
| `429 theos_insufficient` (`X-Upstream-Status: 403`) with a positive balance | the *request* costs more than the balance | shorter conversation / smaller context, cheaper model, or wait for refresh |
| `429 session_busy` (`X-Upstream-Status: 409`) after a wait | capacity lane full for longer than the budget | raise `UPSTREAM_BUSY_MAX_WAIT_SECONDS`, retry later |
| client reports a transport/connection error mid-answer | upstream aborted the stream (usually quota ran out during generation) | check the key's Theos, start a new conversation |
| `400 model_not_found` | that model id is not served on the chat endpoint (e.g. `gpt-6-astra` on this lane) | pick an id from `GET /v1/models` |
| `200` with empty `content` and `finish_reason: "length"` | the lane spent the output budget on reasoning and sent no text (measured 2026-12-10) | check the log line, then retry with a larger `max_tokens` |
| `200` with `reasoning_tokens` but no reasoning text | that key's account never completed the desktop app's start-up handshake; only the app's signed-in account publishes text | look for `Reasoning probe` in the log, sign that account into the desktop app, or let `REASONING_KEY_ROUTING` use the capable key |
| reasoning stops after the first assistant turn | a replayed assistant message had a missing or empty `reasoning_content`; the lane then stops reasoning for the rest of the conversation | keep `REASONING_REPLAY_CACHE=true`; the proxy replays the recorded text, or a placeholder for history it never saw. If the client is not sending `reasoning_effort`, the lane does not reason at all — the proxy never adds it |
| `X-Reasoning-Capable: no` on a reasoning turn | no measured-capable key could serve it (quota, cooldown, or all other keys) | check `/health` and the dashboard credits; the capable key's daily grant is the limit |
| `Serving with waitress` missing from the log | Waitress not installed | `pip install -r requirements.txt` |

## Security notes

- The proxy has **no authentication**: anyone who can reach the port can spend the pool's quota. The default bind is `127.0.0.1`; if you expose it, add a tunnel with its own auth and set `DASHBOARD_TOKEN`.
- Keys are stored in plaintext in the local database (they must be replayable to the upstream) and are masked in list responses and logs, but the dashboard page embeds them so the eye toggle can reveal them.
- No CSRF token on dashboard mutations; the token option plus loopback binding is the intended protection.
- Never log full request bodies or `Authorization`/`Api-Key` values. Upstream errors are safe to log (they contain quota text, not secrets).

## Known limitations

- One device grant means a pool of N keys usually has the quota of one account per day.
- A stream that fails after headers and bytes have been sent cannot be retried transparently: the client sees a truncated answer, and the retry has to come from the client.
- Rotation is strictly `id ASC`; there is no health tracking or fairness tuning by design. The only local state is a bounded cooldown (at most 120 s) for a key that refused for quota, so it is not re-probed on every request of a burst.
- Reliable short-turn reasoning uses the app's local `t3-resource-monitor.exe` helper; without it text answers, but short reasoning is not reliable. This is a local binary, not the Electron app or a network service.
- `/theos` responses are passed through as the upstream shapes them; unknown fields are surfaced in `raw` rather than interpreted.
- Only Windows/Linux machine ids are used for the fingerprint (fallback: `hostname:uuid.getnode()`).
- **Vision needs a client session, and the upstream then grants it per account.** Image turns are sent exactly the way the desktop client sends them — `User-Agent: node`, a system message when the client sent none, one canonical `image_url` data URL per image within budget, a persisted `X-DeepAI-Code-Instance`, and the desktop app's own check-in chain with an `X-DeepAI-Code-Proof` tag minted by its native helper. With that in place an account that has used the desktop app receives real pixels through the proxy (measured: an image reading `7391` comes back as `7391`); a pooled key whose account never signed in is attested, spends its daily grant normally, and still gets a text placeholder. Press **Provision** in the dashboard's *Session* column to replicate the app's sign-in handshake for one key and record which of the two it is; image requests are then routed to a key that receives pixels, and text/file turns work regardless.
- **Image answers can be a graceful "I can't see the image"** instead of an error: when no key receives pixels the turn still completes, the model just answers from the text placeholder.
- File support is text extraction, not native document understanding: a scanned PDF, a spreadsheet or a slide deck yields a placeholder saying the text could not be read.

## Technical plan

The full design record — goals, constraints, architecture, retry state machine, data model, conventions and the decisions taken while debugging quota and capacity behaviour — lives in [AGENTS.md](AGENTS.md). Read it before changing rotation, header construction or streaming code.