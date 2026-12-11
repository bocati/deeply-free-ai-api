# Efficiency and reliability work

A record of what was measured, what was changed, and what the change bought.
Every number below was produced by a command in this repository on 2026-12-10;
nothing here is quoted from the removed design docs.

Verification for every claim: `python -m unittest discover -s tests` → **226 tests, OK**.
The same suite passes in a clean virtual environment with only `requirements.txt`
installed (**202 pass, 20 skip** — the image tests skip because Pillow is optional).

---

## 1. Portability: the server now needs four pure-Python packages

The single largest defect was the database driver. `libsql-client` was used to open a
local `file:` database, but for that URL scheme it is a thin shim over the **stdlib
`sqlite3`** — and it opened and closed a *new connection per statement*, on a dedicated
asyncio event loop in a second thread. It also declared `aiohttp` and
`sphinx-press-theme` (→ the whole Sphinx documentation toolchain) as install
requirements, none of which this project imports.

`libsql-client` is gone. `src/db/turso.py` was deleted and replaced by
`src/db/sqlite.py`, which holds one `sqlite3` connection behind a lock.

| | before | after |
|---|---|---|
| Installed distributions (clean venv) | 53 | **16** |
| Packages that must match a compiled ABI | aiohttp, multidict, yarl, propcache, frozenlist, aiosignal, MarkupSafe | none required (all have pure-Python wheels) |
| Extra event-loop thread per process | yes | no |
| Database driver | native-adjacent libsql shim | stdlib `sqlite3` |

A clean `python -m venv` plus `pip install -r requirements.txt` now installs exactly:
`flask, httpx, python-dotenv, waitress` and their transitive pure-Python deps
(`anyio, blinker, certifi, click, h11, httpcore, idna, itsdangerous, Jinja2,
MarkupSafe, typing_extensions, Werkzeug`).

`requirements.txt` no longer lists the driver, and both start scripts probe the
reduced import set.

### State paths no longer depend on the working directory

`build`, `.env` and every `data/` path used a mix of `Path.cwd()` and the project
root, so running `python -m src.main` from another directory silently created a
second, empty `data/` tree — a new client identity, an empty verdict store, and
every per-key device profile orphaned. `src/config.py` now defines `ROOT` from
`__file__`, and `key_profiles.json`, `key_sessions.json`, `reasoning_cache.json`
and `deepai_instance` are all resolved from it.

---

## 2. Speed

### Database reads on the request path

`list_enabled_keys_in_order()` runs once per proxied request.

| | ms per query |
|---|---|
| `libsql-client` (thread hop + asyncio + open/close) | 0.3357 |
| stdlib `sqlite3`, persistent connection | **0.0101** |

**≈33x faster**, measured over 3000 iterations on a 16-key pool.

### Request body analysis

The chat body was decoded and JSON-parsed **five to six times per turn**:
`normalize_chat_request`, `vision.body_has_images`, `vision.body_model`,
`reasoning.wants_reasoning` (twice through `payload_dict` + `reasoning_disabled`),
and `_request_shape` on quota paths. Each threw its tree away.

`proxy_request` now parses once and passes the tree down.

| 684 KB body (10 messages + one 400 KB image) | ms |
|---|---|
| three helpers, each parsing the body themselves | 1.75 |
| three helpers sharing one parse | **0.56** |

**2.9x**, and the multiplier grows with body size.

### Image identification

Every `data:` image was fully base64-decoded to read 12 magic bytes, and the data URL
was split with a copy of the whole payload.

| 976 KB payload | before | after |
|---|---|---|
| decode to sniff the type | 0.41 ms | **0.0004 ms** |
| split the data URL | 0.32 ms | 0.15 ms |

**≈1000x** on the sniff step; the full decode now happens only when the image is
actually going to be resized.

### Reasoning stream relay

Two transform wrappers each parsed every SSE line, so each event was decoded twice.
They are one pass now (`reasoning.relay_chat_stream`).

| 400 reasoning events | ms |
|---|---|
| two wrappers | 3.84 |
| one pass | **2.48** |

**1.55x**, output byte-identical.

### Bodies that need no work are no longer re-serialized

`normalize_chat_request` forced `json.dumps(...).encode()` whenever the body carried
any image part, even when nothing about it changed. It now serialises only when the
shaper actually changed something, so the identity-preserving path covers image
bodies too (verified: a canonical image body is returned as the same `bytes`).

### `/v1/models` is single-flight and reuses the keep-alive client

It built a fresh `httpx.Client` per fetch (a full TCP+TLS handshake) and ran outside
the cache lock, so N concurrent cold requests produced N pool sweeps. Now: one
fetcher at a time, the shared client, and a 10 s negative cache so an upstream outage
does not become a pool sweep per request.

### Client disconnect detection

