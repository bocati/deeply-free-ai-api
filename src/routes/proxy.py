from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Dict, Optional, Tuple

import httpx
from flask import Blueprint, Response, current_app, jsonify, request

from src.proxy.deepai_headers import build_upstream_headers
from src.proxy import upstream
from src.proxy.upstream import proxy_request

log = logging.getLogger(__name__)

proxy_bp = Blueprint("proxy", __name__)

# Dynamic models cache (updated from upstream when available)
_MODELS_LOCK = threading.Lock()
# One fetcher at a time; the rest wait for it rather than sweeping the whole pool too.
_MODELS_FETCH_LOCK = threading.Lock()
_MODELS_FETCH_WAIT_SECONDS = 20.0
# How long a failed models fetch is remembered before the pool is swept again.
_MODELS_ERROR_TTL_SECONDS = 10.0
_MODELS_CACHE: Dict[str, Any] = {
    "payload": None,     # upstream payload with minimal OpenAI-compat edits
    "fetched_at": 0.0,
    "source": None,
}
_MODELS_TTL_SECONDS = 30.0  # refresh window; upstream changes picked up quickly


def _openai_model_entry(model: Dict[str, Any], fallback_created: int) -> Dict[str, Any]:
    """Add the fields OpenAI clients read, keeping every upstream field.

    SDKs and UIs look for `object: "model"`, `created` and `owned_by`; the lane
    returns its catalogue instead (`reasoning`, `premier`, `theosPerRequest`, …),
    which is passed through untouched so pricing stays visible.
    """
    entry = dict(model)
    entry.setdefault("object", "model")
    if not isinstance(entry.get("created"), int):
        entry["created"] = fallback_created
    entry.setdefault("owned_by", "deepai")
    return entry


def _normalize_models_payload(raw: Any) -> Optional[Dict[str, Any]]:
    """Apply minimal OpenAI-compatible edits while preserving upstream fields."""
    fallback_created = int(time.time())

    def shape(models: list) -> list:
        return [
            _openai_model_entry(m, fallback_created) for m in models if isinstance(m, dict) and m.get("id")
        ]

    # OpenAI-style top-level list (rare) -> wrap, preserve nothing else possible
    if isinstance(raw, list):
        return {"object": "list", "data": shape(raw)}

    if not isinstance(raw, dict):
        return None

    out = dict(raw)

    # Prefer existing OpenAI-compatible data array
    if isinstance(out.get("data"), list):
        out["data"] = shape(out["data"])
        out.setdefault("object", "list")
        return out

    # Upstream/custom shape: {"models":[...], "default":...} -> add data alias, keep all fields
    if isinstance(out.get("models"), list):
        models = shape(out["models"])
        out["models"] = models
        out.setdefault("data", models)
        out.setdefault("object", "list")
        return out

    # Fallback: if dict has any list of model-like objects under common key, expose as data
    for key in ("items", "results"):
        if isinstance(out.get(key), list):
            models = shape(out[key])
            if models:
                out.setdefault("data", models)
                out.setdefault("object", "list")
                return out

    return None



def _fetch_upstream_models(settings, repo) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[int], Optional[str]]:
    # Models live beside the configured base URL, so honour an override (api2, a
    # local mirror, or a MODELS_JSON_PATH with another provider) instead of
    # pinning api.deepai.org.
    url = f"{settings.upstream.base_url.rstrip('/')}/models"
    keys = repo.list_enabled_keys_in_order()
    if not keys:
        return None, {"error": {"message": "No enabled API keys configured", "type": "no_keys", "code": "no_keys"}}, 503, None

    # The shared keep-alive client already exists for chat; a fresh client here paid a
    # full TCP+TLS handshake on every cold fetch.
    client = upstream._shared_client()
    if True:
        for record in keys:
            headers = build_upstream_headers(
                settings.upstream.static_headers, record.api_key, lane=settings.lane_version
            )
            headers.setdefault("Accept", "application/json")
            try:
                resp = client.get(url, headers=headers)
            except Exception as e:
                err = {"error": {"message": f"Upstream request failed: {type(e).__name__}", "type": "upstream_request_error", "code": "upstream_request_error"}}
                return None, err, 502, None
            try:
                if 200 <= resp.status_code < 300:
                    ct = (resp.headers.get("content-type") or "").lower()
                    if "json" in ct or resp.content[:1] in (b"{", b"["):
                        try:
                            raw = resp.json()
                        except Exception:
                            return None, {"error": {"message": "Invalid JSON from upstream models endpoint", "type": "upstream_error", "code": "invalid_json"}}, 502, url
                        norm = _normalize_models_payload(raw)
                        if norm is not None:
                            return norm, None, resp.status_code, url
                        return None, {"error": {"message": "Unrecognized models response schema", "type": "upstream_error", "code": "unrecognized_schema"}}, 502, url
                    return None, {"error": {"message": "Non-JSON response from upstream models endpoint", "type": "upstream_error", "code": "non_json"}}, 502, url

                # Try to pass through upstream JSON error body if present
                body_bytes = resp.content or b""
                try:
                    err_body = resp.json() if body_bytes else None
                except Exception:
                    err_body = None
                if isinstance(err_body, dict):
                    return None, err_body, resp.status_code, url
                msg = body_bytes.decode("utf-8", errors="replace").strip() or f"Upstream error {resp.status_code}"
                return None, {"error": {"message": msg, "type": "upstream_error", "code": f"http_{resp.status_code}"}}, resp.status_code, url
            finally:
                try:
                    resp.close()
                except Exception:
                    pass
    return None, {"error": {"message": "No API keys could fetch models", "type": "upstream_error", "code": "no_success"}}, 502, None





