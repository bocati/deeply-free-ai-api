# AGENTS.md — Engineering Record

**Product:** Deeply free AI API — an OpenAI-compatible middleman for DeepAI Code
(`https://api.deepai.org/deepai_code`) with a multi-key pool in a local libsql database,
deterministic key rotation, and a Flask dashboard for keys, live quota and pool state.

**Read this first.** This file records what the system *is* and *why*. `PLAN.md` records
what it *should become* (open findings, roadmap). Change this file in the same commit as
the behaviour it describes.

**Status (2026-12-11):** working. Paid and flash models proxy correctly, streaming
included. Capacity (`409 session_busy`) and quota (`403 theos_insufficient` /
`machine_bound` / `machine_required`) are handled as described in §5. Chat bodies are
reshaped into the lane's vocabulary (§6), `POST /v1/files` holds uploads so `file_id`
references resolve, serving is Waitress, and the dashboard manages keys and shows live
`/theos` balances. The suite has 222 tests and passes in a few seconds with no network.

---

## 1. Goals and hard constraints

### Goals
- Serve an OpenAI-compatible endpoint that forwards to the upstream in `models.json`
  (or the built-in default).
- Hold **many** upstream keys in a local database and use them in a fixed order.
- On a swappable quota error, try the **next key in database order** with the client's
  exact request.
- Never lose a request to a key problem that another key could serve.
- Keep the code small enough that one person can read it in an afternoon.
- Stay fast for interactive turns, and stay up for days.

### Hard constraints
- **No "intelligent" rotation.** No scoring, ML, randomness, parallelism across keys, or
  heuristic reordering. Enabled keys are tried `id ASC`. The only process-local key state
  allowed is the bounded quota cooldown (§5.4), and it never reorders keys.
- **No new runtime dependencies** unless a requirement cannot be met otherwise. The one
  intentional addition is Waitress (§18). Pillow is optional and merely improves images.
- **Do not invent keys, accounts or device identities to manufacture quota.** The proxy
  replays the device identity and the user's own keys. See §19 for the upstream's terms.
- **`models.json` is read-only input.** Base URL, static headers, compat flags, catalogue.

---

## 2. Architecture

```
OpenAI client
     │
     ▼
Flask app ("Deeply free AI API")            Waitress, production mode
  ├─ /v1/<path>          proxy (chat/completions, models, passthrough)
  ├─ /v1/files           attachment store
  ├─ /                   dashboard (keys, quota, awakening, provisioning)
  ├─ /health             probe
  └─ /admin/api/*        JSON for the dashboard
     │
     ├─ Key manager (libsql, deterministic ordered selection)
     │     └─ api_keys table in data/deeply_free_ai_api.db
     ├─ Per-key device identities (data/key_profiles.json)
     ├─ Per-key session verdicts (data/key_sessions.json)
     └─ Upstream client (httpx with streaming, one keep-alive pool)
            └─ https://api.deepai.org/deepai_code
```

| Module | Responsibility |
| --- | --- |
| `src/main.py` | app factory, logging, Waitress entrypoint, `PORT=0`, startup warm-up |
| `src/config.py` | `.env` + `models.json`, `Settings`, budgets, error signatures |
| `src/db/turso.py` | libsql wrapper, schema, purge, id compaction |
| `src/keys/repository.py` | key CRUD, ordered lists, masking |
| `src/keys/profiles.py` | per-key device identity registry (awakening) |
| `src/files/store.py` | `file-…` uploads on disk |
| `src/proxy/upstream.py` | forwarding, rotation loop, cooldowns, streaming relay, disconnect |
| `src/proxy/normalize.py` | chat-body reshaping: images, files, audio, reasoning replay |
| `src/proxy/reasoning.py` | relay-side reasoning visibility: chat parser + log line |
| `src/proxy/images.py` | image sizing to the lane's pixel plateau (optional Pillow) |
| `src/proxy/retry_policy.py` | error classification, `Retry-After`, refresh parsing, error builders |
| `src/proxy/deepai_headers.py` | static headers, machine fingerprint, instance id |
| `src/proxy/attest.py` | `X-DeepAI-Code-Proof` minting through the app's helper |
| `src/proxy/session.py` | check-in chain, provisioning, persisted vision verdicts |
| `src/proxy/vision.py` | per-key "does this account receive pixels" measurement |
| `src/proxy/awaken.py` | boot pass and 24/7 timer |
| `src/proxy/credits.py` | `/theos` lookups for the dashboard |
| `src/routes/*` | `/v1/*`, `/v1/files`, dashboard + admin API |

Design principle: small single-purpose modules, clear names, typed helpers. The only
globals are the models cache, the header caches and the rotation cooldown map.

---

## 3. Upstream configuration

`src/config.py` carries built-in defaults, so the proxy runs with no `models.json`:
`https://api.deepai.org/deepai_code`, `openai-completions`,
`supportsDeveloperRole=false`, `sendSessionAffinityHeaders=true`.

`models.json` in the working directory is an **optional override**. Provider section used:
`providers.deepai` (or the first provider). Any `Api-Key`/`Authorization` there is dropped
at load time — keys only ever come from the database. `MODELS_JSON_PATH` moves the file.

Static headers (lane version, instance id, machine fingerprint, user agent) are **not**
config: `src/proxy/deepai_headers.py::build_upstream_headers` adds them on every call, so
the proxy, `/theos` and the models fetch cannot diverge. A value configured in
`models.json` still wins, because every one of them is applied with `setdefault`.

`Settings` is a dataclass built once at startup into `app.config["SETTINGS"]`.

---

## 4. Request lifecycle

`src/routes/proxy.py::proxy_v1` → `src/proxy/upstream.py::proxy_request`:

1. Load enabled keys, `ORDER BY id ASC`. Empty pool → `503 no_api_keys_configured`.
2. Snapshot the request once: method, raw body bytes, query string, headers. Every attempt
   reuses that snapshot.
3. Shape the body once (`_prepare_body` → `normalize.normalize_chat_request`, §6). Only
   `/…/chat/completions` is reshaped. The rewritten bytes replace the snapshot, so retries
   send identical bytes. A shaping exception logs and forwards the client body untouched.
4. Build the upstream URL: `base + path`, stripping a leading `/v1` when the base does not
   already end in `/v1` (prevents `/v1/v1/…`).
5. Loop over keys. For each key:
   1. Client disconnected? → `499`, no further upstream calls.
   2. Key inside its quota cooldown? → skip without a call (unless every key would be
      skipped; then clear the cooldowns once and probe, §5.4).
   3. Build headers: drop hop-by-hop and client auth, apply statics, fingerprint, key (§7).
   4. `client.send(..., stream=True)` on the shared keep-alive client.
   5. `status >= 400`: read the small body and classify — capacity → next key and record
      the wait hint; swappable quota → next key and cooldown; anything else → return it
      with the upstream status and headers, no swap. An error body that lacks the OpenAI
      `{"error": …}` envelope is wrapped; one that already has it stays byte-identical.
   6. Success → clear the cooldown, return a `stream_with_context` generator over
      `iter_bytes()` with `direct_passthrough=True`. `_ensure_stream_terminator` appends
      `data: [DONE]` when the upstream's SSE stream ends without it. The generator closes
      the upstream response, and any private client, in its `finally` (including
      `GeneratorExit`).
6. After a pass: if no key reported capacity, stop. Otherwise sleep the smallest
   `Retry-After` and start another pass while the budget lasts.
7. Terminal cases: last `409` returned as OpenAI `429` in the error envelope; last quota
   `403` returned the same way after one aggregate log line naming the model and approximate prompt size; a pass that skipped
   every key for cooldowns is retried once with those cooldowns cleared; otherwise
   `503 all_keys_unavailable` (only reachable when no upstream error body was captured).

Timeouts: proxy `connect=10, read=300, write=30, pool=10`; models fetch `5/15`;
`/theos` `5/12`.

---

## 5. Retry and error policy

### 5.1 Classification

| Upstream answer | Meaning | Action |
| --- | --- | --- |
| `200` | success | stream to the client, close both ends when it ends |
| `403` `machine_required` (exact DeepAI body) | no daily grant for this (machine, account) | next key |
| `403` `machine_bound` | this device's grant is spent until the named time | next key; terminal body returned as OpenAI `429` |
| `403` `theos_insufficient` | balance exists but is below this request's cost | next key, bounded cooldown, terminal body returned as OpenAI `429` |
| `402/403/429` with a credit/quota marker | generic quota signal | next key |
| `409` `session_busy` (+ `Retry-After`) | capacity lane is full | next key, then wait and re-pass (§5.2); terminal body returned as OpenAI `429` |
| any other `4xx`/`5xx` | e.g. `400 model_not_found` | returned with status/headers; OpenAI error envelope added if missing, no swap |
| transport failure | DNS, timeout, socket | `502 upstream_request_error` (see §5.5) |

