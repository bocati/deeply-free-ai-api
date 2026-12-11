# PLAN.md — Reliability, multi-tasking and long-run productivity

**Status:** proposal. Nothing in this document is implemented yet.
**Date:** 2026-12-09.
**Scope:** the API backend (`src/`) and how it talks to DeepAI. The dashboard is only
mentioned where it shares a code path with the proxy.
**Companion:** `AGENTS.md` records what the system *is*. This file records what it
*should become*, with the evidence for each claim.

---

## 0. How this plan was made

1. Read every Python module under `src/` (~6 000 lines), the six test modules, `README.md`
   and `AGENTS.md`.
2. Ran the suite: `python -m unittest discover -s tests` → **151 tests, OK, 3.3 s**.
3. Inspected the DeepAI Code desktop app bundle
   (`C:/Users/turncoat/AppData/Local/Programs/deepai-code-desktop/resources/server.asar`)
   for its own transport policy: retry classes, timeouts, admission control.
4. Checked the installed Waitress 3.x source for its real limits.

No live upstream calls and no load test were run for this document. Any number marked
*(recorded)* comes from earlier measurement in `AGENTS.md`; measurements that this plan
asks for are listed in §7.

---

## 1. Targets

Reliability and multi-tasking need numbers, or they stay opinions. These are the targets
this plan is written against. They are checked by the harness in §7.

| # | Target | Today |
| --- | --- | --- |
| T1 | 32 concurrent streaming turns on a 16-key pool complete without a synthetic 5xx from the proxy | untested; 16 threads is a hard ceiling (`main.py:144`) |
| T2 | One metered upstream call per key at a time, in every load case | not enforced: parallel turns hit key 1 together |
| T3 | Proxy-added latency on a text turn: p95 ≤ 25 ms | DB read per turn + shaping, not measured |
| T4 | `/v1/models` p95 ≤ 50 ms warm, never > 2 s, one upstream fetch at a time, last good catalogue served on failure | tries only key 1; no stale fallback; concurrent refreshes stampede |
| T5 | 72 h soak: RSS ±20 %, stable thread count, no fd growth, bounded log | no rotation, no soak has been run |
| T6 | A single transient connect failure does not fail a turn | returns 502 at once (`upstream.py:472`) |
| T7 | Dashboard answers ≤ 100 ms while 16 streams run | untested; shares the 16 threads |

---

## 2. Where a turn spends time and threads

```
Flask/Waitress thread  ──1 per in-flight turn (also during the whole stream)──┐
  ├─ list_enabled_keys_in_order()      DB query, shared libsql client        │ F1
  ├─ normalize_chat_request()          3–5 ms text, 70–250 ms image resize   │ ok
  ├─ _order_keys_for_vision()          0 ms when a verdict exists            │ ok
  └─ rotation loop                                                            │
       ├─ key attempt (shared httpx client, keep-alive)                       │ ok
       ├─ 409 session_busy → next key → whole pass → sleep → pass again       │ F4
       └─ 200 → generator relay (holds the thread until the last byte)        │ F3
```

The proxy's own overhead is already small (*(recorded)* §14.1 of `AGENTS.md`). The problem
is not per-turn speed; it is **how many turns can be in flight, and what happens when one
of them misbehaves**. That is where this plan spends its effort.

---

## 3. Findings

Each finding has: severity, evidence, why it matters in daily use, the fix, and the test
that proves the fix.

Severity: **H** = users feel it; **M** = degrades under load or over days; **L** = hygiene.

### F1 — One libsql client is shared by every thread, with no lock — **H**

**Evidence.** `src/db/turso.py:54` `execute()` calls `self.client.execute(...)` on a single
`ClientSync`. `create_app()` builds one `TursoDB` (`main.py:49`) and every Waitress thread
uses it (`routes/proxy.py`, `routes/dashboard.py`, `src/proxy/upstream.py:383`).
`libsql-client`'s sync client is not documented as thread-safe.

**Why it matters.** Under concurrent turns this is an unexplained-500 generator:
"database is locked", deserialisation errors, or a stuck internal mutex. It is also the
one bug that can corrupt the key store, which is the only data that cannot be recreated.

**Fix (pick one, in this order):**
1. Add `threading.RLock` around `execute()` and the few multi-statement methods
   (`compact_api_key_ids`, `wipe_api_keys`, `purge_deleted_data`). Queries here are
   sub-millisecond, so serialising costs nothing. Keep it in `TursoDB`, not in callers.