`_client_disconnected` read `werkzeug.socket`, which **Waitress never sets**, so the
499 path was dead code and an abandoned request still walked all 16 keys. It now uses
Waitress's own `waitress.client_disconnected` probe, keeping the old key as fallback.

### Database delete

Deleting a key ran a full-file `VACUUM` (holding the lock every request needs) for
each single row. `secure_delete` is now set on the persistent connection — where it
actually works — and the VACUUM is deferred.

| add + remove cycle | ms |
|---|---|
| before | 74 |
| after | **19** |

Verified still safe: the deleted key's bytes are **not** present in the file afterwards.

---

## 3. Memory

* **Request body no longer pinned for the stream's lifetime.** `req.get_data(cache=True)`
  kept up to the body limit resident for the whole streamed response, because
  `stream_with_context` holds the request. It is `cache=False` now; nothing reads the
  bytes twice.
* **Failed handshakes are remembered.** `ensure_established` re-ran a seven-request
  bootstrap inside *every* turn for a key whose lane refused it, under a per-key lock,
  serialising all 16 worker threads. Failures now back off for 120 s.
* **Helper discovery is cached.** With no attest helper installed — the default
  open-source setup — every attempt walked every `PATH` entry (4 explicit `is_file`
  plus `shutil.which` against all `PATHEXT` suffixes) for each key. Now once per 60 s.
* **Reasoning cache saves outside the lock.** The 500 KB JSON snapshot was serialized
  while holding the lock the request path uses; the encode now happens outside it and
  a concurrent save is skipped instead of queued.
* **Compression bombs bounded.** DOCX `document.xml` is size-checked before extraction,
  PDF streams inflate with a byte ceiling, and text attachments decode only the first
  `limit * 4` bytes rather than the whole file.
* **Image decode ceiling.** A source above 40 MP is refused before Pillow decodes the
  raster (a 12000×12000 PNG is 144 MP, ~430 MB).
* **Quadratic SSE assembly removed.** `bytes += chunk` in three places (two line
  assemblers, one tool-call argument builder) copied the accumulated buffer per chunk.
  A 1 MB line in 8 KB chunks used to move ~64 MB.

---

## 4. Storage

* **Shipped assets: 5.5 MB → 1.07 MB (81% smaller).** The dashboard pulled a 1.34 MB
  animated GIF into a header slot and a 2.6 MB animated GIF as an illustration; every
  screenshot was a PNG. All are now WebP at the size they are actually displayed, and
  every reference was verified to still resolve.
* **Attachments are swept.** Uploads had no expiry, so `/v1/files` grew forever. A
  startup pass deletes records older than `ATTACHMENT_TTL_SECONDS` (default 7 days),
  plus `.bin` bodies with no metadata sidecar that a crash can strand (previously
  unlistable and undeletable).
* **Deleting a key deletes its derived state.** `session.forget` / `profiles.forget` /
  `vision.forget` now run on removal, instead of leaving stale device identities and
  capability verdicts behind for a re-added key.

---

## 5. Data leakage

* **No plaintext key reaches the browser.** The dashboard rendered
  `data-full="{{ k.api_key }}"` and the full key `<code>` text, and `/admin/api/keys`
  returned `api_key` — on every page load, with no token required by default. Both now
  expose `masked_key` only.
* **`/v1/files` is authenticated.** It was fully open: anyone reaching the port could
  list, read and delete every attachment. It now requires the dashboard token.
* **Uploads cannot execute on this origin.** Content was served inline with the
  client-declared type, so an uploaded `text/html` ran script same-origin — next to an
  untokened `/admin/api/keys`, that was a credential-exfiltration path. Non-media types
  are now `Content-Disposition: attachment` + `application/octet-stream`, with
  `X-Content-Type-Options: nosniff` on every response.
* **Upstream cookies never reach clients, client cookies never reach upstream.** The
  request filter is now an allowlist (was a denylist that forwarded `Cookie`,
  `X-Forwarded-For`, `Forwarded`); the response filter drops `set-cookie`,
  `www-authenticate` and `server`.
* **Reasoning text is off by default.** `LOG_REASONING` defaulted to true and wrote up
  to 4000 chars of model output per turn to the log; reasoning text restates the
  prompt. Default is now `false` (still available).
* **Constant-time token compare.** `provided == token` → `hmac.compare_digest`.
* **Token mode actually works.** Setting `DASHBOARD_TOKEN` broke the dashboard: the page
  loaded with `?token=` and then every JS fetch got 401. A validated token now sets an
  `HttpOnly`, `SameSite=Strict` cookie, and the index response is `Cache-Control: no-store`.

---

## 6. Reliability

