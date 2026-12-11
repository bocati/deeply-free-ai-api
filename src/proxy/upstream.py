from __future__ import annotations

import json
import logging
import select
import socket
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Dict, Iterator, Optional, Tuple

import httpx
from flask import Request, Response, stream_with_context

from src.config import PRODUCT_NAME, Settings
from src.keys.repository import KeyRepository
from src.proxy.deepai_headers import build_upstream_headers
from src.proxy import replay, session, vision
from src.proxy.normalize import normalize_chat_request
from src.proxy.reasoning import (
    relay_chat_stream,
    order_for_reasoning,
    wants_reasoning,
)
from src.proxy.retry_policy import (
    RETRY_AFTER_DEFAULT_SECONDS,
    SESSION_BUSY_STATUS,
    build_exhausted_keys_error,
    build_no_keys_error,
    is_capacity_busy,
    is_swappable_403,
    openai_error_body,
    quota_refresh_at_epoch,
    retry_after_seconds,
    upstream_error_summary,
)

log = logging.getLogger(__name__)

# Models already warned about a missing effort field, so the log says it once.
_MISSING_EFFORT_WARNED: set[str] = set()
_MISSING_EFFORT_LOCK = threading.Lock()


def _warn_missing_reasoning_effort(model: str) -> None:
    name = model.replace("deepai/", "", 1)
    with _MISSING_EFFORT_LOCK:
        if name in _MISSING_EFFORT_WARNED:
            return
        _MISSING_EFFORT_WARNED.add(name)
    log.info(
        "Model %s is a reasoning model but the request carries no reasoning_effort "
        "(or reasoning/thinking); the lane will not reason. The harness must set the "
        "level; the proxy does not add it.",
        name,
    )


HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}

_QUOTA_SKIP_LOCK = threading.Lock()

# A refresh timestamp in a quota error is not proof that a key must sit out until
# then. `theos_insufficient` is per request (the turn costs more than that key's
# balance), and the timestamp it names can even already be in the past while
# `/theos` still reports a positive balance — so a key parked on it for a whole day
# is a key that still had Theos to serve cheaper requests. Cooldowns are therefore
# clamped: a key is never out of rotation for longer than this.
QUOTA_SKIP_MAX_SECONDS = 120.0

# The error named a refresh time that has already passed, yet the key still refused
# the request. Rest it briefly instead of probing it again on the next request of a
# burst (without a cooldown the stale timestamp records no skip at all).
QUOTA_SKIP_STALE_SECONDS = 30.0

# api_key -> unix epoch seconds until which that credential is on a quota cooldown.
# Keyed by the credential, not the row id: `remove_key` renumbers ids to keep them
# contiguous, so an id-keyed map would move an innocent key's cooldown onto another
# key (and let the cooling key retry immediately). Populated only from upstream error
# bodies, never heuristic.
_QUOTA_SKIP_UNTIL: Dict[str, float] = {}


def clear_quota_skip_cache() -> None:
    """Clear in-memory quota skip hints (used by tests and process restarts)."""
    with _QUOTA_SKIP_LOCK:
        _QUOTA_SKIP_UNTIL.clear()


def _key_skip_until(api_key: str) -> Optional[float]:
    with _QUOTA_SKIP_LOCK:
        until = _QUOTA_SKIP_UNTIL.get(api_key)
    if until is None:
        return None
    if until <= time.time():
        with _QUOTA_SKIP_LOCK:
            # Only clear if still the same expired value.
            if _QUOTA_SKIP_UNTIL.get(api_key) == until:
                _QUOTA_SKIP_UNTIL.pop(api_key, None)
        return None
    return until


def _set_key_skip_until(api_key: str, until_epoch: float) -> None:
    """Record a bounded quota cooldown for one key (never further out than the cap)."""
    now = time.time()
    if until_epoch <= now:
        return
    until_epoch = min(until_epoch, now + QUOTA_SKIP_MAX_SECONDS)
    with _QUOTA_SKIP_LOCK:
        prev = _QUOTA_SKIP_UNTIL.get(api_key)
        # Keep the later cooldown if we already have one.
        if prev is None or until_epoch > prev:
            _QUOTA_SKIP_UNTIL[api_key] = until_epoch