2. If profiling shows contention, move to one client per thread (`threading.local()`),
   opened lazily.

**Also add a key-list cache** so the proxy does not query the DB per turn: cache
`list_enabled_keys_in_order()` under a lock, invalidate on add/remove/toggle, and keep the
DB as the source of truth at startup. This removes the query from the hot path and makes
T3 reachable.

**Test.** `tests/test_db_threads.py`: 16 threads × 200 `list_enabled_keys_in_order()` +
`add_key` on a temp file database; assert no exception, row count correct. Plus an
existing-suite run.

---

### F2 — Rotation state is keyed by row id, and row ids are renumbered — **H**

**Evidence.** `TursoDB.compact_api_key_ids()` renumbers survivors to `1..N`
(`turso.py:130`) and runs on **every** single-key removal (`repository.py:78`). Meanwhile
`_QUOTA_SKIP_UNTIL: Dict[int, float]` is keyed by `record.id` (`upstream.py:64`), and the
dashboard's per-key vision tooltip maps by id (`dashboard.py:381`).

**Why it matters.** Remove key 3 and old key 4 becomes key 3 — inheriting key 3's quota
cooldown (up to 120 s). The vision verdict itself is stored by key digest and does not
move, but the awakening tooltip maps a pass snapshot by id, so it can show a verdict next
to the wrong row. That is silent, and it looks like "the proxy randomly skips a key". It is
also a class of bug that will grow with every future per-key state (in-flight counts, last
error, rate budget).

**Fix.** Key all process state by the key's digest, not the row id:
`sha256(api_key)` is already computed by `profiles.key_id()` and `session._entry_key()`.
Use `profiles.fingerprint(api_key)` (16 hex) as the map key. Keep the int id for URLs and
display only.

**Then stop renumbering.** Physical renumbering buys a cosmetic property (ids `1..N` in
the table) and costs primary-key updates, `VACUUM`, and a state-alignment hazard. Show a
computed row number in the dashboard instead. If contiguous ids must stay, do the
renumber only from an explicit admin action, never from a delete.

**Test.** Add to `tests/test_proxy_retries.py`: set a cooldown for key A, remove key B
(lower id), assert the cooldown still applies to A and not to the next key. Add a DB test
that ids survive a removal unchanged.

---

### F3 — No wall-clock deadline on a relayed turn — **M (H at scale)**

**Evidence.** `upstream.py:114` `httpx.Timeout(connect=10, read=300, write=30, pool=10)`.
`read` bounds the gap between chunks, not the turn. The generator in
`proxy_request()` relays until the upstream ends. There is no total budget.

**Comparison.** The desktop app bounds both: `DEEPAI_IDLE_TIMEOUT_MS = 480_000` (8 min
between bytes) and `DEEPAI_REQUEST_TIMEOUT_MS = 930_000` (15.5 min total), enforced while
the stream is read (`server.asar`, region `src/deepai/modelTransportPolicy.ts`).

**Why it matters.** A stream that trickles one SSE comment every few minutes holds a
Waitress thread and one upstream connection for as long as it wants. Sixteen of those and
the server accepts nothing else — the exact "it stopped responding after a long session"
report this plan exists to prevent.