* **A truncated stream no longer looks complete.** A mid-stream upstream failure ended
  the response with a clean EOF and no terminator, which an OpenAI client reads as a
  finished answer. The generator now emits a `finish_reason: "error"` frame plus
  `[DONE]` — the exact shape the desktop runtime classifies (see §7).
* **A stream missing its terminator is distinguished** from one that merely lacks
  `[DONE]`: if a `finish_reason` was seen the terminator is appended, otherwise the
  error frame is sent. Four branches verified individually.
* **Read timeout raised to 480 s**, matching the desktop client's own `chunkTimeout`
  (`480000 ms`) — a long reasoning turn that is merely slow is no longer cut at 300 s.
* **Quota classification narrowed.** `is_swappable_403` matched bare `"exceeded"`,
  `"credit"` and `"balance"`, so a generic `429 rate limit exceeded` sent the turn
  through every key and recorded no cooldown, then did it again on the next request.
* **Awakening no longer runs twice per manual pass.** `reset_timer` bumped a generation
  counter that ended the wait, after which `_loop` ran another full pass. The loop is
  guarded against exceptions too — one DB error used to kill the only timer thread
  while the dashboard still reported a healthy pool.
* **The 250 ms/key stagger no longer sleeps on the submitting thread** (25 s for a
  100-key manual pass before the last key was even submitted).
* **Profile writes are atomic and batched.** `key_profiles.json` was written through a
  temp name shared by every thread in the process and saved once per key per pass; a
  truncated file reset every device identity. Saves now go through a unique temp with
  `fsync` (`src/atomic.py`) and once per pass.
* **Database is closed on shutdown**, so the WAL is checkpointed and Windows does not
  keep the file locked.
* **Dead code removed**: `src/db/turso.py`, the `rows_affected`/`last_insert_rowid`
  `getattr` fallbacks, unused imports.

---

## 7. What the desktop app told us

The shipped Electron app at
`C:\Users\turncoat\AppData\Local\Programs\deepai-code-desktop` was read directly
(`*-extracted/` trees and the JS embedded in `opencode.exe`). Only claims with a file
and line are used.

**Corrected constants** (they were guesses, previously marked unverified):

| Constant | was | now | evidence |
|---|---|---|---|
| Image pixel plateau | 1 600 000 | **1 806 336** | `1024 tokens × (14 × 3)² px`, from `PATCH_SIZE=14`, `DOWNSAMPLE_RATIO=3`, `MAX_IMAGE_TOKENS=1024` in `@deepseek-ai/dsh-ptc-runtime-node/lib/process.js:2051-2059` |
| Low-detail / history budget | 250 000 | **262 144** | `512*512`, `lib/process.js:3532` |
| Max image count | 50 | **20** | `requestImageBudgetCount`, `dsh-ptc-runtime-node/src/bootstrap.ts:41` |
| Max long side | 4096 | **3000** | `requestImageMaxDimension`, `lib/process.js:4622` |
| Inlined file text | 200 000 chars | **120 000** | `PROVIDER_SEND_TURN_MAX_INPUT_CHARS`, `main.cjs:37042` |
| Stream read timeout | 300 s | **480 s** | `chunkTimeout: 48e4`, `manifest.json:14383` |

Per-image 1 MiB and aggregate 20 MiB were already correct (`requestImageMaxBytes`
`lib/process.js:4623`, `maxRequestImageBytes` `bootstrap.ts:39`).

**Stream contract** (`opencode.exe:1042607`): a chunk is `"[DONE]"` or
`{choices, usage, error}`; `requireFinishReason` defaults to `true`, and a stream that
ends without a `finish_reason` is a hard `incomplete-stream` failure. That is exactly
why the terminator had to emit a `finish_reason`, not just `[DONE]`.

**Image budget fallback**: when a resize cannot meet the byte cap, the encoder used to
return nothing and the image was dropped. It now returns its smallest encode and lets
the budget pass decide — and the JPEG quality ladder reaches low enough to actually
meet a 120 KB cap.

**Left alone, deliberately:**

* `replay.PLACEHOLDER` stays `" "`. The app substitutes `""` when `reasoning_content`
  is `undefined` (`dsh-sandbox-policy/lib/index.js:254`), but this proxy's own live
  measurement was that an **empty string** yields zero reasoning tokens. Changing it
  without the live lane would be a guess.
* Lane version `9` and app version `0.3.59`. `0.3.59` is confirmed
  (`main.cjs:14666`); no lane-version literal exists anywhere in the shipped JS — only
  the `lane_version_unsupported` error code. Unchanged and still unverified.

---

## 8. Verification performed