def _clear_key_skip(api_key: str) -> None:
    with _QUOTA_SKIP_LOCK:
        _QUOTA_SKIP_UNTIL.pop(api_key, None)

# Response body + headers + content type + status of the most recent upstream
# error, kept so it can be passed through unchanged.
BufferedError = Tuple[bytes, Dict[str, str], str, int]


# One keep-alive client for every proxied request: a fresh client per turn pays a full
# TCP+TLS handshake (~145 ms against this upstream) for nothing. httpx clients are
# thread-safe; pools of 16 keys and 16 waitress threads do not need more than this.
_SHARED_CLIENT: Optional[httpx.Client] = None
_CLIENT_LOCK = threading.Lock()
# `read` bounds the gap between streamed chunks. The desktop client aborts a turn only
# after 480 s without a chunk (its `chunkTimeout`), so a long reasoning turn that is
# merely slow must not be cut off at 300 s here.
UPSTREAM_TIMEOUT = httpx.Timeout(connect=10.0, read=480.0, write=30.0, pool=10.0)
# `keepalive_expiry` must outlive the gaps between agent turns (a model thinking for
# 20 s used to throw the socket away and pay the handshake again).
UPSTREAM_LIMITS = httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=25.0)


def _shared_client() -> httpx.Client:
    global _SHARED_CLIENT
    with _CLIENT_LOCK:
        if _SHARED_CLIENT is None:
            _SHARED_CLIENT = httpx.Client(
                timeout=UPSTREAM_TIMEOUT, limits=UPSTREAM_LIMITS, follow_redirects=False
            )
        return _SHARED_CLIENT


def close_shared_client() -> None:
    """Release the pooled connection (shutdown, tests)."""
    global _SHARED_CLIENT
    with _CLIENT_LOCK:
        client, _SHARED_CLIENT = _SHARED_CLIENT, None
    if client is not None:
        try:
            client.close()
        except Exception:
            pass


# Client headers the lane is allowed to see. Anything else (cookies, forwarded
# topology, tracing ids, the caller's own auth) stays on this side of the proxy.
FORWARDED_REQUEST_HEADERS = {
    "content-type",
    "accept",
    "accept-encoding",
    "accept-language",
    "user-agent",
}


def _filtered_request_headers(
    incoming: Dict[str, str], api_key: str, static_headers: Dict[str, str], lane: str = ""
) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    for k, v in incoming.items():
        lower = k.lower()
        if lower in FORWARDED_REQUEST_HEADERS or lower.startswith("openai-"):
            headers[k] = v
    # Apply configured static headers, this machine's Theos fingerprint, and the
    # rotated key (deterministic per attempt).
    if lane:
        headers.update(build_upstream_headers(static_headers, api_key, lane=lane))
    else:
        headers.update(build_upstream_headers(static_headers, api_key))
    return headers


# Response headers that describe the upstream session, not the answer.
_DROPPED_RESPONSE_HEADERS = HOP_BY_HOP | {
    "content-encoding",
    "set-cookie",
    "www-authenticate",
    "server",
}


def _response_headers(upstream_headers: httpx.Headers) -> Dict[str, str]:
    return {
        k: v for k, v in upstream_headers.items() if k.lower() not in _DROPPED_RESPONSE_HEADERS
    }


def _client_disconnected(req: Request) -> bool:
    """Best-effort client disconnect detection between upstream attempts.

    Only a clean EOF (peek returns b"") counts as a disconnect, so pipelined
    request bytes are never mistaken for one.
    """
    # Waitress (the only server this runs under) publishes its own probe; the Werkzeug
    # dev-server socket key below never exists there, so it is the fallback, not the
    # primary. An abandoned request otherwise walks the whole key pool.
    probe = req.environ.get("waitress.client_disconnected")
    if probe is not None:
        try:
            return bool(probe())
        except Exception:
            return False
    sock = req.environ.get("werkzeug.socket")
    if sock is None:
        return False
    try:
        readable, _, _ = select.select([sock], [], [], 0)
        if not readable:
            return False
        return sock.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return False