**Fix.** Add `REQUEST_MAX_SECONDS` (default 900, `0` disables) and an
`UPSTREAM_IDLE_SECONDS` (default 300, matching today's `read`). In the relay, check the
deadline per chunk; on expiry, log once with the request id, send `data: [DONE]` (SSE) so
the client stops cleanly, and close the upstream response. Never retry after bytes were
sent.

**Test.** A scripted transport that yields two chunks then blocks: assert the generator
ends within the budget, the terminator is present, and the upstream response is closed.

---

### F4 — No admission control: parallel turns stampede one account — **H**

**Evidence.** `proxy_request()` starts every turn immediately, and each turn walks keys
from `id ASC`. With 8 parallel agent turns, all 8 hit key 1 at the same moment. The
upstream answers `409 session_busy` or `theos_insufficient`; the proxy then walks the rest
of the pool, sleeps `Retry-After`, and walks again for up to 120 s. One account sees 8
concurrent metered requests it never agreed to serve.

**Comparison.** The desktop app serialises *all* metered model calls through one slot
(`holdSlot()` in `server.asar`, region `src/deepai/localTransport.ts`): a request waits for
the previous one to finish, the UI shows "waiting", and the wait is abortable. One
in-flight call per client is their answer to the same problem.

**Why it matters.** This is the core multi-tasking defect. It wastes round trips, burns
the capacity budget on rejections, and turns a burst of agent tool calls into a quota
storm. It also makes `403` vs `409` statistics meaningless.

**Fix — a per-key admission gate, not a global queue.**
- Each enabled key gets one slot. A turn may only send while it holds the slot for that
  key; the slot is released in the relay's `finally`.
- Walk keys in `id ASC` as today. For each key, `try_acquire()` without blocking. If it
  is taken, move to the next key — order is still deterministic, the key is simply busy.
- If **every** key is busy, wait on a condition for the smallest remaining budget
  (`ADMISSION_WAIT_SECONDS`, default 30). If nothing frees up, answer `503`
  `all_keys_busy` with `Retry-After: 2`. That is honest and cheap; the client retries.
- Add a global cap (`MAX_UPSTREAM_INFLIGHT`, default `min(keys, 16)`) so a larger thread
  pool cannot open one upstream call per thread.
- Keep the existing bounded quota cooldown and the capacity wait; the gate sits in front
  of them and makes both far less frequent.

This preserves the project rule "deterministic `id ASC`, no health scoring": a busy key is
not unhealthy, it is busy, and it keeps its position.

**Test.** `tests/test_admission.py`: two turns on a one-key pool; the second must not send
until the first releases; with two keys, the second turn must use key 2 instead of
waiting; a fully busy pool returns `503 all_keys_busy` with `Retry-After` within the
budget; the slot is released when a stream is aborted.

---

### F5 — `/v1/models` never tries a second key — **H**

**Evidence.** `_fetch_upstream_models()` (`routes/proxy.py:89`) loops `for record in keys`,
but **every** branch inside the loop returns: a transport exception returns 502 (`:109`),
an HTTP error returns its body (`:131`), an unparsable JSON answer returns 502 (`:117`),
a non-JSON body returns 502 (`:122`), and a successful parse returns the catalogue. The trailing
`return None, {"No API keys could fetch models" …}` at line 139 is therefore unreachable,
and key 2 is never asked. Two further problems sit on the same path:
`_get_models_payload` (`:145`) reads the cache under `_MODELS_LOCK` and **releases it**
before fetching, so concurrent callers each start their own fetch; the fetch itself
creates a new `httpx.Client` and uses `read=15 s` per key.

**Why it matters.** Many clients call `/v1/models` before their first chat. If key 1 is
quota-refused — which happens hourly on this pool — the client sees `403` and refuses to
start, while 15 other keys could serve the same catalogue. This is the cheapest reliability
win in the codebase: the pool already exists, the loop merely never uses it. The stampede
is the second half: ten clients at once = ten upstream fetches, each with a fresh TLS
handshake, and a thread tied up for up to 15 s.

**Fix.**
1. **Advance the pool.** On a non-2xx or a parse failure, keep that error and `continue` to
   the next key; return the last error only when every key (or the first
   `MODELS_FETCH_KEY_ATTEMPTS`, default 3) has failed. That makes line 139 reachable and
   makes the endpoint as resilient as the chat path. Roughly six lines.
2. **Single flight:** one fetch at a time. A caller that finds a fetch running gets the
   last good catalogue, or waits on an `Event` for at most 2 s.
3. **Stale-while-revalidate:** store the last good payload with its timestamp. On a failed
   refresh, serve the stale payload and log once. A model list one hour old is better than
   a 502.
4. Use the shared keep-alive client, and cache the *normalised* payload rather than the raw
   upstream body.

**Test.** Four keys; key 1 answers `403 theos_insufficient`, key 2 answers 200 → the
response is 200 and exactly two calls were made. All four fail → the last upstream error,
not a synthetic one. Two concurrent calls → one upstream fetch.

---

### F6 — A transient connect failure fails the turn — **M**

**Evidence.** `upstream.py:472` catches `httpx.RequestError` and returns `502
upstream_request_error` immediately. Only `RemoteProtocolError` gets one extra attempt, on
a private client.

**Comparison.** The app retries **3 times with 1/2/4 s backoff**, and only when the
connection was never established (`NEVER_CONNECTED = {ECONNREFUSED, ENOTFOUND, EAI_AGAIN,
EHOSTUNREACH, ENETUNREACH}`). That rule is the safe one: retry only when no request bytes
could have been processed, so a retry cannot double-bill.

**Fix.** Mirror it: classify `httpx.ConnectError`, `ConnectTimeout`, and
`RemoteProtocolError` as retryable-before-send; retry the same key up to 2 times with
`0.5 s, 1.5 s`; then move to the next key once; then return 502. Never retry `ReadTimeout`
or `WriteError` after bytes were sent. Keep the existing stale-pooled-socket retry.

**Test.** Scripted transport raising `ConnectError` twice then answering 200 → one turn
succeeds, three attempts. Raising it always → 502 after the bound, no key swap storm.

---

### F7 — The check-in chain can fork — **M**

**Evidence.** `session.nonce_for()` reads the cached nonce under `_LOCK`, releases it, and
calls `_check_in()`. Two image turns for the same key at the same moment both see "no
nonce" and both POST `/theos`.

**Why it matters.** Two nonces from one chain means the lane sees a branch. A refused
branch costs the image path: the model gets the 3-token placeholder and answers "I cannot
see the image". Silent quality loss, no error.

**Fix.** A per-key check-in lock (`_CHECKIN_LOCKS[key]`) so only one call runs; the second
waiter re-reads the cache and uses the fresh nonce. Cheap, local, no behaviour change.

**Test.** Two threads call `proof_for` concurrently against a fake transport that counts
`/theos`; assert exactly one check-in and two valid tags.

---

### F8 — `data/key_sessions.json` is written non-atomically, and its lock is unused — **M**

**Evidence.** `session.py:364` `_save_store()` writes the file in place with
`write_text`. `_SAVE_LOCK` is created at line 72 and never acquired. `profiles.py` already
does the right thing (`tmp` + `os.replace` under an `RLock`).

**Why it matters.** A crash, a full disk, or two concurrent writes can leave truncated
JSON. `_load_store()` then silently starts from `{}` — every vision verdict is lost, and
the pool re-probes. Over months of use this is not a rare event.

**Fix.** Copy the `profiles.py` pattern: lock, serialise, write `name.tmp-<pid>`,
`os.replace`. Same for anything else under `data/` that is not SQLite.

**Test.** Write from 8 threads while reading; assert the file always parses and contains
all keys.

---

### F9 — Request bodies are read fully into memory, and chat has no cap — **M**

**Evidence.** `routes/files.py:39` calls `upload.read()` before the 64 MB check, and
`dashboard.py:240` does the same for the key-import file. Worse, the chat endpoint has **no
cap at all**: there is no `MAX_CONTENT_LENGTH` anywhere in `src/`, and
`upstream.py:390` calls `req.get_data(cache=True)`, which loads the whole body and then
holds a second copy while the normaliser rewrites it.

**Why it matters.** 64 MB × 8 concurrent uploads is half a gigabyte of resident memory on
a proxy that otherwise uses tens of megabytes. A single large JSON body on `/v1` costs two
copies and is not bounded by anything except the client's goodwill. On a small box that is
an OOM kill, and the key database lives in the same process. Separately, `data/files/` has
no retention: it only shrinks when someone calls `DELETE`, so a year of use is a disk that
fills up.

**Fix.**
1. Set `app.config["MAX_CONTENT_LENGTH"]` from `MAX_BODY_BYTES` (default 64 MiB, above
   `REQUEST_IMAGES_TOTAL_BYTES` plus base64 overhead) so Flask answers `413` before
   reading; for chunked bodies, read `request.stream` with a counter and abort at the cap.
2. Stream the multipart part to `data/files/<id>.bin.part` in 1 MB chunks with a running
   counter; unlink on overflow; `os.replace` when done; write the metadata sidecar last.
3. Add a retention sweep on the awakener timer: delete files older than
   `FILES_RETENTION_DAYS` (default 0 = keep) and enforce a total `FILES_MAX_BYTES`.

**Test.** A request with `Content-Length` over the cap returns `413` and allocates nothing;
a chunked body over the cap is cut; a 65 MB upload returns `413` and leaves no file; a
normal upload round-trips its bytes; the retention sweep deletes only old files.

---

### F10 — Nothing identifies or times a turn; the log is unbounded — **M**

**Evidence.** `main.py:101` `logging.basicConfig` to stderr, no handler rotation, no
request id, no duration. Per-turn lines name key ids but cannot be joined into "this turn".
`/health` returns a constant (`main.py:97`).

**Why it matters.** Long-run productivity means answering "why was that turn slow / which
key refused / did the pool recover" from the log in under a minute. Today the lines
interleave and cannot be grouped. A week of agent use is a multi-gigabyte log file.

**Fix.**
1. `REQUEST_ID` per turn (8 hex) added to every line of that turn, plus `model`, `stream`,
   `bytes`, and `elapsed_ms` at the end. Implement with a small `logging.Filter` that
   reads a `contextvars.ContextVar`, so call sites stay unchanged.
2. Optional rotating file handler: `LOG_FILE` + `LOG_MAX_BYTES` (5 MB) + `LOG_BACKUPS` (3),
   stdlib `RotatingFileHandler`, stderr kept.
3. `GET /admin/api/status`: pool size, per-key `{id, enabled, cooldown_s, vision,
   inflight, last_boot}`, models cache age, awakener state, DB `SELECT 1`, uptime,
   `thread` gauge. Never calls upstream. `/health` stays a constant string for probes.
4. Reword the misleading line "Skipping key … authoritative quota refresh": the cooldown
   is a bound, not an authority (`upstream.py:438`).

**Test.** Assert the status endpoint shape and that it performs no network I/O. Log
assertions: one turn produces one start and one end line sharing an id.

---

### F11 — Shutdown and deletion paths stall the database — **M/L**

**Evidence.** `main()` never calls `db.close()`; `TursoDB.close()` and its sidecar cleanup
are unreachable in normal running. `purge_deleted_data()` runs `PRAGMA secure_delete`,
`wal_checkpoint(TRUNCATE)` and `VACUUM` on **every** single-key removal
(`repository.py:79`).

**Why it matters.** `VACUUM` rebuilds the whole file and takes the write lock. Under a live
proxy that is a stall for every concurrent turn, for an operation that happens when you
edit the pool. And without `close()`, the `-wal` file keeps its content after shutdown.

**Fix.** Purge on *clear-all* and on explicit "purge now"; on single removal, just delete
(optionally set `secure_delete` once at startup). Call `db.close()` in `main()`'s `finally`.
Keep `wal_checkpoint(TRUNCATE)`.

**Test.** A removal during an active read does not raise; `close()` removes the sidecars.

---

### F12 — 403 and 429 are treated as the same thing — **M**

**Evidence.** `retry_policy.is_swappable_403` accepts `{402,403,429}` and matches generic
markers including `exceeded` and `balance`. The rotation then records a 30–120 s cooldown
from the error body.

**Why it matters.** `429 rate_limit_exceeded` is a *rate* limit: it names a short delay in
`Retry-After` and says nothing about the balance. Parking that key for two minutes hides a
key that would serve the next request. Conversely, a `403` with `Retry-After` is ignored
today.

**Fix.** Split the classifier into `quota` (402/403 with quota markers) and `rate` (429).
Rotate for both, but derive the cooldown from `Retry-After` when present, then the quota
timestamp, then the bounded default. Log the class (`quota` / `rate`) explicitly. The
desktop app's own expected-refusal list separates `theos_exhausted`, `theos_insufficient`
and `rate_limit_exceeded` the same way.

**Test.** A `429` with `Retry-After: 1` rests the key ~1 s, not 30 s; a `403
theos_insufficient` keeps today's bound.

---

### F13 — Per-key caches are never pruned — **L**

**Evidence.** `_VISION_CACHE`, `_PROBE_RETRY_AT` (`vision.py`), `_SESSIONS`
(`session.py`), `_QUOTA_SKIP_UNTIL` are keyed by raw key or id and never removed when a
key is deleted.

**Why it matters.** Small memory leak, and a re-added key inherits a stale verdict. With
the F2 digest keying this becomes easy to fix in one place.

**Fix.** A single `forget_key(fingerprint)` called from the remove and clear routes; it
clears rotation state, session, vision and caches.

**Test.** Remove a key, assert its entries are gone from every map.

---

### F14 — The attest helper is discovered on every image turn — **L**

**Evidence.** `attest.available()` is called per key in `proof_for()`; `find_helper()`
stats candidate paths and runs `shutil.which()` each time.

**Why it matters.** A few hundred microseconds per key per image turn, on the hot path,
for an answer that changes only when the app is installed. `machine_fingerprint()` is
already `lru_cache`d for the same reason.

**Fix.** Cache the resolved `Path` (or `None`) with a short TTL, cleared by `reset()`.

**Test.** Patch the filesystem probe with a counter; 10 image turns → 0 extra probes.

---

### F15 — Two sources of "where is `data/`", plus scratch files at the root — **L**

**Evidence.** `config.py` builds `Path.cwd()/data`; `deepai_headers.py`,
`profiles.py` and `session.py` use `Path("data")/...` directly. They agree only while the
working directory is the project root. `start.bat`/`start.sh` `cd` there, but a Windows
service or a task scheduler action need not. The repo root also holds
`clean_session.py` (a stale copy of `src/proxy/session.py`), `brute.py`, `probe*.py`,
`asarm2.py`, `attest_*.txt`, `*.pkl`, `text.bin`, `title.jpg`, plus an extracted
`_asar_js/` tree.

**Why it matters.** One wrong `cd` and the proxy starts with an empty pool while the real
database sits elsewhere — and `clean_session.py` will silently drift from the module it
copies, inviting edits in the wrong file.

**Fix.** One `DATA_DIR` in `config.py` (`ROOT/data`, overridable with `DATA_DIR`), passed
to every store. Keep `_asar_js/` and the probes out of the repo (move to `tools/` or
delete with the owner's consent), and delete `clean_session.py`.

**Test.** Start with `cwd=tmp`, assert the DB and sidecars land in `ROOT/data`.

---

## 4. The two designs worth writing out

### 4.1 Per-key admission

```python
# src/proxy/admission.py  (~70 lines, no new dependency)
class Admission:
    """One metered call per key, plus a global cap. Order decides who is asked first."""

    def __init__(self, max_inflight: int):
        self._guard = threading.Lock()
        self._free = threading.Condition(self._guard)
        self._keys: dict[str, threading.Lock] = {}
        self._inflight = 0
        self._max = max_inflight

    def hold(self, fingerprints, deadline):
        """Block until one listed key is free, take its slot, or return None."""
        with self._free:
            while True:
                if self._inflight < self._max:
                    for fp in fingerprints:            # id ASC: first free key wins
                        lock = self._keys.setdefault(fp, threading.Lock())
                        if lock.acquire(blocking=False):
                            self._inflight += 1
                            return _Release(self, lock)
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not self._free.wait(remaining):
                    return None


class _Release:
    def __init__(self, owner, lock):
        self._owner, self._lock = owner, lock

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._lock.release()
        with self._owner._guard:
            self._owner._inflight -= 1
            self._owner._free.notify_all()          # without this, waiters sleep to the deadline
```

Rules that keep it simple:

- One call, `hold(keys_in_id_order, deadline)`. It picks the first free key, so a busy key
  is skipped rather than reordered, and it never starts a second call on the same key.
- The slot is released in the **stream generator's** `finally`, exactly where the response
  is closed today — one place, no reference counting.
- No slot is held across the capacity `sleep()`: the turn releases, sleeps, then re-acquires
  on the next pass. Two turns may therefore wait for capacity at the same time; the
  upstream's `session_busy` is the admission point there, and each turn's 120 s budget
  bounds it.
- The global cap protects the upstream, it is not a queue: when it is hit, `hold` waits at
  most `ADMISSION_WAIT_SECONDS` (30), then the turn answers `503 all_keys_busy` +
  `Retry-After: 2`.

### 4.2 Single-flight models cache with a stale fallback

```python
def get(force=False):
    now = time.time()
    cached, at = _cache_snapshot()
    if not force and cached is not None and now - at < TTL:
        return cached, 200
    if not _flight.acquire(blocking=False):
        return (cached, 200) if cached is not None else (_warming(), 503)
    try:
        payload, status = fetch(attempts=3)
        if payload is not None:
            _cache_store(payload)
            return payload, 200
        if cached is not None:            # stale-while-revalidate
            return cached, 200
        return payload, status
    finally:
        _flight.release()
```

One upstream call at a time, one thread lost at most, and a model list that survives a bad
minute upstream.

---

## 5. What the desktop app does (evidence from `server.asar`)

The app is the reference client for this lane, and it already solved the concurrency and
retry problems this plan targets. Regions are listed so the claims can be re-checked
(bundle read 2026-12; this proxy reports app version 0.3.58 by default).

| Behaviour | Value / rule | Region |
| --- | --- | --- |
| Metered call admission | **one slot for all model calls**; waiters are queued, reported to the UI, abortable | `src/deepai/localTransport.ts` |
| Capacity `409 session_busy` | retry the **same** request, delay = `Retry-After` clamped to **1–30 s**, until aborted | `src/deepai/modelTransportPolicy.ts` |
| Connect retries | 3 retries, `1/2/4 s`, only for `NEVER_CONNECTED` codes | `src/deepai/localTransport.ts` |
| Idle timeout | 480 s between bytes, enforced while reading | `src/deepai/modelTransportPolicy.ts` |
| Total timeout | 930 s per model call | `src/deepai/modelTransportPolicy.ts` |
| Refusal codes it expects | `auth_required`, `check_in_refused`, `machine_required`, `social_login_required`, `email_unverified`, `machine_bound`, `network_bound`, `theos_exhausted`, `theos_insufficient`, `pro_required`, `rate_limit_exceeded` | `src/deepai/…` (`deepAIAccountRejectionCode`) |
| Instance id | random 16 bytes **per process** | `src/deepai/api.ts` |
| Mid-stream failure | 502 with a code, never a retry | `src/deepai/localTransport.ts` |
| Local shim | the app itself serves an OpenAI-compatible endpoint on `127.0.0.1` | `src/deepai/localTransport.ts` |

What to copy: the slot, the connect-retry classification, the two timeouts, and the
refusal taxonomy (including `theos_exhausted`, which the proxy's marker list does not name).

What **not** to copy: the unbounded `409` wait. Their loop runs until the user aborts; a
server needs a budget (we have one: `UPSTREAM_BUSY_MAX_WAIT_SECONDS`).

What differs and should stay different: their instance id is per process; ours is
persisted in `data/deepai_instance`. This is deliberate — a restart keeps one client
identity — but its effect on the lane has never been measured (§7).

---

## 6. Roadmap

Ordered so each phase is shippable on its own, with tests green after each.

### Phase 0 — safe fixes, no behaviour change (~2 h)
F8 (atomic writes), F7 (check-in lock), F14 (cache helper path), F13 (prune), F10.4
(log wording), F15 (`DATA_DIR`).

### Phase 1 — correctness under load (~1 day)
F5 (advance the pool, single flight, stale fallback) **first**, then F1 (DB lock + key
cache), F2 (fingerprint keys, stop renumbering), F11 (close + purge policy).

### Phase 2 — multi-tasking (~1–2 days)
F4 (admission), F3 (deadlines), F6 (connect retries), F12 (quota vs rate).

### Phase 3 — long-run operations (~1 day)
F10 (request id, durations, `/admin/api/status`, rotating log), F9 (body caps, streamed
uploads, file retention), plus the soak test in §7.

### Phase 4 — simplicity (~half day, only after 1–2)
Split `upstream.py` (660 lines) into `admission.py`, `relay.py` (stream + terminator +
deadline), `rotation.py` (the loop). Move behaviour verbatim; the tests must not change.
Delete `clean_session.py` and the root scratch files.

Acceptance for every phase: `python -m unittest discover -s tests` green, plus the new
tests named in each finding.

---

## 7. Measurements to run

1. **Baseline soak (before any change).** 2 000 streaming turns at concurrency 8 for one
   hour. Sample every 30 s: RSS, thread count, open handles, p50/p95 turn latency,
   `5xx` count, `409` count, per-key attempt counts. Windows: `Get-Process -Id <pid>` for
   `WorkingSet64` and `Threads`; `Get-NetTCPConnection` for sockets.
2. **Concurrency ladder.** 1, 4, 16, 32 parallel streams. Record time-to-first-byte,
   completion rate, and how many turns fail. Today's ceiling is 16 threads.
3. **Models stampede.** 20 parallel `GET /v1/models?refresh=1`. Count upstream requests
   (log line per fetch). Target: 1.
4. **Deadline test.** A fake upstream that sends one byte every 60 s for 30 min. Assert
   the turn ends at the budget and the worker returns.
5. **Instance id** (open question): persist vs per-process, same key, same body, image
   turn. Does the lane's vision verdict or the grant change? Not measured yet; `AGENTS.md`
   states persistence as a deliberate choice, not a proven win.
6. **Overhead:** time a text turn against a stub upstream, minus the direct call time, to
   confirm T3.

Store results next to this file (`docs/bench-<date>.md`) so the next change has a
baseline.

---

## 8. Deliberately rejected

- **Async rewrite (`uvicorn` + `httpx.AsyncClient`).** Bigger change than the problem, and
  it would invalidate the streaming and disconnect logic that is already measured and
  tested. The thread-per-stream model is fine once a stream is bounded (F3) and admission
  (F4) keeps the pool sane.
- **Racing a request across several keys in parallel.** Pays twice, double-charges the
  account that wins late, and breaks the "same request, one key at a time" property.
- **Health scoring / key ranking.** Forbidden by the project's core constraint, and it
  would not help: the failures are per request cost and capacity, not per key quality.
- **Redis / Celery / a task queue.** One process, one SQLite file, one upstream. A
  `threading` condition is enough and adds no dependency.
- **New dependencies.** `waitress`, `httpx`, `flask`, `libsql-client`, `dotenv` stay the
  whole list. Pillow remains optional.
- **Persisting request logs to SQLite.** Log files with rotation are enough for one
  operator, and the DB should stay a credential store.

---

## 9. Risks and open questions

1. **Behaviour change on `503 all_keys_busy`.** Today a burst queues inside the capacity
   wait; after F4 it may be answered immediately. Clients that retry with backoff (all
   OpenAI SDKs) handle this; a client that does not will surface an error. Ship it behind
   `ADMISSION_ENABLED` (default on) and measure first.
2. **Per-key serialisation reduces peak throughput for one account** from "N parallel,
   most rejected" to "1 at a time, none rejected". That is the intended trade: fewer
   round trips, no quota storm. It does not reduce throughput for a multi-account pool.
3. **Terms of service.** The desktop app's own bundle states (`src/deepai/laneProof.ts`)
   that DeepAI's Terms of Service §4 do not allow other applications to interact with the
   service or to work around its access limits, and that copying its headers or helper is
   not permitted. This proxy replays those headers and the helper. This plan makes that
   client more reliable; it does not make it sanctioned. Keep the bind on loopback, keep
   the README notice, and treat any exposure as the operator's decision.
4. **`VACUUM` removal (F11)** changes the "removed keys are unrecoverable" property for
   single deletions. Keep secure delete; if the wipe guarantee matters more than the
   stall, keep `VACUUM` but run it only when no turn is in flight (admission makes that
   observable).
5. **Waitress limits are not the bug, but they are the ceiling:** `threads=16`,
   `connection_limit=100`, `channel_timeout=120` s only closes *idle* channels, so a live
   stream is safe. Make `threads` configurable, and remember each thread holds up to
   `outbuf_overflow` (1 MB) when a client reads slowly.

---

## 10. File-by-file index

| File | Role | Findings |
| --- | --- | --- |
| `src/main.py` | app factory, Waitress entry, warm-up | F3 (deadline config), F10 (log/status), F11 (`db.close()`), F4 (threads) |
| `src/config.py` | settings, budgets | F15 (`DATA_DIR`), F3/F4 knobs |
| `src/db/turso.py` | libsql wrapper, purge, renumber | F1, F2, F11 |
| `src/keys/repository.py` | key CRUD | F2, F11 |
| `src/keys/profiles.py` | per-key device identity | reference pattern for F8 |
| `src/proxy/upstream.py` | rotation, relay, cooldown | F2, F3, F4, F6, F7, F10, F12 |
| `src/proxy/retry_policy.py` | classification | F12 |
| `src/proxy/session.py` | check-in, verdicts | F7, F8, F13 |
| `src/proxy/vision.py` | per-key vision probe | F13 |
| `src/proxy/attest.py` | proof helper | F14 |
| `src/proxy/awaken.py` | boot timer | F10 (status), soak |
| `src/routes/proxy.py` | `/v1/*`, models cache | F5 |
| `src/routes/files.py` | uploads | F9 |
| `src/routes/dashboard.py` | admin API | F1, F2, F9, F10 |
| `tests/` | 151 tests, no network | new tests named per finding |