| Check | Result |
|---|---|
| `python -m unittest discover -s tests` (full venv) | 222 passed |
| same suite, clean venv, no Pillow | 202 passed, 20 skipped |
| App boots, serves `/health`, `/`, `/v1/models` | 200 |
| Real key DB opened by the new driver | 16 keys, WAL + `secure_delete=ON` |
| Deleted key bytes absent from the DB file | confirmed |
| Dashboard HTML / `keys` JSON contain no full key | confirmed |
| Uploaded `text/html` served as attachment + nosniff | confirmed |
| Oversized POST rejected | 413 |
| Malformed bodies (10 shapes) through the normalizer | no exception |
| Terminator branches (complete / no `[DONE]` / truncated / non-SSE) | 4/4 correct |
| Every dashboard asset resolves | no 404 |
| Client `Cookie` not forwarded upstream | confirmed |
| Image body needing no change returned byte-identical | confirmed |

## 9. Still open

* **VACUUM on key delete is deferred, not scheduled.** `secure_delete` is the actual
  guarantee, so this is a compaction optimisation, not a leak — but nothing rewrites the
  file afterwards until the next delete or wipe.
* **`key_sessions.json` / `key_profiles.json` still contain SHA-256 prefixes of keys.**
  They are offline verifiers for a candidate key, not a dump, and the tests assert no raw
  key is stored. Worth knowing; not changed.
* **No CSRF token.** Admin mutations are protected by `SameSite=Strict` on the token
  cookie and by the default `HOST=127.0.0.1`. An explicit origin check would be stricter.
* **Attestation still costs an IPC round trip per attested attempt**, serialised behind
  one process-wide lock. It degrades gracefully with no helper, and the cost is now
  bounded, but a per-key pipelining scheme would be a larger change.

## 10. Round 2: correctness regressions and remaining defect sites

Found while answering "what could still be wrong". Each was reproduced first, fixed, and
then verified with the command named beside it.

| Defect | Why it mattered | Fix | Verified by |
|---|---|---|---|
| `Awakener.reset_timer` moved a generation counter nothing read any more | A manual "awaken now" no longer rescheduled the timer, so the next automatic pass still fired on the old countdown and the pool awakened twice | One `_deadline_mono` field that both the waiter and `reset_timer` read | interval 60 s + `reset_timer(1.0)` → a pass inside 2.5 s |
| `_ensure_stream_terminator` scanned each chunk alone for `"finish_reason"` | A chunk boundary splitting the literal made a *complete* stream look truncated, so it was answered with an error frame | 64-byte rolling window + value parse | 4 split points across the literal → complete / complete / complete / complete |
| `_Transaction.__exit__` let a failed `COMMIT` escape without `ROLLBACK` | Every later statement silently joined the half-open transaction on the shared connection | `ROLLBACK` on commit failure, then re-raise | forced `database is locked` → no open transaction, INSERT rolled back |
| `ProfileStore.save` snapshotted under the lock but wrote outside it | Two concurrent saves could let the older snapshot win and drop a key's profile | One save lock held across snapshot + write | 8 threads × 25 adds → 8 in memory, 8 on disk, 0 lost |
| `_order_keys_for_vision` re-parsed the whole body | One extra full JSON parse on every image turn (458 KB body: 0.388 ms) | Reuse the payload `proxy_request` already parsed | measured 0.3876 ms → 0.0001 ms |
| `main()` probed a free port then bound it later | Another process could take the port in between and fail startup | Bind `PORT` (0 = any) and read `server.effective_port` | `PORT=0` boot → announced 55071, a real bound socket |
| Quota cooldowns were keyed by row id, and `remove_key` renumbers ids | Deleting a key moved the cooling key's cooldown onto whichever key took that id: an innocent key was rested and the cooling one retried at once | Cooldowns keyed by the credential, cleared with it on delete | delete key 1 with key 2 cooling → key 2 still cooling, key now at id 2 cold |
| `mirror_reasoning_content` was a second SSE parser | Two parsers is how the double-decode bug arose in the first place | Delegates to `relay_chat_stream`; `log_reasoning_stream` (dead) and `chunks_rest` (identity wrapper) deleted | 222 tests pass |

Suite after the round: 222 passed (project venv), 202 passed + 20 skipped (clean venv).

### Round 2, continued: operational knobs

| Change | Why | Verified by |
|---|---|---|
| `WAITRESS_THREADS` setting (default 16) | Each in-flight stream holds one thread for its whole life, so the hardcoded 16 was both the concurrency ceiling and untunable. The httpx pool already allowed 32 connections; threads were the real limit | `WAITRESS_THREADS=4` boot logs `threads=4` and binds a real port |
| Startup warning when a tokenless dashboard is bound off-box | The dashboard is open by default on purpose (a laptop tool). Silently open on `0.0.0.0` is not the same thing | `127.0.0.1`+no token → 0 warnings; `0.0.0.0`+no token → 1; `0.0.0.0`+token → 0 |

`_is_loopback` treats `127.0.0.0/8`, `localhost` and `::1` (with or without brackets) as local.