# When every pool key is cooling down, one pass probes them anyway so a cheaper
# request is not hidden by cooldowns. The same body retried in a tight loop (agent
# streams retry, a client reconnect) must not pay that sixteen-key sweep every time:
# at most one sweep per interval, and a differently shaped request sweeps at once.
FORCED_PROBE_INTERVAL_SECONDS = 15.0
_LAST_FORCED_PROBE: Tuple[str, float] = ("", 0.0)
_FORCED_PROBE_LOCK = threading.Lock()


def _forced_probe_due(shape: str) -> bool:
    last_shape, at = _LAST_FORCED_PROBE
    return last_shape != shape or (time.monotonic() - at) >= FORCED_PROBE_INTERVAL_SECONDS


def _mark_forced_probe(shape: str) -> None:
    global _LAST_FORCED_PROBE
    with _FORCED_PROBE_LOCK:
        _LAST_FORCED_PROBE = (shape, time.monotonic())


def reset_forced_probe_timer() -> None:
    """Forget the last sweep (tests, and after the pool changes)."""
    global _LAST_FORCED_PROBE
    with _FORCED_PROBE_LOCK:
        _LAST_FORCED_PROBE = ("", 0.0)


def _request_shape(body: bytes) -> str:
    """One-line, secret-free summary of the request, for quota diagnostics.

    A quota refusal is charged against the key's balance for the *whole* prompt, so
    when every key refuses, the request's size is the explanation. Logging it (never
    the content) makes "all keys look empty" answerable from the log alone.
    """
    try:
        payload = json.loads(body.decode("utf-8", errors="replace") or "{}")
    except Exception:
        return f"unparsed body ({len(body)} bytes)"
    if not isinstance(payload, dict):
        return f"non-object body ({len(body)} bytes)"

    messages = payload.get("messages")
    chars = 0
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if isinstance(content, str):
                chars += len(content)
            elif content is not None:
                chars += len(json.dumps(content, ensure_ascii=False))
            for extra in ("tool_calls", "reasoning", "reasoning_content"):
                if message.get(extra) is not None:
                    chars += len(json.dumps(message[extra], ensure_ascii=False))

    parts = [
        f"model={payload.get('model')!r}",
        f"messages={len(messages) if isinstance(messages, list) else 0}",
        f"~prompt_tokens={chars // 4}",
    ]
    for field in ("max_tokens", "max_completion_tokens"):
        if field in payload:
            parts.append(f"{field}={payload[field]}")
    if payload.get("stream"):
        parts.append("stream=true")
    if isinstance(payload.get("tools"), list):
        parts.append(f"tools={len(payload['tools'])}")
    return " ".join(parts)


def _upstream_url(base_url: str, subpath: str, query: str) -> str:
    """Build the upstream URL without duplicating the provider's /v1 prefix."""
    path = "/" + (subpath or "").lstrip("/")
    base = base_url.rstrip("/")
    if path.startswith("/v1/") and not base.endswith("/v1"):
        upstream_path = path[3:]  # strip leading '/v1', keep '/chat/completions'
    else:
        upstream_path = path
    url = base + upstream_path
    if query:
        url += "?" + query
    return url


def _body_payload(body: bytes) -> Optional[dict]:
    """The shaped request body as a dict, or None when it is not a JSON object."""
    try:
        payload = json.loads(body.decode("utf-8", errors="replace") or "{}")
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def _is_chat_path(subpath: str) -> bool:
    return (subpath or "").rstrip("/").endswith("chat/completions")


def _prepare_body(
    settings: Settings,
    subpath: str,
    body: bytes,
    resolver=None,
) -> bytes:
    """Rewrite a chat body into the shapes the lane accepts (images, files, audio).

    Only the chat endpoint is normalised: `/responses` is a different message
    vocabulary (input_text/input_image) that the lane speaks natively and only
    serves a handful of models.
    """
    if not body or not _is_chat_path(subpath):
        return body
    try:
        rewritten, report = normalize_chat_request(body, settings, resolver=resolver)
    except Exception:  # never fail a request because shaping went wrong
        log.exception("Request normalisation failed; forwarding the client body unchanged")
        return body
    if rewritten is not body:
        log.info(
            "Normalised chat request (%s bytes -> %s bytes): %s",
            len(body),
            len(rewritten),
            report.summary(),
        )
    return rewritten