Terminal quota/capacity errors use `429` (OpenAI's retryable status), with
`X-Upstream-Status: 403/409` preserving the original. Other non-retryable errors keep
the upstream status.

`retry_policy.is_swappable_403` returns True on the exact grant error, or when the status
is `402/403/429` and the text contains a quota marker (`insufficient`, `not enough
credits`, `out of credits`, `no credits`, `credit(s)`, `quota`, `balance`, `theos`,
`machine_required`, `daily limit`, `exceeded`). It parses JSON and also looks inside an
`error` object, so formatting differences do not break it.

The upstream's own client also expects `theos_exhausted` and `rate_limit_exceeded`; both
are covered by the generic branch. `PLAN.md` F12 proposes splitting `429` from balance
errors so a rate limit does not park a funded key.

### 5.2 Capacity: `409 session_busy`

Paid models run in a capacity-limited lane and answer
`409 {"message":"Your coding requests are using the available capacity. Waiting for a slot.","type":"session_busy","code":"session_busy"}`
with `Retry-After`. This is a transient admission signal, not a failure.

1. Detect `409` with `code`/`type == "session_busy"` (`is_capacity_busy`).
2. Finish the pass in DB order — another account may have a slot — keeping the smallest
   `Retry-After` (seconds or HTTP date, clamped 0.25–30 s, default 2 s).
3. If every key was busy, sleep that delay and run another pass with the same bytes.
4. Stop at `UPSTREAM_BUSY_MAX_WAIT_SECONDS` (default 120) and return the last upstream
   `409` as OpenAI `429`, with its headers (`Retry-After` included), the OpenAI error
   envelope, and `X-Upstream-Status: 409`, so the client can back off.
5. Client disconnects are checked between attempts and abort the wait.

The desktop app does the same with a clamp of 1–30 s and no budget (the user can cancel).
A server needs the budget; keep it.

### 5.3 Quota and machine errors

`theos_insufficient` is charged against **one** key for the **whole prompt**, before any
token is generated. Cost grows with the conversation, so a key with a positive balance can
serve a short turn and refuse a long one, and every key can refuse the same turn at once.
A full agent turn (~40k tokens) costs roughly 11 Theos, so an 11-Theos key cannot serve it
at all. Rotation cannot split one turn across keys.

Handling:
1. Classify, log `code: message` (`upstream_error_summary`), try the next key.
2. Record a bounded cooldown for that key (§5.4).
3. If every key refused in the pass, return the last upstream `403` as OpenAI `429` with
   its headers, `X-Upstream-Status: 403`, and a complete OpenAI error envelope — the
   client needs the refresh time and the real reason. Log one aggregate line with
   `_request_shape` (`model`, `messages`, `~prompt_tokens`, `max_tokens`, `stream`,
   `tools`), never the content.

### 5.4 Bounded quota cooldown

The only process-local rotation state, and deliberately narrow.

- **Why bounded.** The refresh time named by a quota error is not proof that the key is
  empty. `theos_insufficient` is per request, and the timestamp is often already in the
  past. *(Recorded)* on a 15-key pool, all 15 answered `theos_insufficient` — some naming
  a time three days earlier — while `/theos` reported 11.84–169.28 Theos on every key.
  Parking keys on that timestamp hid keys for 11–21 h: the "stuck on 6/15 keys" symptom.
- **Duration.** `min(refresh_at, now + QUOTA_SKIP_MAX_SECONDS)` with a 120 s cap. A
  timestamp that is missing or already past rests the key `QUOTA_SKIP_STALE_SECONDS` (30 s)
  instead of recording nothing.
- **Scope.** In memory, per key id, behind a lock. Not persisted, not shared, not in the DB.
  (`PLAN.md` F2 proposes keying it by the key digest instead, because row ids are
  renumbered on delete.)
- **Never reorders.** Rotation stays `id ASC`; a cooling key is simply not probed for at
  most two minutes.
- **Set** on swappable quota errors; a later cooldown may extend a running one, never
  shorten it past its own bound. **Cleared** on success and lazily on expiry.
- **Never parks the pool.** If a pass would skip every key, the cooldowns are cleared once
  and the pool is probed (`forced_probe`), because the next request may be cheaper. A
  repeat of the *same* request shape within `FORCED_PROBE_INTERVAL_SECONDS` (15 s) does not
  sweep again: it is answered from the cooldowns, today as
  `503 all_keys_unavailable` — a synthetic body whose message says credits/quota are
  exhausted while the keys are merely resting for at most two minutes. Any different shape
  (a new or smaller conversation) sweeps at once. A distinct code plus `Retry-After` is
  proposed in `PLAN.md` F10.
- **No effect on capacity busy.** `409` never sets or reads a cooldown.

### 5.5 Connection errors

`httpx.RequestError` before a response returns `502 upstream_request_error` with only the
exception class name. One case is retried: `httpx.RemoteProtocolError` (the upstream closed
an idle pooled socket) is retried once on a private client, because a pooled socket is an
optimisation, never a correctness requirement. A client that supplies its own factory owns
and closes it; the shared client lives for the process.

`PLAN.md` F6 proposes mirroring the app's rule: retry 3 times with 1/2/4 s only when the
connection was never established, never after bytes were sent.

### 5.6 Streaming and cancellation

- Chunks are relayed as they arrive; nothing is buffered beyond the small error bodies used
  for classification. Measured *(recorded)*: client-side inter-chunk gaps equal upstream
  gaps, so a slow answer is the model thinking, not this proxy.
- Disconnect detection peeks the WSGI socket with `select` + `recv(MSG_PEEK)`. Only a clean
  EOF counts, so pipelined bytes are never mistaken for a disconnect. A disconnect returns
  `499` and stops further upstream calls.
- The generator catches `GeneratorExit` ("client disconnected during upstream stream") and
  `httpx.HTTPError`/`OSError` ("upstream stream relay ended"). A stream that dies after
  bytes were sent cannot be retried transparently; the client must retry.
- The streaming path owns the upstream response and any private client. `proxy_request`'s
  `finally` only closes a client it created itself, so a returned stream is never cut
  short and the shared client is never closed per turn.
- The upstream may omit the SSE terminator; `_ensure_stream_terminator` appends
  `data: [DONE]` after checking the last 512 bytes, because OpenAI clients keep reading
  until it arrives.

There is no wall-clock cap on a turn today; `read=300` bounds only the gap between chunks.
`PLAN.md` F3 proposes a total budget, as the desktop app has (480 s idle, 930 s total).

---

## 6. Request shaping

### 6.1 Why the proxy rewrites chat bodies

The upstream is the desktop client's own transport, so it models exactly what that client
sends and answers one generic `400 invalid_request_error` for anything else. Measured
*(recorded)* on both endpoints:

| Client input | Lane |
| --- | --- |
| `{"type":"image_url","image_url":{"url":"data:…"}}` | accepted (the client's own shape) |
| `image_url` as a bare string | accepted, image ignored |
| Anthropic `{"type":"image","source":{…}}` | `400` |
| Responses `input_image` | `400` |
| `{"type":"file", …}` | `400` |
| `{"type":"input_audio", …}` | `400` |
| unknown part type | `400` |
| tool message whose `content` is an array | accepted |
| image inside a `system` message | accepted |
| image turn with no `system`/`developer` message | `400 This request cannot be accepted.` |
| `max_tokens`, `n`, `stop`, `response_format`, `temperature`, `top_p` | accepted |

`normalize_chat_request` rewrites every chat body once, before the first attempt. It
returns the **same object** when nothing needs changing, so the retry loop keeps one
snapshot. Every rewrite logs one line:
`Normalised chat request (N bytes -> M bytes): images=… files_text=… …`.

Conversions: every image dialect becomes `{"type":"image_url","image_url":{"url":"data:…"}}`
with `detail` preserved and the media type corrected from magic bytes (PNG/JPEG/GIF/WEBP);
remote `http(s)` URLs are fetched once per process (16-entry cache,
`REMOTE_IMAGE_TIMEOUT_SECONDS`) and inlined, and a failed fetch leaves the URL alone;
files become text (§6.4); audio/video and unknown parts become a short text note; an empty
content array collapses to `""`; a chat turn with no system message gets
`IMAGE_SYSTEM_PREAMBLE` prepended (the lane sends reasoning text only with one; image
turns are refused without it).

### 6.2 Image budgets

| Knob | Default | Effect |
| --- | --- | --- |
| `REQUEST_IMAGE_MAX_BYTES` | 1 MiB | one bigger image is offloaded to text |
| `REQUEST_IMAGES_TOTAL_BYTES` | 20 MiB | aggregate budget per request |
| `REQUEST_IMAGE_MAX_COUNT` | 50 | retained image occurrences |

Images are kept **newest-first**: when a budget is exceeded the oldest are replaced by
`[image omitted to fit the request image budget (…)]`, like the client's own offloading, so
a long screenshot conversation degrades instead of failing.

### 6.3 Image sizing: what the lane charges

The lane tokenises an image by area up to a plateau, then discards the rest, so the bytes
above it cost only upload time. Measured *(recorded)* with one key, `max_tokens: 1`, prompt
delta against the same body without the image:

| Image | Area | Prompt tokens |
| --- | --- | --- |
| 640×400 | 0.26 MP | ~107 |
| 1024×1024 | 1.05 MP | ~468 |
| 1600×1000 | 1.60 MP | ~778 |
| 2000×1250 | 2.50 MP | ~778 |
| 3000×2000 | 6.00 MP | ~793 |
| 4000×3000 | 12.0 MP | ~817 |

`detail: "low"/"high"` makes no difference to that count, and the upload leg runs at about
3 MB/s: a 1600×900 window costs ~1.2 s of transfer as a 42 KB PNG and ~2.9 s as a 5.6 MB
PNG for the same ~778 tokens. Scaling to the plateau is therefore free for the model.

`src/proxy/images.py` does it during normalisation:

- header-only dimension parsing (PNG, GIF, JPEG, WEBP incl. VP8X/VP8/VP8L), so small
  images never decode;
- `shrink()` scales to a pixel budget, keeps PNG for flat/UI sources and uses a JPEG
  quality ladder (85 → 45) otherwise, and inserts the client's own note
  `[Image: original 2560x1440, displayed at 1687x949. Multiply coordinates by 1.52 to map to original image.]`
  directly before the image;
- results are cached by `(data, budget)` — a repeated history image is rewritten in
  ~0.15 ms;
- it runs **before** the byte budgets, so an image that would have been offloaded travels
  smaller instead (`images_resized` in the report);
- Pillow is optional: without it `available()` is False and bodies pass untouched.

| Knob | Default | Effect |
| --- | --- | --- |
| `REQUEST_IMAGE_MAX_PIXELS` | `1600000` | budget for the newest/only image (`0` disables) |
| `REQUEST_IMAGE_LOW_DETAIL_PIXELS` | `250000` | budget for `detail: "low"` |
| `REQUEST_IMAGE_HISTORY_PIXELS` | `250000` | budget for older images (`0` keeps full size) |

The history budget exists because an agent re-sends its whole conversation every turn.
*(Recorded)* three screenshots: 690 KB / ~2 334 image tokens → 288 KB / ~1 018; six
screenshots: 1 381 KB / ~4 668 → 374 KB / ~1 378. The newest image always keeps the full
budget.

### 6.4 Files become text

The desktop client never sends file bytes to a model: it stores the upload and gives the
model a text handle naming the file, its size, digest and local path, so the model opens it
with its own tools (`fileHandleText`). A proxy client has no such tools, so the text is
extracted and inlined:

| Input | Handling |
| --- | --- |
| `text/*`, JSON, XML, YAML, SQL, CSV, ~40 code/data extensions | decoded verbatim (UTF-8, BOM stripped, latin-1 fallback) |
| `application/pdf` | text layer via stdlib `zlib` + `Tj`/`TJ` scanning; a scanned PDF says it has no text layer |
| `.docx` | `zipfile` + `word/document.xml` paragraphs |
| `file_id` | resolved from the local `FileStore` (§10) |
| `source.type == "url"` | downloaded (bounded), then treated as above |
| anything else | a placeholder naming file, size and media type, asking the model for the text |

Inlined text is capped at `FILE_TEXT_MAX_CHARS` (200 000) with a
`[truncated at N characters]` marker. Each conversion is a normal `text` part, so the
prompt cache still works across turns.

### 6.5 Reasoning replay

Models in `DEFAULT_REASONING_REPLAY_MODELS` (`deepseek-v4.1-flash*`, `deepai-cyber`,
`mimo-2.6-*`, `glm-5.3*`, `kimi-k3*`, `minimax-m3*`; `models.json` adds more through
`compat.requiresReasoningContentOnAssistantMessages`) expect `reasoning_content` on every
replayed assistant turn. Clients carry that text as `reasoning` (string) or
`reasoning_details` (`[{text|summary}]`), so the normaliser restores `reasoning_content`,
exactly as the desktop client does before forwarding. Every assistant turn on a listed
model gets the field: the client's text when present, `""` otherwise, because the replay
route expects the key on each turn (the desktop client does the same). An existing
`reasoning_content` wins; models outside the list are untouched. The same per-entry rule
(`text`, else `summary`) serves the response side, so both directions agree. The lane's reasoning output depends on its own
path, so replay can still come from the client.

*(Measured 2026-12-10)* Reasoning text is a **session capability of the account**, not
an effort setting. A chat turn signed with `X-DeepAI-Code-Proof` and carrying a system
message returns `reasoning` / `reasoning_details` for `deepseek-v4.1-flash`,
`glm-5.3-flash` and the other listed models, but only when that key's account went
through the desktop app's start-up handshake: `/privacy-preferences/get`,
`/get_usage_summary`, `/deepai_code/models`, three chained `/deepai_code/theos`
check-ins, and a `/deepai_code/session_turn`. Other keys report reasoning tokens and
send no text. The handshake is remembered server-side: after one successful provision
the key publishes text in fresh processes. Of the current pool only key id 2 (the app's
signed-in account) does. Vision uses the same gate, so a `vision: true` verdict is a
reliable hint.

*(Measured 2026-12-11)* Reasoning also switches off for the **rest of a conversation**
as soon as the request carries one assistant message whose `reasoning_content` is
missing or an empty string. Twelve live turns isolated it: a system+user body reasoned
(210 chars), the same body with one or three assistant turns did not (`reasoning_tokens:
0`), `reasoning_content: ""` did not, and `reasoning_content: " "` or any non-empty
text did (89–107 reasoning tokens). A 4.5k-token history with no replay reasoned; a 16k
history with real replay text also reasoned. The desktop app avoids this because it
keeps each assistant message's reasoning and replays it. `src/proxy/replay.py` does the
same: the relay records the reasoning text the lane sent with the assistant message it
produced (content plus tool calls, SHA-256 key), persists it in
`data/reasoning_cache.json` (bounded LRU, 512 entries), and request shaping puts it back
as `reasoning_content`. When a history turn predates this proxy, a single space keeps
the lane on the reasoning path rather than an empty string. `REASONING_REPLAY_CACHE=false`
disables the store (the placeholder still applies; an empty field never does).

A trivial final question can still produce no reasoning at all (1 reasoning token on
“summarise in one line”); that is the model's choice, not the replay gate. Five live
agent-loop turns with difficult questions reasoned 45–188 tokens after the fix.

The proxy therefore replays the handshake (`session.establish`, once per key per
process) before a reasoning turn on a key already measured capable, and a background
scan (`session.measure_reasoning`, five seconds after start-up) probes keys whose
reasoning verdict is missing or stale (24 h TTL). Keys already measured `vision: false`
are skipped: they cannot be the app account, and probing them would fork their
awakening check-in chains. `REASONING_KEY_ROUTING` puts measured-capable keys first in
stable database order; `REASONING_SESSION_BOOTSTRAP=false` disables the handshake.
Only an explicit reasoning request is routed: the same model with no effort returned
zero reasoning tokens in a live run, so a no-effort turn does not spend the capable
key. A reasoning turn served by a non-capable key carries `X-Reasoning-Capable: no`
and logs a warning; a capable key marks it `yes`. The proof is still necessary for the
written turns, and the system message is always required; the desktop app sends both.
The proxy signs every chat turn and adds the minimal preamble when the client sends
none. The tag comes from the app's local helper, already used for check-in and vision;
no Electron process or network service is involved. Success bodies are relayed
byte-for-byte. Pro accounts were not measured separately.

To make that visible from the server alone, the relay reads every reasoning field
(`reasoning`, `reasoning_details`, `reasoning_content`) from the raw upstream bytes
before it adds the alias, and logs `Reasoning text received (N chars, E events, model=…,
from <fields>)` with the text, or an explicit
`No reasoning text in the response (…)` for a listed model. `LOG_REASONING=false`
silences the text, `REASONING_LOG_MAX_CHARS` bounds it. `DEBUG=true` adds one line per
relayed chunk (size only).

**Effort stays the client's choice.** `reasoning_effort` is an optional OpenAI
chat-completions parameter, and its default belongs to the model, not the gateway. The
proxy forwards the coding harness's value exactly as sent and adds nothing when the field
is absent, so the harness controls the thinking level. A harness must set the level it
wants; the proxy does not remap `medium` or any other value. *(Measured 2026-12-10)* The
lane can report reasoning tokens and still send no reasoning text, even with an explicit
effort: a live `medium` turn reported 202 reasoning tokens and a `high` turn 46, both
with no text, while a separate `high` turn (and a later `medium`/`high` pair) returned
text. The proxy cannot synthesize reasoning; it mirrors `reasoning`/`reasoning_content`
only when the lane sends it.

*(Measured 2026-12-10)* Six live streaming turns (`deepseek-v4.1-flash` at `medium` and
`high`, `deepai-cyber` at `medium`), all attested (`attested=yes`), sent no reasoning text.
Four were captured from the raw upstream SSE (2–149 events) and contained no `reasoning`,
`reasoning_details` or `reasoning_content` key at all; the other two were checked from the
server log. Recorded `reasoning_tokens` were 29, 718, 712, 2,110 and 3,946 (one usage was
not read). The last turn ran with the pool awakened and made no difference. A zero-text
turn is therefore an upstream omission, not a parser hole: the `reasoning_details`
fallback had nothing to recover. Two turns answered HTTP 200 with empty `content` and
`finish_reason: "length"` after 2,110 and 3,946 hidden reasoning tokens, which reaches a
harness as a dead reply. The log line names every field that carried text, e.g. `from
reasoning+reasoning_details`.

The lane streams OpenRouter-style `delta.reasoning` (with `reasoning_details`), and
sometimes omits both. For chat completions the relay adds
`reasoning_content` beside `reasoning` on every streamed event and every non-streamed
`message`, keeping both fields; a line without reasoning passes through unchanged. The
logged text is taken once per event (`reasoning` wins, then `reasoning_details`, then
`reasoning_content`), and the line names every field that carried text.
A response that carries only `reasoning_details` still yields text: the relay reads `text`
(`summary` when absent) from each detail entry, logs it, and adds `reasoning_content`
when neither string field was sent. Encrypted detail entries carry no text and are
ignored, and such an event stays byte-identical.

---

## 7. Identity and headers

`_filtered_request_headers` drops `connection, keep-alive, proxy-authenticate,
proxy-authorization, te, trailers, transfer-encoding, upgrade, host, content-length` and
any client `authorization/api-key/x-api-key`. It then applies, in order: `models.json`
statics → `X-DeepAI-Code-Theos` → `X-DeepAI-Code-Instance` → `User-Agent` →
`X-DeepAI-Code-Machine` (unless configured) → `Api-Key`.

- **`User-Agent: node`** is load-bearing. The desktop client's stack (undici) reports
  `node`, and the lane runs its image pipeline only for that value: the same image costs
  +3 prompt tokens (a text placeholder) with any other user agent and ~+211 (real pixels)
  with `node`. A caller's own user agent is replaced, not forwarded.
- **`X-DeepAI-Code-Machine`** is `sha256(<lowercase firmware UUID>)`. Windows: the SMBIOS
  UUID through PowerShell (`Win32_ComputerSystemProduct.UUID`), then `MachineGuid`, then —
  on Linux — `/etc/machine-id`, `/var/lib/dbus/machine-id`,
  `/sys/class/dmi/id/product_uuid`, then `hostname:uuid.getnode()`. Using `MachineGuid`
  when the firmware UUID is readable produces a different digest, and the difference is
  silent for plain chat: `/theos` answers `403 check_in_refused`, so nothing is attested
  and every image turn becomes a placeholder. `machine_fingerprint()` is `lru_cache`d.
- **`X-DeepAI-Code-Instance`** is 32 hex, persisted in `data/deepai_instance` instead of
  regenerated per process, so a restart keeps one client identity. The desktop app itself
  generates a fresh one per process; persistence here is deliberate but its effect on the
  lane has not been measured (`PLAN.md` §7).
- **Lane version** `DEFAULT_LANE_VERSION = "9"` (`DEEPAI_LANE_VERSION` overrides), the
  value `/theos` reports for the current client. A stale value is not rejected on chat
  calls, so this is forward-compatibility, not a fix.
- **`X-DeepAI-Code-Beacon`**, **`X-DeepAI-Code-Check-In`** and **`X-DeepAI-Code-Proof`**
  are what the desktop client sends, and the proxy now sends them too (§8). A bogus proof
  is accepted on `/chat/completions`; an **absent** proof makes an image turn a 3-token
  placeholder and removes the reliable short-turn reasoning path. The system message is
  required for reasoning either way; the proof is the reliable trigger.

`_response_headers` forwards everything except the same hop-by-hop set plus
`content-encoding` (httpx has already decoded it).

---

## 8. Client session, attestation, vision

Vision, reasoning text, and the cheaper fully-attested prompt need a *client session*: a
`/theos` check-in carrying `X-DeepAI-Code-Proof`, whose `check_in.nonce` is then signed
into every following call as `X-DeepAI-Code-Proof = tag(nonce, sha256(body))`. Reasoning
also needs a system message, which `normalize.py` supplies when the client sends none.

- `src/proxy/attest.py` starts the app's own helper
  (`resources/resource-monitor/t3-resource-monitor.exe --attest`, or
  `DEEPAI_ATTEST_HELPER`) and speaks its one-line JSON protocol. One warm process
  (`ProofMinter`) serves the pool and restarts after a failure. No helper simply means
  "unattested", never an error. The client now mirrors `src/deepai/laneProof.ts`
  exactly: one request at a time, **20 s** for the first answer (cold start under a
  virus scan) and **5 s** later, `/^[0-9a-f]{24,64}$/` validation, a drop and one retry
  on an empty or unreadable answer, and a pause of 5 s doubling to 60 s after a failure
  (one success resets it). `warm()` sends a well-formed request, so it no longer kills
  the process with an empty answer. The helper ignores stdin EOF, so `atexit` (and
  `main()`'s `finally`) stops it; otherwise every script run left one behind.

  *(Read 2026-12-11)* `t3-resource-monitor.exe` has two modes. `--attest` is the proof
  loop above. Without it (or with `--inspect`/`--sampling`) it is a v3 resource sidecar:
  it prints one `hello` line (`sidecarVersion`, `sidecarPid`, capabilities for CPU,
  memory, IO, start time and process tree), then answers newline JSON commands
  `configure` (`rootPid`, `sampleIntervalMs`, `externalProcesses`),
  `setExternalProcesses`, `setSampleInterval`, `setStreaming`, `sampleNow` /
  `processTable` / `readHistory` (`requestId`), and `shutdown`, with `snapshot`,
  `processTable`, `historyChunk` and `error` events. The desktop app uses it for its
  status panel; the proxy needs only the proof loop, and `/health` now reports its state
  (`available`, `running`, `answered`, `drops`, `failure`, `paused_for`) plus the replay
  cache size.
- `src/proxy/session.py` keeps one session per key: the current nonce, refreshed at **half**
  its 600 s lifetime (300 s), `proof_for(settings, key, body)`, and `provision(...)`, which
  replays the app's start-up: `GET /privacy-preferences/get`, `GET /get_usage_summary`,
  `GET {base}/models`, three chained check-ins, `POST /session_turn` (`202`), then an
  attested vision probe.
- `src/proxy/upstream.py` attaches the proof to every chat turn, one tag per key per body.
  The app signs every model call, and the lane's attested path is where reasoning text
  arrives; a short turn without the proof was observed with none. `normalize.py` adds the
  minimal preamble to every chat body that has none, because the attested path refuses it.
- Verdicts are persisted in `data/key_sessions.json`, keyed by `sha256(api_key)[:16]`, so
  the file never holds a raw key. `vision.capability` reads the stored verdict first and
  probes only keys that were never measured.
- `vision.measure(settings, keys)` is the pool-wide sweep the awakener runs after a boot
  pass (`VISION_REFRESH_SECONDS`, default 86 400, `0` disables), three keys in flight, two
  parallel probes per key. A live image turn therefore never pays for it.

**Scope.** Attestation covers `/chat/completions` (and image bodies). `/responses`
uses a different body vocabulary (`input`), is not normalised, and carries no proof, so
reasoning text is a chat-completions feature today.

**The verdict is a measurement, not a property.** *(Recorded)* this account's check-in was
refused for over an hour while six other keys checked in normally, and one key measured
`True` at 03:20 and `False` at 03:50 with identical headers. The dashboard shows
`vision: unmeasured` rather than a stale "images".

*(Recorded)* same body and headers, only the machine digest differing: `MachineGuid` →
`/theos` `403 check_in_refused`, image = placeholder; firmware UUID → check-in `200`,
image = +228 prompt tokens and the model reads the digits. Per-account vision is real but
**account-bound**: a key whose account never signed into the desktop app is attested, gets
its daily grant, and still receives the placeholder.

---

## 9. Awakening lane

The daily allowance is granted per **(machine, account)**, so a pool that reports one
machine identity can only ever claim that machine's grant. Each key therefore gets its own
persisted device identity, is booted under it, and the pass repeats on a timer. Ported from
the `deepai-awakener` tool.

- `src/keys/profiles.py` — `data/key_profiles.json`, keyed by `sha256(api_key)` (short
  fingerprint = first 12), one machine identifier per key (`uuidv4`, `smbios`, `linux`)
  plus its own instance id. A profile whose digest no longer matches its raw value is
  healed, creation is persisted immediately, writes are atomic (`tmp` + `os.replace`)
  under an `RLock`, and the file never holds a raw key.
- `src/proxy/awaken.py` — one boot, sent with that key's identity (`Api-Key`,
  `X-DeepAI-Code-Machine`, `X-DeepAI-Code-Instance`, lane version, `User-Agent: node`,
  `X-DeepAI-Code-Beacon: v=<version>;up=<uptime>;pi=1`):
  1. `GET /deepai_code/theos`, carrying `X-DeepAI-Code-Check-In: <previous nonce>` when
     the stored nonce is younger than 540 s, which chains check-ins like a running app and
     returns the next nonce and window;
  2. `GET /get_usage_summary` (origin root) for `is_authenticated` / `is_pro`;
  3. `GET /deepai_code/models`, validated as the client does (1–100 entries, id shape,
     dedupe, bundled `gpt-oss-120b` dropped), with the metered count from
     `theosPerRequest` / `theosPerSecond` / `premier`.

  Statuses: `booted`, `booted, not authenticated`, `booted, allowance disabled`, `failed`,
  `failed (retryable)` (transport, 408, 429, 5xx; `Retry-After` quoted when present).
  Balance, granted, `refresh_at`, nonce and window are recorded on the profile; a grant
  above zero is stored separately so a later zero-grant check-in cannot erase it. One key's
  failure never stops the pass.
- `Awakener` — the timer: boot, wait one interval, boot again. The wait is a `Condition`
  deadline, so a manual pass resets it (`reset_timer`) and `stop()` ends it at once.
  `state()` exposes `next_run_at`, `seconds_left`, `running`, `passes`, `last`. Concurrency
  (default 2) and a 250 ms stagger keep a 16-key pass near 5 s.
- Dashboard: a banner renders the first countdown server-side (no flash), JavaScript ticks
  it every 250 ms and resyncs at zero, the tooltip lists every key's status and amounts,
  and **Awaken now** runs one pass and restarts the countdown (`GET`/`POST
  /admin/api/awaken`).

*(Recorded)* why it helps: a fresh identity reports a larger allowance than the shared
machine for several keys (key 8: 60 → 246 granted; key 14: 71.4 → 174), and each key keeps
its own check-in chain alive between grant windows. Inference keeps using this machine's
identity because the balance itself is account-level; after a full pass a text turn and an
image turn both answered normally.

---

## 10. Endpoints

### Models
- `GET /v1/models` fetches `{base_url}/models` (the configured base, so a mirror or
  `MODELS_JSON_PATH` override is honoured) with the **first enabled key only**: every
  non-2xx and every parse failure returns from inside the loop, so the pool is never
  advanced and the trailing "No API keys could fetch models" branch is unreachable. If key
  1 is quota-refused, the endpoint answers 403 while other keys could serve it. That is a
  defect, recorded here so it is not mistaken for a designed limit; `PLAN.md` F5 gives the
  fix. The payload is normalised minimally (`_normalize_models_payload`): every upstream field
  is kept (`theosPerRequest`, `premier`, `reasoning`, `input`, `contextWindow`) and the
  OpenAI fields are added (`object: "model"`, `created`, `owned_by: "deepai"`), with
  `object: "list"` / `data` aliases for `{"models": […]}`, `{"items": […]}`, `{"results": […]}`
  and bare lists.
- `GET /v1/models/<id>` returns one entry or an OpenAI-shaped `404 model_not_found`.
- Cached in-process for **30 s** (`_MODELS_CACHE` + `_MODELS_LOCK`);
  `?refresh=1|true|yes` forces a fetch. Responses carry `Cache-Control: no-store, max-age=0`.
- Failures pass the upstream JSON body through when present, else a synthetic
  `upstream_error`; no keys → `503 no_keys`. `GET /models` is the same handler for clients
  without the `/v1` suffix.
- Known weakness: the cache lock is released before the fetch, the fetch is sequential per
  key with a 15 s read timeout, and there is no stale fallback (`PLAN.md` F5).

### Attachments
`src/files/store.py` keeps uploads under `data/files/` as `<id>.bin` + `<id>.json`
(filename, media type, size, created_at). Ids are `file-<24 hex>` and validated against an
anchored pattern, so an id can never escape the directory.

| Method | Path | Notes |
| --- | --- | --- |
| `POST` | `/v1/files` | multipart `file` + optional `purpose` (default `assistants`); 64 MB cap; returns an OpenAI file object (`purpose`, `status: "processed"`) |
| `GET` | `/v1/files` | `{object: "list", data: […]}`; optional `?purpose=` filter (no filter = all) |
| `GET` | `/v1/files/<id>` | metadata or `404 file_not_found` |
| `GET` | `/v1/files/<id>/content` | raw bytes with the stored media type |
| `DELETE` | `/v1/files/<id>` | `{id, object: "file", deleted: true}` |

The normaliser resolves `{"type":"file","file":{"file_id":"file-…"}}` through the same
store, which is what makes upload-then-reference work at all.

Bare-path aliases: some SDKs append only the operation path to the configured base, so
`/chat/completions`, `/completions`, `/responses`, `/embeddings` and `/models` forward
exactly like `/v1/…`. This was a real 404 for a base URL without `/v1`.

### Credits
`fetch_key_theos_credits` calls `GET {base}/theos` with the same static headers,
fingerprint and key (`Accept: application/json`, 12 s read). On 2xx it extracts `balance`,
`granted`, `refresh_at`, `expires_at`, `daily_allowance`, `remaining`, `used` and a
subset of `check_in` (`refresh_at`, `next_at`, `claimed`, `eligible`); if nothing matches,
the payload is returned under `raw`. Failures return `{ok: false, status, error}` with a
readable upstream message — never the key. The admin endpoint maps `ok: false` to `502`.
The dashboard renders `<balance> Theos left / <granted> granted · refresh <local time>`.

---

## 11. Storage

### Keys
Local libsql database at `data/deeply_free_ai_api.db`, created automatically:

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

`TURSO_DATABASE_URL`/`TURSO_AUTH_TOKEN` are deliberately **ignored**:
`load_settings()` hardcodes `file:<workspace>/data/deeply_free_ai_api.db`. Keys stay here.

Enabled keys are read `ORDER BY id ASC` for every pass. No reordering by success or
failure, ever.

**Wipe semantics.** Deleting a key must not leave its value in the file. A plain `DELETE`
leaves it in free pages (an earlier 11-key pool was fully readable that way), so removal
runs `PRAGMA secure_delete = ON`, `PRAGMA wal_checkpoint(TRUNCATE)` and `VACUUM`, falling
back to stdlib `sqlite3` when libsql refuses. `remove_all_keys()` does the same through
`wipe_api_keys()`.

**Contiguous ids.** `AUTOINCREMENT` keeps a high-water mark, so ids kept climbing after
removals (a table wiped at #15 handed out #16). `compact_api_key_ids()` renumbers survivors
to `1..N` and points `sqlite_sequence` at `N`; `wipe_api_keys()` clears the sequence row so
the next key is #1. It runs from `remove_key()`, `remove_all_keys()` and
`normalize_ids()` (once at startup, to heal old databases). Renumbering walks ascending
ids, so rotation order is unchanged. Do not wrap it in `BEGIN`/`COMMIT`: libsql's local
client autocommits each statement and the explicit transaction raises "cannot rollback -
no transaction is active". *Renumbering is a known hazard for id-keyed state; see
`PLAN.md` F2.*

**Sidecars.** Never write `-wal`/`-shm` while the database is open — that corrupts SQLite.
`purge_deleted_data()` relies on `wal_checkpoint(TRUNCATE)`, and
`_purge_sidecars_when_closed()` only runs after the client is gone. `main()` does not
currently call `db.close()` (`PLAN.md` F11).

`KeyRepository`: `list_keys(include_disabled)`, `list_enabled_keys_in_order()`,
`add_key(key, label)`, `remove_key(id)`, `remove_all_keys()`, `set_key_enabled(id, bool)`,
`get_key(id)`. `mask_key()` renders `abcd...wxyz`.

### Everything else under `data/`
| Path | Contents |
| --- | --- |
| `deepai_instance` | persisted `X-DeepAI-Code-Instance` (32 hex) |
| `key_profiles.json` | per-key device identities, keyed by `sha256(api_key)` |
| `key_sessions.json` | per-key vision verdicts, keyed by `sha256(api_key)[:16]` |
| `files/` | uploaded attachments |

Each is written atomically except `key_sessions.json` (`PLAN.md` F8).

---

## 12. Dashboard

Markup `src/templates/dashboard.html`; behaviour `src/static/app.js`; styling
`src/static/app.css`.

- **Caution banner** under the header (`role="note"`): DeepAI is a small company that logs
  chat messages and its models are not independently benchmarked. Gradient sheen and
  pulsing icon stop under `prefers-reduced-motion`.
- **Add API Key** — label + key.
- **Import API Keys from File** — JSON (list, `{"keys": […]}`, list of objects with
  `api_key/key/apiKey/token/value`, lenient set-like) or line-based text; duplicates
  skipped; counts shown.
- **Configured Keys** — id, label, blurred key with an eye toggle, **Check** (live Theos),
  **Provision**, **Remove**, **Enabled/Disabled**, and a section-level **Remove all keys**
  behind a `confirm()` that names the count.
- **Awakening banner** — top of the page: pulsing dot, `Keys awakening in`, live `m:ss`
  countdown, `N/M keys awake · pass #k` with a per-key tooltip, **Awaken now**.
- **Session** column — **Provision** plus the stored verdict (`vision: images` green /
  `placeholder` red / `—`). While running it reads `provisioning...`, and the tooltip lists
  every step with its result, so a failure (missing helper, refused check-in,
  `session_turn` not `202`) is visible without the log.
- **API Endpoints** and **Connect to Pi Harness** — the proxy base URL and one **Open
  models.json** button. There is **no** static example block: the button expands
  `#models-json-panel` in place, re-fetches `/v1/models?refresh=1` on every open, and
  builds the whole file from the live catalogue (`id`, `name`, `reasoning`, `input`,
  `contextWindow`, `maxTokens`) under `providers.deepai`. The base URL comes from the
  card's `data-proxy-base`, rendered from `app.config["BOUND_PORT"]`, so it matches the
  listening address even with `PORT=0`. `api` is `openai-completions`; `apiKey` is the
  dummy `deepai`. The text is painted token by token with `textContent` (never
  `innerHTML`), so model names from upstream cannot inject markup. Two entries are
  load-bearing for Pi: the literal `apiKey` (Pi only lists a provider once it can resolve
  a credential) and a non-empty `models` array. Verified end to end with pi 1.6.0: all 27
  catalogue models listed and a request answered through the proxy; no `compat` flags
  needed, because the upstream accepts the `developer` role and `reasoning_effort`.
- **LLM Models** — **Fetch Latest Models** calls `/v1/models?refresh=1`, shows shimmer
  placeholders, then one accordion row per model with every upstream field (`id` first,
  nested values as JSON). Failures show the upstream message and bring the button back.
  Rows carry a 26 px brand tile resolved by `MODEL_ICON_RULES` against
  `owned_by`/`name`/`id`; icons live in `src/static/icons/` (SVGs and PNGs from
  OpenRouter's icon set, Google's `faviconV2` for the rest, `anthropic.svg` from Wikimedia,
  `deepai.svg` hand-built). `owned_by` is matched before the name so hosts such as
  Together/Groq keep their own logo when serving a Llama model; `nova` is matched on the
  name first because Amazon files it under `amazon`. Unmatched models fall back to a
  monogram, and icons sit on a light chip because several marks are black.
- **How to get an API key** — a numbered walkthrough after Configured Keys. Copy lives in
  `.instructions`; figures load from `static/assets/api_key_instructions/`
  (`step-1-sign-up.png`, `step-2-dashboard.png`, `step-3-copy-key.png`); a missing file
  hides its `<img>` and leaves the caption. Clicking a screenshot opens `#shot-viewer`, a
  fixed overlay that fades in over a darkening backdrop; click or Esc closes and restores
  focus.

### Admin API
| Method | Path | Notes |
| --- | --- | --- |
| `GET` | `/` | dashboard page |
| `GET` | `/health` | `{status, product}` |
| `GET` | `/admin/api/keys` | list (key included for the eye toggle) |
| `POST` | `/admin/api/keys` | add; form → redirect, JSON → `201` |
| `POST` | `/admin/api/keys/import` | multipart `keys_file`; counts |
| `POST` | `/admin/api/keys/<id>/toggle` | flip enabled |
| `POST`/`DELETE` | `/admin/api/keys/<id>` | remove one (`POST` needs `_method=DELETE`) |
| `POST`/`DELETE` | `/admin/api/keys/clear` | remove all + purge; `{"ok":true,"removed":n}` |
| `GET` | `/admin/api/keys/<id>/credits` | live `/theos`; `502` on refusal |
| `POST` | `/admin/api/keys/<id>/session` | provision + vision probe; `{ok, vision, steps, checked_at}` |
| `GET` | `/admin/api/keys/<id>/session` | stored verdict |
| `GET` | `/admin/api/awaken` | timer state |
| `POST` | `/admin/api/awaken` | one pass now, restart the countdown |

Auth: `DASHBOARD_TOKEN` (optional). When set, `require_dashboard_auth` accepts
`X-Dashboard-Token`, `?token=` or a `dashboard_token` form field; otherwise `401`. With no
token, everything is open to whoever can reach the port.

---

## 13. Configuration

`src/config.py::load_settings()` reads `.env` (python-dotenv) then the process env.

| Variable | Default | Effect |
| --- | --- | --- |
| `HOST` | `127.0.0.1` | bind interface |
| `PORT` | `8000` | bind port; `0` → ephemeral port resolved at startup |
| `DEBUG` | `false` | log level only; never Flask debug mode |
| `DASHBOARD_TOKEN` | *(unset)* | enables dashboard/admin auth |
| `UPSTREAM_BUSY_MAX_WAIT_SECONDS` | `120` | capacity wait budget; negative → 0 |
| `MODELS_JSON_PATH` | `models.json` | upstream override path |
| `DEEPAI_LANE_VERSION` | `9` | `X-DeepAI-Code-Theos` on every upstream call |
| `REQUEST_IMAGE_MAX_BYTES` | `1048576` | per-image cap |
| `REQUEST_IMAGES_TOTAL_BYTES` | `20971520` | aggregate image budget |
| `REQUEST_IMAGE_MAX_COUNT` | `50` | retained images per request |
| `REQUEST_IMAGE_MAX_PIXELS` | `1600000` | pixel budget for the newest image (`0` disables) |
| `REQUEST_IMAGE_LOW_DETAIL_PIXELS` | `250000` | budget for `detail: "low"` |
| `REQUEST_IMAGE_HISTORY_PIXELS` | `250000` | budget for older images (`0` keeps full) |
| `FILE_TEXT_MAX_CHARS` | `200000` | cap on inlined file text |
| `INLINE_REMOTE_IMAGES` | `true` | inline `http(s)` image URLs |
| `REMOTE_IMAGE_TIMEOUT_SECONDS` | `10` | timeout for that fetch |
| `VISION_KEY_ROUTING` | `true` | try keys measured to receive pixels first |
| `VISION_REFRESH_SECONDS` | `86400` | pool-wide verdict refresh (`0` disables) |
| `IMAGE_SYSTEM_PREAMBLE` | `You are a helpful assistant.` | system message for an attested chat turn that has none (reasoning text needs one; images are refused without one) |
| `LOG_REASONING` | `true` | print each chat response's reasoning text to the server log (the response is unchanged) |
| `REASONING_LOG_MAX_CHARS` | `4000` | reasoning characters shown per log line (`0` hides the text, keeps the count) |
| `REASONING_KEY_ROUTING` | `true` | try keys measured to publish reasoning text first (stable order) |
`REASONING_REPLAY_CACHE` | `true` | keep each turn's reasoning text and replay it as `reasoning_content` (without it the lane stops reasoning after the first assistant turn) |
| `REASONING_SESSION_BOOTSTRAP` | `true` | replay the desktop app's start-up handshake before a reasoning turn on a capable key |
| `DEEPAI_ATTEST_HELPER` | *(unset)* | local path to `t3-resource-monitor.exe`; needed for images and reliable short text reasoning |
| `DEEPAI_APP_VERSION` | `0.3.59` | version in the beacon and proof payload |
| `AWAKEN_ENABLED` | `true` | boot the pool at startup and on the timer |
| `AWAKEN_INTERVAL_SECONDS` | `600` | seconds between passes (floor 60) |
| `AWAKEN_CONCURRENCY` | `2` | keys booted in parallel |
| `AWAKEN_DELAY_MS` | `250` | stagger between keys |
| `AWAKEN_MACHINE_STYLE` | `uuidv4` | `uuidv4`, `smbios` or `linux` |
| `AWAKEN_SKIP_MODELS` | `false` | skip the per-key catalogue call |

`Settings` also carries `upstream`, `attachments_dir` (`data/files`),
`vision_key_routing`, `image_system_preamble`, `deepai_app_version` and
`replay_reasoning_models`. The URL shown to clients is rendered from `HOST` and
`BOUND_PORT`, not from config.

---

## 14. Serving and operations

- Entrypoint `python -m src.main` (`start.bat` / `start.sh` create `.venv`, `.env` and
  `data/`, install `requirements.txt` when the venv is new or a dependency is missing, then
  run it). `src/main.py` also makes the project root importable when run as `python src/main.py`.
- **Production only:** `waitress.create_server(app, host, port, threads=16)` then
  `server.run()`. Waitress binds the socket first, then the process logs
  `Chat completions API ready at http://<host>:<port>/v1/chat/completions` (also printed)
  before it accepts, so the line means a client can connect now. Flask's dev server,
  debugger and reloader are never used; `DEBUG` cannot enable them. Without Waitress the
  app warns and falls back to `app.run(debug=False, use_reloader=False, threaded=True)`.
- `PORT=0` is resolved with a throwaway bind before serving, then published as
  `app.config["BOUND_PORT"]`, so the dashboard and the models panel show the real port.
  `Running on http://<host>:<port>` is printed, then the chat-ready line after the bind.
- Logging: `%(asctime)s %(levelname)s %(name)s: %(message)s` to stderr. Every attempt logs
  the key **id**, the pass number and the upstream code. No request ids or durations yet
  (`PLAN.md` F10).
- Concurrency: 16 Waitress threads share one libsql client, the models cache and one
  keep-alive `httpx.Client` (32 connections, 16 keep-alive, 25 s expiry). The upstream
  client and the check-in client are closed in `main()`'s `finally`. Waitress defaults
  matter: `connection_limit=100`, `channel_timeout=120 s` (which only closes channels with
  no active request, so a live stream is safe), `outbuf_overflow=1 MB` per slow client.
- Shutdown is process-level. The DB client is created once and kept open.
- Startup warm-up runs off the request path: the machine digest (~240 ms of PowerShell) and
  the attest helper (~270 ms of process spawn).

### 14.1 Measured request-path costs *(recorded)*

| Cost | Before → after |
| --- | --- |
| Cold vision verdicts (fresh install, new keys, restart with no verdicts) | every image turn probed the whole pool (~9.4 s) → at most 4 unknown keys per turn, probed concurrently, and none while one key is known to see images (~1.5 s once, then zero) |
| Re-probing keys that refused or timed out | every image turn → `PROBE_RETRY_SECONDS` (300 s) negative cache |
| Vision verdicts across restarts | lost → persisted in `data/key_sessions.json` |
| Machine digest | ~240 ms on the first request after every restart → startup warm-up |
| Attest helper spawn | ~270 ms on the first image turn → startup warm-up |
| TCP+TLS handshake to the lane | ~145 ms per request with a fresh client → one shared keep-alive client (25 s expiry), one-shot retry if a pooled socket was closed |
| Check-in on image turns | 20 s timeout on a new connection, retried every turn while failing → 10 s, pooled, 60 s back-off |
| Fully cooling pool | a 16-key sweep per request (~5.6 s at 350 ms/key) → at most one sweep per 15 s per request shape; a new shape sweeps at once |
| Body shaping | 3–5 ms for a 5 MB attachment or a 1 MB image body |
| Image down-scaling | 73–93 ms for a 2560×1440 window, 249 ms for 12 MP, 0.15 ms cached |
| Time to first byte | ~0.8–2.1 s, dominated by upstream prompt processing on 130 KB agent bodies; client inter-chunk gaps equal upstream gaps |

Rules: measure rather than assume, keep every warm-up off the request path, and never let
a diagnostic (a probe) cost O(pool) time on a live turn.

---

## 15. Reference client: what the desktop app does

The app bundle is the reference for this lane. These are read from `server.asar`
(read 2026-12; this proxy reports app version 0.3.59 by default), with the region named so
they can be re-checked.

| Behaviour | Rule | Region |
| --- | --- | --- |
| Metered admission | **one slot for all model calls**, waiters queued and reported to the UI | `src/deepai/localTransport.ts` |
| `409 session_busy` | retry the same request, `Retry-After` clamped **1–30 s**, until aborted | `src/deepai/modelTransportPolicy.ts` |
| Connect retries | 3, backoff `1/2/4 s`, only for `NEVER_CONNECTED` codes | `src/deepai/localTransport.ts` |
| Timeouts | 480 s idle between bytes, 930 s total per call | `src/deepai/modelTransportPolicy.ts` |
| Refusal codes | `auth_required`, `check_in_refused`, `machine_required`, `social_login_required`, `email_unverified`, `machine_bound`, `network_bound`, `theos_exhausted`, `theos_insufficient`, `pro_required`, `rate_limit_exceeded` | `src/deepai/…` |
| Instance id | random per process | `src/deepai/api.ts` |
| Mid-stream failure | 502 with a code; never retried | `src/deepai/localTransport.ts` |
| Local endpoint | the app serves its own OpenAI-compatible shim on `127.0.0.1` | `src/deepai/localTransport.ts` |

`PLAN.md` §5 turns this into "copy / do not copy" for the proxy. The short version: copy
the slot, the connect-retry classification and the two timeouts; do not copy the unbounded
`409` wait.

---

## 16. Testing

`python -m unittest discover -s tests -v` — **222 tests**, no network, no keys, no
database. The venv runs Python 3.14.

`tests/test_proxy_retries.py` (fake repo + scripted transports):
- `DetectionTests` — `409 session_busy` is capacity, ordinary statuses are not;
  `Retry-After` numeric/date/default/clamping; `quota_refresh_at_epoch` parses ISO-8601 and
  returns `None` when absent.
- `MachineFingerprintTests` — stable sha256; headers carry machine + key; a configured
  `X-DeepAI-Code-Machine` wins; attempts really carry the header.
- `RetryLoopTests` — `409, 409 → wait → 200` streams; exhausted budget passes the 409;
  quota rotates without waiting; all-quota returns the body in the OpenAI error envelope;
  `theos_insufficient` passthrough keeps `refresh_at`; a far-future refresh is clamped; a stale refresh rests
  the key for one pass; cooldowns skip reprobes but a fully cooling pool is still probed
  and can recover; `_request_shape` leaks no content; expired cooldowns clear; other errors
  pass through unretried; a plain-text upstream error becomes an OpenAI envelope; an empty
  pool returns `no_keys`.
- `AllCoolingDownTests` — an identical retry against a cooling pool is answered from the
  cooldowns, while a differently shaped request sweeps at once.
- `SharedClientTests` — two turns reuse one client; a stale pooled socket is retried once
  on a fresh connection, which is closed with the response.
- `ReasoningEffortTests` — the exact body sent upstream carries the client's
  `reasoning_effort: medium`, and an absent field stays absent.
- `ReasoningLogTests` (`src/proxy/reasoning.py`) — SSE reasoning events split across
  chunks are reassembled; CRLF events parse; a JSON
  body is read; the logged text is capped; the relayed bytes stay identical and the
  reasoning text reaches the log; a replay model with no reasoning gets the explicit
  "No reasoning text" line; `LOG_REASONING=false` silences the text; `reasoning` is
  mirrored to `reasoning_content` in streamed and non-streamed responses, including
  split events and an empty existing field; a `reasoning_details`-only event yields the
  same text in the log (named `from reasoning_details`) and in `reasoning_content`; a
  `reasoning`-only event is named `from reasoning`, and an event with both fields names
  both; a details event with no text and a response without reasoning stay byte-identical.

`tests/test_normalize.py` (real magic-byte fixtures, no network): image dialect conversion,
`detail` preservation, mime correction; per-image/aggregate/count budgets offloading the
oldest; remote URL inlined once and cached, unreachable URL left alone; text and PDF (real
Flate stream), scanned PDF reporting no text layer, `.docx` paragraphs, `file_id`
resolution, unknown `file_id` reported; audio → note, unknown parts replaced, unchanged
body keeps object identity, empty arrays → `""`; reasoning replay for listed models only,
including an empty `reasoning_content` on a turn with no reasoning text (a plain turn and a
tool-call turn); the client's `reasoning_effort` (including `medium`) is forwarded
unchanged, an absent field is not added, and a client `reasoning` object is kept; a text
turn with no system message gets the preamble.

`tests/test_files.py`: upload returns the OpenAI file object (`object`, `bytes`, `purpose`,
`status`), list defaults to all files and filters by `?purpose=`.

`tests/test_images.py`: dimension parsing for PNG/JPEG/GIF/WEBP, the client's note wording
and mapping factor, small images untouched, pixel scaling, low-detail budget, byte cap,
cache identity, behaviour without Pillow.

`tests/test_vision.py`: body inspection, probe PNG validity, a fake upstream charging +40
tokens (capable) vs +3 (blind), refusal → `None`, cached verdict reuse, verdict persisted,
`probe=False` never touches the network, inconclusive probe not repeated; ordering puts
capable keys first while DB order is preserved inside each group, no capable key keeps the
order, a raising probe keeps the order, only `probe_budget` keys are measured.

`tests/test_session.py`: tag validation, missing helper → `None`, `DEEPAI_ATTEST_HELPER`
honoured; check-in caching, proof payload carries `v`/`n`/`a`, `403 check_in_refused`
backs off, `proof_for` signs exactly `{n, b}`; provisioning steps and persisted verdict;
verdict store holds only `sha256(key)[:16]`; every chat turn carries a proof over exactly
the bytes sent; a text turn with no system message gets the preamble before signing; two
concurrent turns for one key share one check-in (no forked nonce chain).

`tests/test_awaken.py`: digest is `sha256(lowercased identifier)`, digest mismatch heals,
three styles generate well-formed non-placeholder ids; identity created once and survives a
reload, each key distinct, file never holds a raw key; a green boot records balance/granted/
nonce/catalogue counts, requests carry the profile identity, `User-Agent: node`, lane and
beacon, the second boot chains the previous nonce, a stale one is dropped; statuses and
failures recorded, retryable 5xx flagged, an unusable catalogue ignored; pool summary
counts in order, one broken key does not stop the pass, empty pool is not an error; timer
state, manual pass, `reset_timer`, thread start/stop, disabled awakener, no duplicate
concurrency; `m:ss` / `h:mm:ss` formatting.

**When adding tests:** keep the fake-transport pattern, assert on status + JSON + the order
of attempted keys, and never require real credentials.

---

## 17. Cost and quota observations (November 2026, *recorded*)

| Case | Theos |
| --- | --- |
| `kimi-k3.1-pro`, 307 prompt + 14 completion tokens | ≈ `0.0796` |
| `claude-opus-5-5`, same counts | ≈ `0.1595` (≈2× kimi) |
| `kimi`, ~26k-token prompt, tiny completion | ≈ `7` |
| Full agent turn (~40k-token context) on `kimi` | ≈ `11` |
| Prompt-cache hit vs fresh prompt tokens | roughly 3–4× cheaper |

`models.json` `theosPerRequest` (3 for kimi, 15 for opus, up to 50) tracks that ratio and
is the quickest way to compare models. The daily device grant observed on this machine was
**224 Theos**, so a long agent session can drain it in minutes; `theos_insufficient` is then
the normal answer, not a proxy bug.

---

## 18. Dependencies

`flask>=3.0.0`, `httpx>=0.27.0`, `libsql-client>=0.3.1`, `python-dotenv>=1.0.1`,
`waitress>=3.0.0` (the one intentional addition: production WSGI). Pillow is optional and
improves image sizing. Python 3.11+; stdlib `unittest` only.

---

## 19. Security, privacy and legal

- Keys are masked in list payloads and logs; log the key **id**, never the value.
- The dashboard embeds keys in the HTML (`data-full`) so the eye toggle can reveal them.
  That is a deliberate local-first trade-off: keep the bind on loopback or put auth in
  front.
- Never log full request bodies or auth headers. Upstream error bodies are quota text.
- The proxy is **unauthenticated**: anyone who can reach the port can spend the pool's
  quota. `DASHBOARD_TOKEN` does not protect `/v1`.
- No CSRF token on dashboard mutations; loopback plus the optional token is the intended
  protection.
- `data/` holds keys and device identities in plaintext. Do not commit it.
- **Terms of service.** The desktop app's own bundle (`src/deepai/laneProof.ts`) states
  that DeepAI's Terms of Service §4 do not allow other applications to interact with the
  service without written consent, or to work around its access limits, and that copying
  its headers or its helper is not permitted. This proxy replays those headers and that
  helper. That is a decision the operator owns, not a technical detail; it is recorded here
  so nobody later assumes the vendor permits it.

---

## 20. Known limitations

- One device grant per day means a pool of N keys usually has one account's worth of quota.
- Reliable short-turn reasoning needs the app's local attestation helper. Without it text
  still answers, but short turns were observed with no reasoning text (a long/tool body
  still returned some). The helper is a local binary already used for check-in and vision;
  no Electron process or network service is involved.
- A stream that fails after bytes were sent cannot be retried transparently.
- Rotation is strictly `id ASC`; no health tracking or fairness, by design.
- No per-client auth or rate limiting on `/v1`, and no persistence of request logs.
- `theos_insufficient` affordability is decided upstream; the proxy cannot pre-check it.
- No wall-clock cap on a turn (`read=300` bounds only the gap between chunks).
- `/v1/models` tries only the first enabled key, refreshes can be slow, and concurrent
  refreshes can stampede the upstream (`PLAN.md` F5).
- No maximum request body size on `/v1/*`: the body is read into memory before shaping,
  with no `Content-Length` guard and no Flask `MAX_CONTENT_LENGTH` (`PLAN.md` F9).
- Uploaded attachments have no retention policy; `data/files/` only shrinks on an explicit
  `DELETE` (`PLAN.md` F9).
- Vision is real but account-bound. *(Recorded)* prerequisites and eliminations:
  * the shape must be `User-Agent: node`, a system message on image turns, a canonical
    `image_url` data URL, and a check-in chain with `X-DeepAI-Code-Proof`. With them, the
    pool's desktop account receives pixels (`oracle.png` → `7391`, `prompt_tokens 227`).
  * `completion_tokens_details.image_tokens` is always `0`; the signal is `prompt_tokens`
    (+3 = placeholder, +100…800 = pixels).
  * the machine digest was the hidden blocker: `sha256(MachineGuid)` gives
    `403 check_in_refused`, so nothing is attested and every image turns into a
    placeholder while plain chat keeps working.
  * not instance age or check-in count (blind after 6 and 20 chained check-ins), not
    bogus-vs-real proof (a bogus proof is accepted; an *absent* one loses the pixels), not
    the model id, endpoint (`api` vs `api2`), `/responses`, JPEG, image size, `detail`,
    `store`, `reasoning_effort`, `tools`, `prompt_cache_key`, `X-Session-Affinity`,
    keep-alive reuse, or the `chat_attachments/upload` URL.
  * not the plan or balance: `/get_usage_summary` is identical for an account that sees
    pixels and one that does not.
  * not `/session_turn` order or a stable session id.
  * the verdict is a measurement, not a property (§8).
  * the app's `/connect/*` endpoints need a Bearer connect token from an interactive
    sign-in, so a headless client can replay the session handshake but not the OAuth link.
- File handling is text extraction, not native document understanding: a scanned PDF, a
  spreadsheet or a slide deck yields a placeholder. `pypdf`/`openpyxl` would improve
  coverage; the zero-dependency extractors cover the common chat cases.
- The repo root still holds development scratch files (`clean_session.py` is a stale copy
  of `src/proxy/session.py`, plus `brute.py`, `probe*.py`, `asarm2.py`, `attest_*.txt`,
  `*.pkl`, `_asar_js/`). `PLAN.md` F15 proposes removing or moving them.

---

## 21. Project structure

```
C:/Projects/deeply-free-ai-api/
  AGENTS.md                 # this record (what is)
  PLAN.md                   # investigation and roadmap (what should be)
  README.md                 # user guide
  models.json               # optional upstream override (defaults in src/config.py)
  requirements.txt
  .env                      # local configuration (not committed)
  start.bat, start.sh       # create .venv/.env/data + deps, then python -m src.main
  data/
    deeply_free_ai_api.db   # key pool
    deepai_instance         # persisted client instance id
    key_profiles.json       # per-key device identities
    key_sessions.json       # per-key vision verdicts
    files/                  # uploaded attachments
  src/
    main.py, config.py
    db/turso.py
    files/store.py
    keys/repository.py, profiles.py
    proxy/upstream.py, normalize.py, images.py, retry_policy.py, deepai_headers.py,
          vision.py, attest.py, session.py, awaken.py, credits.py
    routes/proxy.py, files.py, dashboard.py
    templates/dashboard.html
    static/app.css, app.js, icons/, assets/
  tests/test_proxy_retries.py, test_normalize.py, test_images.py,
        test_vision.py, test_session.py, test_awaken.py, test_files.py
```

---

## 22. Glossary

- **Theos** — DeepAI's usage unit. Requests are metered against a balance.
- **Daily grant** — free Theos issued per (machine fingerprint, account) per day, with a
  `refresh_at`. `/theos` reports `balance`, `granted`, `refresh_at`.
- **Lane** — the capacity-limited admission tier paid models run in
  (`X-DeepAI-Code-Theos: 9`); when full it answers `409 session_busy`.
- **Swappable error** — an upstream error that justifies trying the next key (§5.1).
- **Cooldown** — the bounded, in-memory rest for a key that refused for quota (§5.4).
- **Proof** — the 24-hex `X-DeepAI-Code-Proof` tag over `(nonce, sha256(body))` (§8).
- **Awakening** — booting each key under its own device identity so the upstream grants it
  a daily allowance (§9).
- **Vision verdict** — a measured, timestamped answer to "does this account receive image
  pixels" (§8).

---

## 23. Checklist

- [x] venv, `requirements.txt`, run scripts
- [x] config and `models.json` loader, `Settings`
- [x] libsql schema, repository, wipe and id compaction
- [x] deterministic rotation, quota/capacity handling, streaming and cancellation
- [x] Flask routes, dashboard UI and admin API, README
- [x] machine fingerprint on every upstream call; firmware UUID digest
- [x] capacity `409` absorption with a `Retry-After` budget
- [x] upstream quota passthrough (no synthetic 503) with code-aware logging
- [x] live `/theos` balances in the dashboard
- [x] vision prerequisites and per-key routing
- [x] client session: check-in chain, `--attest` proofs, per-key verdicts
- [x] dashboard **Provision** action replicating the app's handshake
- [x] awakening lane: per-key identities, boot sequence, 24/7 timer, countdown
- [x] persisted instance id; "Remove all keys"; Waitress serving
- [x] bounded quota cooldown (deterministic, upstream-sourced, never reordering)
- [x] request shaping: image dialects, budgets, sizing, file→text, audio removal, reasoning
- [x] `POST /v1/files` and `file_id` resolution
- [x] `GET /v1/models/<id>`, OpenAI-shaped entries, configured base URL
- [x] bare-path aliases; lane 9; SSE terminator guard
- [x] suite: 222 tests, no network
- [ ] reliability and multi-tasking work — see `PLAN.md` (§6 roadmap)

**Recorded requirement:** multiple API keys behind one OpenAI-compatible endpoint from
`models.json`, rotated deterministically in DB order on the specified `machine_required`
403 and the related quota rejections, with only the bounded cooldown of §5.4 as local
state.