def _get_models_payload(settings, repo, force_refresh: bool = False) -> Tuple[Dict[str, Any], int]:
    now = time.time()
    with _MODELS_LOCK:
        cached = _MODELS_CACHE.get("payload")
        fetched_at = float(_MODELS_CACHE.get("fetched_at") or 0.0)
        fresh = cached is not None and (now - fetched_at) < _MODELS_TTL_SECONDS

    if not force_refresh and fresh and cached is not None:
        return cached, 200

    # A failed fetch is remembered briefly: an upstream outage must not turn every
    # request into another full pool sweep and another connect timeout.
    if not force_refresh:
        with _MODELS_LOCK:
            failed_at = float(_MODELS_CACHE.get("failed_at") or 0.0)
            error = _MODELS_CACHE.get("error")
            if error is not None and (now - failed_at) < _MODELS_ERROR_TTL_SECONDS:
                return error, 502

    # Only one request fetches at a time; the others wait and reuse its result.
    if not _MODELS_FETCH_LOCK.acquire(timeout=_MODELS_FETCH_WAIT_SECONDS):
        return (
            {"error": {"message": "Models are being refreshed", "type": "upstream_error", "code": "refresh_in_progress"}},
            503,
        )
    try:
        # Another thread may have filled the cache while this one waited.
        with _MODELS_LOCK:
            cached = _MODELS_CACHE.get("payload")
            fetched_at = float(_MODELS_CACHE.get("fetched_at") or 0.0)
            if not force_refresh and cached is not None and (time.time() - fetched_at) < _MODELS_TTL_SECONDS:
                return cached, 200
        fetched, err_body, status, _endpoint_url = _fetch_upstream_models(settings, repo)
        if fetched is not None:
            with _MODELS_LOCK:
                _MODELS_CACHE["payload"] = fetched
                _MODELS_CACHE["fetched_at"] = time.time()
                _MODELS_CACHE["source"] = "upstream"
            return fetched, 200
        # A failed fetch is remembered briefly, so an upstream outage does not turn
        # every request into another pool sweep and another 5 s connect timeout.
        with _MODELS_LOCK:
            _MODELS_CACHE["error"] = err_body
            _MODELS_CACHE["failed_at"] = time.time()
        return (err_body or {"error": {"message": "Failed to fetch models", "type": "upstream_error", "code": "fetch_failed"}}), (status or 502)
    finally:
        _MODELS_FETCH_LOCK.release()





@proxy_bp.route("/v1/models", methods=["GET"])
def list_models():
    settings = current_app.config["SETTINGS"]
    repo = current_app.config["KEY_REPO"]
    force = request.args.get("refresh") in {"1", "true", "yes"}
    payload, status = _get_models_payload(settings, repo, force_refresh=force)
    resp = jsonify(payload)
    resp.status_code = status
    # Encourage clients to revalidate/pick up changes promptly
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


@proxy_bp.route("/v1/models/<path:model_id>", methods=["GET"])
def get_model(model_id: str):
    """Single-model lookup, which several clients call before a chat request."""
    settings = current_app.config["SETTINGS"]
    repo = current_app.config["KEY_REPO"]
    payload, _status = _get_models_payload(settings, repo)
    wanted = (model_id or "").strip()
    for model in payload.get("data") or []:
        if isinstance(model, dict) and model.get("id") == wanted:
            return jsonify(model)
    return (
        jsonify(
            {
                "error": {
                    "message": f"The model '{wanted}' does not exist on this proxy.",
                    "type": "invalid_request_error",
                    "param": "model",
                    "code": "model_not_found",
                }
            }
        ),
        404,
    )


@proxy_bp.route("/v1/<path:subpath>", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
def proxy_v1(subpath: str):
    # Forward as /v1/<subpath>
    return _forward(f"v1/{subpath}")


# Some OpenAI SDKs append only the operation path to the configured base URL, so a
# base of `http://host:port` (no trailing `/v1`) requests `/chat/completions`.
# Serve the bare operation paths too instead of answering 404 to a valid client.
@proxy_bp.route("/chat/completions", methods=["GET", "POST"])
@proxy_bp.route("/completions", methods=["POST"])
@proxy_bp.route("/responses", methods=["GET", "POST"])
@proxy_bp.route("/embeddings", methods=["POST"])
def proxy_bare():
    return _forward(f"v1/{request.path.lstrip('/')}")


@proxy_bp.route("/models", methods=["GET"])
def list_models_bare():
    """`GET /models` for clients configured without the `/v1` suffix."""
    return list_models()


def _forward(subpath: str):
    settings = current_app.config["SETTINGS"]
    repo = current_app.config["KEY_REPO"]
    store = current_app.config.get("FILE_STORE")
    resolver = store.resolve if store is not None else None
    return proxy_request(settings, repo, request, subpath, file_resolver=resolver)