_FINISH_REASON_KEYS = frozenset({"stop", "length", "tool_calls", "content_filter", "error", "network_error"})


def _finish_reasons(window: bytes) -> list:
    """The values seen for `finish_reason` in a rolling byte window."""
    found = []
    marker = b'"finish_reason":'
    start = window.find(marker)
    while start >= 0:
        rest = window[start + len(marker):].strip()
        # `null` and an unfinished literal are not a completed answer.
        if rest.startswith(b"null"):
            pass
        elif rest.startswith(b'"'):
            end = rest.find(b'"', 1)
            if end > 1:
                found.append(rest[1:end].decode("ascii", "replace"))
        start = window.find(marker, start + 1)
    return found


def _ensure_stream_terminator(stream, content_type: str):
    """Pass chunks through, appending `data: [DONE]` if the upstream omitted it.

    OpenAI clients keep reading until the terminator, so a stream that ends without
    it looks like a dropped connection even though every token arrived.
    """
    if "text/event-stream" not in (content_type or "").lower():
        yield from stream
        return
    tail = b""
    # A rolling window, not the bare chunk: a boundary can split the literal.
    window = b""
    saw_finish = False
    for chunk in stream:
        tail = (tail + chunk)[-16:]
        if not saw_finish:
            window = (window + chunk)[-64:]
            if b'"finish_reason":null' not in window and _FINISH_REASON_KEYS.intersection(
                _finish_reasons(window)
            ):
                saw_finish = True
        yield chunk
    if b"[DONE]" in tail:
        return
    if saw_finish:
        # The answer really finished; it only lacked the terminator.
        yield b"\n\ndata: [DONE]\n\n"
        return
    # Nothing said the answer was complete. Appending a bare `[DONE]` here would tell
    # the client a truncated turn succeeded, and the desktop runtime additionally
    # treats a final chunk without `finish_reason` as `incomplete-stream`.
    yield (
        b'\n\ndata: {"choices":[{"index":0,"delta":{},'
        b'"finish_reason":"error"}],"error":{"message":"upstream stream ended early",'
        b'"type":"upstream_stream_error"}}\n\ndata: [DONE]\n\n'
    )


def _passthrough_error(buffered: BufferedError, status: Optional[int] = None) -> Response:
    body, headers, content_type, upstream_status = buffered
    body, wrapped = openai_error_body(body)
    if wrapped:
        # The body is now our JSON, not the upstream bytes.
        headers = {k: v for k, v in headers.items() if k.lower() != "content-type"}
        content_type = "application/json"
    return_status = status if status is not None else upstream_status
    if return_status != upstream_status:
        headers = dict(headers)
        headers["X-Upstream-Status"] = str(upstream_status)
    return Response(
        body,
        status=return_status,
        headers=headers,
        content_type=content_type,
    )


def _order_keys_for_reasoning(settings: Settings, keys):
    """Put keys measured to publish reasoning text first, in database order.

    Reasoning text is account-bound upstream, so an ordinary key can serve the content
    while another key's account is the one the lane treats as the desktop app. The
    order is a stable partition: measured-capable, then unmeasured, then known
    incapable. All-incapable pools keep the database order.
    """

    def capability_of(record, probe: bool = False):
        # Never probe on the request path: the background scan classifies the pool,
        # and a turn that waited for a probe would stall on the first request.
        return session.reasoning_capability(settings, record.api_key, probe=False)

    ordered = order_for_reasoning(keys, capability_of)
    if [record.id for record in ordered] != [record.id for record in keys]:
        log.info(
            "Request asks for reasoning; trying reasoning-capable keys first (key order: %s)",
            ", ".join(str(record.id) for record in ordered),
        )
    return ordered


def _order_keys_for_vision(settings: Settings, keys, body: bytes, payload: Optional[dict] = None):
    """Put keys whose client session actually receives image pixels first.

    The lane encodes an image into the prompt only for some client sessions; the rest keep
    a three-token placeholder and the model answers that it cannot see anything. This is
    measured per key (two tiny probes, cached for the process) and only reorders when at
    least one key is known to see images, so text-only pools are unaffected.
    """
    model = vision.body_model(body, payload)
    if not model:
        return keys

    def capability_of(record, probe: bool = True):
        return vision.capability(
            settings.upstream.base_url,
            record.api_key,
            model,
            settings.upstream.static_headers,
            settings.lane_version,
            settings=settings,
            probe=probe,
        )

    ordered = vision.order_for_vision(keys, capability_of)
    if [record.id for record in ordered] != [record.id for record in keys]:
        log.info(
            "Request carries images; trying vision-capable keys first (key order: %s)",
            ", ".join(str(record.id) for record in ordered),
        )
    return ordered


def proxy_request(
    settings: Settings,
    repo: KeyRepository,
    req: Request,
    subpath: str,
    client_factory: Optional[Callable[[], httpx.Client]] = None,
    file_resolver: Optional[Callable] = None,
) -> Response:
    """Proxy an OpenAI-compatible request with deterministic key rotation.

    Retry policy (always the same client request payload, keys in DB order):
      * exact 403 machine_required / other credit-exhaustion errors -> next key
      * 409 session_busy (capacity rejection) -> next key, and once every key in a
        pass reported busy, wait out Retry-After and start a new pass until the
        configured wait budget is spent, then pass the upstream 409 through
      * any other response -> returned as-is
    """
    keys = repo.list_enabled_keys_in_order()
    if not keys:
        status, payload = build_no_keys_error()
        return Response(json.dumps(payload), status=status, mimetype="application/json")

    # Capture exact request for retries. Not cached on the Request: the streamed
    # response keeps that request alive for the whole answer, and the bytes are never
    # read again after this point (up to 20 MiB per in-flight turn otherwise).
    method = req.method
    body = _prepare_body(settings, subpath, req.get_data(cache=False), file_resolver)
    # Parse the shaped body exactly once: routing, model lookup and reasoning checks
    # all used to decode these same bytes again, each with its own full JSON tree.
    payload = _body_payload(body)
    has_images = vision.body_has_images(body, payload)
    if getattr(settings, "vision_key_routing", True) and has_images:
        keys = _order_keys_for_vision(settings, keys, body, payload)
    query = req.query_string.decode("utf-8", errors="replace")
    incoming_headers = {k: v for k, v in req.headers.items()}
    url = _upstream_url(settings.upstream.base_url, subpath, query)

    # A caller-supplied client (tests) is owned and closed here; the shared keep-alive
    # client lives for the process.
    owns_client = client_factory is not None
    client = client_factory() if client_factory else _shared_client()

    budget = float(getattr(settings, "upstream_busy_max_wait_seconds", 120.0) or 0.0)
    deadline = time.monotonic() + budget
    attempted = 0
    pass_no = 0
    # The desktop app signs every model call. The lane's attested path is where it
    # publishes reasoning text, so text chats use it too.
    attest_turn = _is_chat_path(subpath) or has_images
    chat_turn = _is_chat_path(subpath)
    # Reasoning text arrives only on the attested path, so a replay-model turn is
    # where its absence in the log is worth a line.
    model = (vision.body_model(body, payload) or "") if chat_turn else ""
    reasoning_model = bool(model) and model.replace("deepai/", "", 1) in settings.replay_reasoning_models
    # Only an explicit request makes the lane think: the same model with no effort
    # returned zero reasoning tokens in a live run. Route only turns that can produce
    # text, so the one capable account is not spent on turns that cannot.
    reasoning_turn = bool(chat_turn and wants_reasoning(body, payload))
    expect_reasoning = reasoning_model
    if reasoning_model and not reasoning_turn:
        # A silent no-op: the harness controls the effort, and without it the lane
        # does not think at all. Say so once per model instead of adding the field.
        _warn_missing_reasoning_effort(model)
    if reasoning_turn and getattr(settings, "reasoning_key_routing", True):
        keys = _order_keys_for_reasoning(settings, keys)
    last_busy: Optional[BufferedError] = None
    last_quota: Optional[BufferedError] = None
    stream_owns_client = False
    # Cooldowns are only allowed to hide keys while other keys are being tried. If a
    # whole pass would skip every key, the cooldowns are cleared once and the pool is
    # probed anyway: the next request may be a different, affordable one.
    forced_probe = False
    shape: Optional[str] = None
    # One digest per request: the proof signs it for every key in the pass.
    digest: Optional[str] = None

    try:
        while True:
            pass_no += 1
            saw_busy = False
            last_busy = None
            last_quota = None
            wait_seconds: Optional[float] = None
            # (row id for the log, credential for the lookups, cooldown end)
            skipped_refreshes: list[tuple[int, str, float]] = []
            attempted_this_pass = 0

            for key_pos, record in enumerate(keys, start=1):
                if _client_disconnected(req):
                    log.info("Client disconnected; stopping key attempts")
                    return Response("", status=499)

                skip_until = _key_skip_until(record.api_key)
                if skip_until is not None:
                    skipped_refreshes.append((record.id, record.api_key, skip_until))
                    log.info(
                        "Skipping key id=%s until %s (authoritative quota refresh; pass %s, key %s/%s)",
                        record.id,
                        datetime.fromtimestamp(skip_until, tz=timezone.utc).isoformat(),
                        pass_no,
                        key_pos,
                        len(keys),
                    )
                    continue

                attempted += 1
                attempted_this_pass += 1
                key_is_capable = False
                headers = _filtered_request_headers(
                    incoming_headers, record.api_key, settings.upstream.static_headers, settings.lane_version
                )
                proof_attached = False
                if attest_turn:
                    # The lane publishes reasoning text (and image pixels) only for a
                    # client it knows as the desktop app, and it learns that from the
                    # app's start-up handshake. Replay it once per key before signing.
                    key_is_capable = bool(
                        reasoning_turn
                        and session.reasoning_capability(settings, record.api_key, probe=False) is True
                    )
                    if (
                        key_is_capable
                        and getattr(settings, "reasoning_session_bootstrap", True)
                    ):
                        # Only a key already known to publish text needs the handshake;
                        # the background scan bootstraps the rest without stalling a turn.
                        session.ensure_established(settings, record.api_key)
                    # The tag signs (check-in nonce, sha256(body)) for this pool key.
                    # Images need it for pixels; text needs it for reasoning text.
                    if digest is None:
                        digest = session.body_digest(body)
                    proof = session.proof_for(settings, record.api_key, body, digest=digest)
                    if proof:
                        headers["X-DeepAI-Code-Proof"] = proof
                        proof_attached = True
                try:
                    upstream_req = client.build_request(method, url, headers=headers, content=body)
                    try:
                        upstream_resp = client.send(upstream_req, stream=True)
                    except httpx.RemoteProtocolError:
                        # The upstream closed an idle keep-alive socket before reading our
                        # request. Retry this attempt on a private connection instead of
                        # failing the turn; a pooled socket is an optimisation, never a
                        # correctness requirement.
                        log.info("Pooled upstream connection was stale; retrying on a fresh one")
                        if owns_client:
                            # A private client from an earlier retry: do not leak its pool.
                            try:
                                client.close()
                            except Exception:
                                pass
                        client = httpx.Client(timeout=UPSTREAM_TIMEOUT, follow_redirects=False)
                        owns_client = True
                        upstream_req = client.build_request(method, url, headers=headers, content=body)
                        upstream_resp = client.send(upstream_req, stream=True)
                except httpx.RequestError as e:
                    # Network/upstream-connect errors: do not swap keys, pass through safely
                    log.warning("Upstream request error (no key swap): %s", e)
                    payload = {
                        "error": {
                            "message": f"{PRODUCT_NAME}: upstream request failed: {type(e).__name__}",
                            "type": "upstream_request_error",
                            "code": "upstream_request_error",
                        }
                    }
                    return Response(json.dumps(payload), status=502, mimetype="application/json")

                status = upstream_resp.status_code
                resp_headers = _response_headers(upstream_resp.headers)
                content_type = upstream_resp.headers.get("content-type", "application/json")

                # Read error bodies to classify key rotation / capacity waits.
                # Successful responses are streamed below.
                if status >= 400:
                    err_body = upstream_resp.read()
                    upstream_resp.close()

                    if is_capacity_busy(status, err_body):
                        # Capacity rejection, not a failure: retry after a slot frees up.
                        saw_busy = True
                        last_busy = (err_body, resp_headers, content_type, status)
                        delay = retry_after_seconds(upstream_resp.headers)
                        wait_seconds = delay if wait_seconds is None else min(wait_seconds, delay)
                        log.info(
                            "Upstream capacity busy (status=%s session_busy) on key id=%s; "
                            "next key in order, wait hint %.2fs (pass %s, key %s/%s)",
                            status,
                            record.id,
                            delay,
                            pass_no,
                            key_pos,
                            len(keys),
                        )
                        continue  # deterministic: next key, same request

                    if is_swappable_403(status, err_body):
                        last_quota = (err_body, resp_headers, content_type, status)
                        refresh_at = quota_refresh_at_epoch(err_body)
                        if refresh_at is not None:
                            # A declared refresh still rests the key only for the bounded
                            # cooldown; a timestamp already in the past means the reset
                            # did not make this request affordable, so back off briefly
                            # rather than probing the key again on every request.
                            horizon = (
                                refresh_at
                                if refresh_at > time.time()
                                else time.time() + QUOTA_SKIP_STALE_SECONDS
                            )
                            _set_key_skip_until(record.api_key, horizon)
                        skip_until = _key_skip_until(record.api_key)
                        if shape is None:
                            shape = _request_shape(body)
                        log.info(
                            "Credits/quota error (status=%s, %s) on key id=%s; trying next key in order "
                            "(pass %s, key %s/%s)%s",
                            status,
                            upstream_error_summary(err_body),
                            record.id,
                            pass_no,
                            key_pos,
                            len(keys),
                            f" (key cooled down until {datetime.fromtimestamp(skip_until, tz=timezone.utc).isoformat()})"
                            if skip_until is not None
                            else "",
                        )
                        continue  # deterministic: next key, same request

                    # Any other error: no key swap. Keep the status and headers, but
                    # give the body the OpenAI error envelope when it lacks one.
                    return _passthrough_error((err_body, resp_headers, content_type, status))

                # Success: relay/stream to client. Keep client open until stream completes.
                _clear_key_skip(record.id)
                if reasoning_turn:
                    resp_headers["X-Reasoning-Capable"] = "yes" if key_is_capable else "no"
                    if not key_is_capable:
                        log.warning(
                            "Reasoning turn has no capable key left; serving with key id=%s "
                            "(the response will carry no reasoning text)",
                            record.id,
                        )
                if chat_turn:
                    log.info(
                        "Chat response accepted: model=%s key id=%s attested=%s content-type=%s",
                        model or "unknown",
                        record.id,
                        "yes" if proof_attached else "no",
                        content_type,
                    )

                remember_reasoning = (
                    lambda content, calls, text, name=model: replay.remember(
                        name, {"content": content, "tool_calls": calls}, text
                    )
                ) if reasoning_model else None

                def generate(
                    resp=upstream_resp, http_client=client, ct=content_type, owned=owns_client
                ) -> Iterator[bytes]:
                    try:
                        chunks = _ensure_stream_terminator(resp.iter_bytes(), ct)
                        if chat_turn:
                            # One pass over the stream: it logs the reasoning, records
                            # it for replay, and adds the OpenAI alias. Two wrappers
                            # used to parse every event twice.
                            chunks = relay_chat_stream(
                                chunks,
                                ct,
                                settings,
                                model=model,
                                expect=expect_reasoning,
                                on_reasoning=lambda key=record.api_key: session.set_reasoning_status(
                                    key, True
                                ),
                                on_complete=remember_reasoning,
                            )
                        for chunk in chunks:
                            yield chunk
                    except GeneratorExit:
                        log.info("Client disconnected during upstream stream")
                        raise
                    except (httpx.HTTPError, OSError) as e:
                        log.info("Upstream stream relay ended: %s", type(e).__name__)
                        # A dropped upstream must not look like a finished answer: an
                        # OpenAI client reads a clean EOF as a complete completion.
                        if "text/event-stream" in ct.lower():
                            # An OpenAI-compatible client treats a clean EOF as a
                            # finished answer, and the desktop runtime additionally
                            # fails any stream whose last chunk has no finish_reason
                            # ("OpenAI Chat stream ended without finish_reason").
                            # So: one empty delta carrying finish_reason "error", then
                            # the terminator. The client sees a real error, not silence.
                            yield (
                                b'data: {"choices":[{"index":0,"delta":{},'
                                b'"finish_reason":"error"}],"error":{'
                                b'"message":"upstream stream aborted",'
                                b'"type":"upstream_stream_error"}}\n\ndata: [DONE]\n\n'
                            )
                        return
                    finally:
                        try:
                            resp.close()
                        except Exception:
                            pass
                        if owned:
                            try:
                                http_client.close()
                            except Exception:
                                pass

                stream_owns_client = True
                return Response(
                    stream_with_context(generate()),
                    status=status,
                    headers=resp_headers,
                    content_type=content_type,
                    direct_passthrough=True,
                )
            # Every key in this pass was either skipped (known quota refresh)
            # or answered with a retryable error.
            if not saw_busy:
                if skipped_refreshes and attempted_this_pass == 0 and shape is None:
                    shape = _request_shape(body)
                if (
                    skipped_refreshes
                    and attempted_this_pass == 0
                    and not forced_probe
                    and _forced_probe_due(shape)
                ):
                    # Every key is cooling down, so this pass made no upstream call at
                    # all. Answering 503 here would hide the pool from a client whose
                    # next turn is cheaper (a compaction request, a smaller model, a
                    # new conversation), so clear the cooldowns once and probe instead.
                    forced_probe = True
                    _mark_forced_probe(shape)
                    for _skipped_id, skipped_key, _until in skipped_refreshes:
                        _clear_key_skip(skipped_key)
                    log.info(
                        "All %s enabled keys were cooling down; probing them anyway so this request "
                        "is not blocked by cooldowns (pass %s)",
                        len(keys),
                        pass_no,
                    )
                    continue
                # Only credit/quota rejections (and/or skipped keys): no capacity wait can fix that.
                break

            delay = wait_seconds if wait_seconds is not None else RETRY_AFTER_DEFAULT_SECONDS
            remaining = deadline - time.monotonic()
            if remaining <= 0 or delay > remaining:
                log.info(
                    "Upstream capacity busy on all %s keys; wait budget (%.1fs) exhausted, "
                    "returning OpenAI 429 (upstream 409)",
                    len(keys),
                    budget,
                )
                break

            log.info(
                "Upstream capacity busy on all %s keys; waiting %.2fs for a slot (%.1fs budget left)",
                len(keys),
                delay,
                remaining,
            )
            time.sleep(delay)

        if last_busy is not None:
            # Preserve the capacity body and Retry-After, but use OpenAI's retryable
            # status so standard SDKs classify it as a rate limit rather than a 409.
            return _passthrough_error(last_busy, status=429)

        if last_quota is not None:
            # Every key refused for credits/quota. Hand the upstream rejection
            # through untouched (theos_insufficient / machine_required, balance and
            # refresh time) instead of replacing it with a synthetic 503, so the
            # client can show the real reason and when quota returns.
            if shape is None:
                shape = _request_shape(body)
            log.info(
                "All %s enabled keys refused this request for quota; the turn is more expensive "
                "than any single key's balance, so no rotation can serve it (%s). "
                "Start a new conversation or lower the context to make it affordable.",
                len(keys),
                shape,
            )
            return _passthrough_error(last_quota, status=429)

        status, payload = build_exhausted_keys_error(attempted)
        return Response(json.dumps(payload), status=status, mimetype="application/json")
    finally:
        # The streamed-success path closes both the upstream response and a private
        # client when the generator finishes; closing here would cut it short. The
        # shared client is never closed per request.
        if not stream_owns_client and owns_client:
            try:
                client.close()
            except Exception:
                pass
