from __future__ import annotations

import functools
import hmac
import json
import re
from typing import List

from flask import (
    Blueprint,
    Response,
    current_app,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)

from src.keys.repository import mask_key
from src.proxy import session as client_session
from src.proxy.awaken import format_seconds
from src.proxy.credits import fetch_key_theos_credits

dashboard_bp = Blueprint("dashboard", __name__)

# An imported key file is a text list; 4 MiB holds tens of thousands of keys.
MAX_IMPORT_BYTES = 4 * 1024 * 1024

# Remembers a validated `?token=` for the browser session. HttpOnly so a page script
# cannot read it, SameSite=Strict so another origin cannot drive the admin routes.
_TOKEN_COOKIE = "dashboard_token"


def _check_dashboard_auth() -> bool:
    settings = current_app.config.get("SETTINGS")
    token = getattr(settings, "dashboard_token", None)
    if not token:
        return True
    provided = (
        request.headers.get("X-Dashboard-Token")
        or request.args.get("token")
        # Set by a successful `?token=` load, so the dashboard's own fetches and
        # form posts keep working without putting the token in every URL.
        or request.cookies.get(_TOKEN_COOKIE)
    )
    if not provided and request.form:
        provided = request.form.get("dashboard_token")
    if not provided:
        return False
    return hmac.compare_digest(str(provided), str(token))


def require_dashboard_auth(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if not _check_dashboard_auth():
            return Response("Unauthorized (dashboard token required)", status=401, mimetype="text/plain")
        return view(*args, **kwargs)

    return wrapped


def _parse_keys_from_file_content(filename: str, raw: bytes) -> List[str]:
    """Parse API keys from uploaded file content.
    Supports JSON (list/object/string forms, plus lenient set-like fallback) and line-based text.
    """
    text = raw.decode("utf-8-sig", errors="replace").strip()
    if not text:
        return []

    name = (filename or "").lower()
    looks_json = name.endswith(".json") or text[:1] in '[{"'

    if looks_json:
        # Try strict JSON first
        try:
            obj = json.loads(text)
            keys = _extract_keys_from_json_obj(obj)
            if keys:
                return keys
        except Exception:
            pass
        # Lenient fallback for set-like JSON e.g. {"k1","k2"} -> ["k1","k2"]
        try:
            m = re.match(r"^\s*\{(.*)\}\s*$", text, flags=re.DOTALL)
            if m and ":" not in m.group(1):
                candidate = "[" + m.group(1) + "]"
                obj = json.loads(candidate)
                keys = _extract_keys_from_json_obj(obj)
                if keys:
                    return keys
        except Exception:
            pass
        # If JSON-ish but unparsable, fall through to line parsing

    # Line-based parsing (txt/blank/other or JSON fallback)
    keys: List[str] = []
    for line in text.splitlines():
        s = line.strip().strip(",").strip('"').strip("'")
        if not s or s.startswith("#"):
            continue
        if s in {"{", "}", "[", "]"}:
            continue
        keys.append(s)
    # de-dupe preserve order
    seen = set()
    out = []
    for k in keys:
        if k not in seen:
            seen.add(k)
            out.append(k)
    return out


def _extract_keys_from_json_obj(obj) -> List[str]:
    keys: List[str] = []
    if isinstance(obj, str):
        keys = [obj]
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, str):
                keys.append(item.strip())
            elif isinstance(item, dict):
                # common shapes: {"api_key":"..."} or {"key":"..."}
                for k in ("api_key", "key", "apiKey", "token", "value"):
                    v = item.get(k)
                    if isinstance(v, str) and v.strip():
                        keys.append(v.strip())
                        break
                else:
                    # fallback: any string values
                    for v in item.values():
                        if isinstance(v, str) and v.strip():
                            keys.append(v.strip())
            elif item is not None:
                s = str(item).strip()
                if s:
                    keys.append(s)
    elif isinstance(obj, dict):
        # support {"keys":[...]}, {"api_keys":[...]}, or map of label->key / key->true
        for k in ("keys", "api_keys", "apiKeys", "items"):
            v = obj.get(k)
            if isinstance(v, list):
                return _extract_keys_from_json_obj(v)
        vals = [v for v in obj.values() if isinstance(v, str) and v.strip()]
        if vals:
            keys = [v.strip() for v in vals]
        else:
            keys = [str(k).strip() for k in obj.keys() if str(k).strip()]

    seen = set()
    out = []
    for k in keys:
        k = (k or "").strip()
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(k)
    return out


@dashboard_bp.route("/", methods=["GET"])
@require_dashboard_auth
def index():
    settings = current_app.config["SETTINGS"]
    repo = current_app.config["KEY_REPO"]
    keys = repo.list_keys(include_disabled=True)
    view_keys = [
        {
            "id": k.id,
            "label": k.label or "",
            # The full key, because the row is where a user copies it from. The
            # dashboard is loopback-only by default and token-gated when exposed;
            # the JSON list stays masked so a scrape of that endpoint is not a dump.
            "api_key": k.api_key,
            "enabled": bool(k.enabled),
            "session": client_session.session_summary(k.api_key),
        }
        for k in keys
    ]
    # The example config must point at the port the server is actually bound to
    # (PORT=0 gets a real ephemeral port at startup).
    port = current_app.config.get("BOUND_PORT") or settings.port
    proxy_base = f"http://{settings.host}:{port}/v1"
    awakener = current_app.config.get("AWAKENER")
    awaken_state = awakener.state() if awakener is not None else None
    seconds_left = (awaken_state or {}).get("seconds_left")
    response = make_response(
        render_template(
            "dashboard.html",
            keys=view_keys,
            awaken=awaken_state,
            awaken_clock=_awaken_clock(seconds_left, awakener, awaken_state),
            awaken_summary="",
            awaken_detail=_awaken_detail(awaken_state),
            product_name="Deeply free AI API",
            proxy_base_url=proxy_base,
            import_added=request.args.get("import_added", type=int),
            import_duplicates=request.args.get("import_duplicates", type=int),
            import_invalid=request.args.get("import_invalid", type=int),
            import_error=request.args.get("import_error"),
        )
    )
    token = settings.dashboard_token
    if token and request.args.get("token"):
        # The query token was just validated; keep it for this browser session so the
        # dashboard's own fetches do not each need it in the URL.
        response.set_cookie(
            _TOKEN_COOKIE,
            token,
            httponly=True,
            samesite="Strict",
            max_age=12 * 3600,
        )
    response.headers["Cache-Control"] = "no-store"
    return response


@dashboard_bp.route("/admin/api/keys", methods=["GET"])
@require_dashboard_auth
def api_list_keys():
    repo = current_app.config["KEY_REPO"]
    keys = repo.list_keys(include_disabled=True)
    return jsonify(
        {
            "keys": [
                {
                    "id": k.id,
                    "label": k.label,
                    "masked_key": mask_key(k.api_key),
                    "enabled": bool(k.enabled),
                }
                for k in keys
            ]
        }
    )


@dashboard_bp.route("/admin/api/keys", methods=["POST"])
@require_dashboard_auth
def api_add_key():
    repo = current_app.config["KEY_REPO"]
    data = request.get_json(silent=True) or request.form or {}
    api_key = (data.get("api_key") or "").strip()
    label = (data.get("label") or "").strip() or None
    if not api_key:
        return jsonify({"error": "api_key is required"}), 400
    try:
        key_id = repo.add_key(api_key, label)
    except Exception as e:
        msg = str(e)
        if "UNIQUE" in msg.upper():
            return jsonify({"error": "API key already exists"}), 409
        return jsonify({"error": f"Failed to add key: {type(e).__name__}"}), 500
    if request.form and not request.is_json:
        return redirect(url_for("dashboard.index"))
    return jsonify({"id": key_id, "ok": True}), 201


@dashboard_bp.route("/admin/api/keys/import", methods=["POST"])
@require_dashboard_auth
def api_import_keys():
    repo = current_app.config["KEY_REPO"]
    upload = request.files.get("keys_file") or request.files.get("file")
    if not upload or not upload.filename:
        if request.is_json:
            return jsonify({"error": "keys_file is required"}), 400
        return redirect(url_for("dashboard.index", import_error="no_file"))

    label = (request.form.get("label") or "").strip() or None
    # A key file is a small list; refuse an oversized one before buffering it.
    declared = getattr(upload, "content_length", None)
    if declared is not None and declared > MAX_IMPORT_BYTES:
        return jsonify({"error": "keys_file is too large"}), 413
    try:
        raw = upload.read(MAX_IMPORT_BYTES + 1)
        if len(raw) > MAX_IMPORT_BYTES:
            return jsonify({"error": "keys_file is too large"}), 413
        parsed = _parse_keys_from_file_content(upload.filename, raw)
    except Exception:
        if request.is_json:
            return jsonify({"error": "failed_to_parse_file"}), 400
        return redirect(url_for("dashboard.index", import_error="parse_failed"))

    added = 0
    duplicates = 0
    invalid = 0
    for key in parsed:
        if not key:
            invalid += 1
            continue
        try:
            repo.add_key(key, label)
            added += 1
        except Exception as e:
            msg = str(e)
            if "UNIQUE" in msg.upper():
                duplicates += 1
            else:
                invalid += 1

    result = {
        "ok": True,
        "added": added,
        "duplicates": duplicates,
        "invalid": invalid,
        "parsed": len(parsed),
    }
    if request.form and not request.is_json:
        return redirect(
            url_for(
                "dashboard.index",
                import_added=added,
                import_duplicates=duplicates,
                import_invalid=invalid,
            )
        )
    return jsonify(result), 200


@dashboard_bp.route("/admin/api/keys/clear", methods=["POST", "DELETE"])
@require_dashboard_auth
def api_clear_keys():
    """Remove every configured API key from the database."""
    if request.method == "POST":
        override = (request.form.get("_method") or "").upper()
        if override and override != "DELETE":
            return jsonify({"error": "Method not allowed"}), 405
    repo = current_app.config["KEY_REPO"]
    removed = repo.remove_all_keys()
    if request.form and not request.is_json:
        return redirect(url_for("dashboard.index"))
    return jsonify({"ok": True, "removed": removed})


@dashboard_bp.route("/admin/api/keys/<int:key_id>/toggle", methods=["POST"])
@require_dashboard_auth
def api_toggle_key(key_id: int):
    repo = current_app.config["KEY_REPO"]
    keys = {k.id: k for k in repo.list_keys(include_disabled=True)}
    rec = keys.get(int(key_id))
    if not rec:
        if request.is_json:
            return jsonify({"error": "Key not found"}), 404
        return redirect(url_for("dashboard.index"))
    new_enabled = not bool(rec.enabled)
    repo.set_key_enabled(key_id, new_enabled)
    if request.is_json:
        return jsonify({"ok": True, "id": key_id, "enabled": new_enabled})
    return redirect(url_for("dashboard.index"))


@dashboard_bp.route("/admin/api/keys/<int:key_id>", methods=["DELETE", "POST"])
@require_dashboard_auth
def api_remove_key(key_id: int):
    if request.method == "POST":
        override = (request.form.get("_method") or "").upper()
        if override and override != "DELETE":
            return jsonify({"error": "Method not allowed"}), 405
    repo = current_app.config["KEY_REPO"]
    removed = repo.remove_key(key_id)
    if request.form and not request.is_json:
        return redirect(url_for("dashboard.index"))
    if not removed:
        return jsonify({"error": "Key not found"}), 404
    return jsonify({"ok": True})


@dashboard_bp.route("/admin/api/keys/<int:key_id>/credits", methods=["GET"])
@require_dashboard_auth
def api_key_credits(key_id: int):
    repo = current_app.config["KEY_REPO"]
    settings = current_app.config["SETTINGS"]
    rec = repo.get_key(key_id)
    if not rec:
        return jsonify({"ok": False, "error": "key_not_found"}), 404
    result = fetch_key_theos_credits(settings, rec.api_key)
    return jsonify(result), (200 if result.get("ok") else 502)

def _awaken_clock(seconds_left, awakener, state) -> str:
    """The countdown as rendered before JavaScript takes over."""
    if awakener is None or state is None:
        return "--:--"
    if not state.get("enabled"):
        return "off"
    if state.get("running") or seconds_left is None:
        return "…"
    return format_seconds(seconds_left)


def _awaken_detail(state) -> str:
    """Per-key tooltip for the banner: what the last pass did with each key."""
    if not state or not state.get("last"):
        return "no awakening pass yet"
    rows = state["last"].get("results") or []
    verdicts = _vision_by_key_id()
    lines = []
    for row in rows:
        label = row.get("fingerprint") or row.get("key") or "?"
        status = row.get("status") or "?"
        if row.get("error"):
            status = f"{status}: {row['error']}"
        verdict = verdicts.get(row.get("key_id"))
        if verdict is True:
            status = f"{status} · vision images"
        elif verdict is False:
            status = f"{status} · vision placeholder"
        elif row.get("key_id") is not None:
            status = f"{status} · vision unmeasured"
        amounts = " ".join(
            f"{label} {row[field]}"
            for label, field in (("balance", "balance"), ("granted", "granted"))
            if row.get(field) not in (None, "", "-")
        )
        lines.append(f"{label} {status}{(' · ' + amounts) if amounts else ''}")
    return "\n".join(lines)


def _vision_by_key_id() -> dict:
    """Measured vision verdict per key id (what the background pass found)."""
    repo = current_app.config.get("KEY_REPO")
    if repo is None:
        return {}
    try:
        keys = repo.list_keys(include_disabled=True)
    except Exception:
        return {}
    return {key.id: client_session.vision_status(key.api_key) for key in keys}


@dashboard_bp.route("/admin/api/awaken", methods=["GET", "POST"])
@require_dashboard_auth
def api_awaken():
    """Awakening timer state; POST runs one pass now and restarts the countdown."""
    awakener = current_app.config.get("AWAKENER")
    if awakener is None:
        return jsonify(
            {"enabled": False, "running": False, "interval": 0, "passes": 0,
             "next_run_at": None, "seconds_left": None, "last": None,
             "clock": "--:--", "detail": "awakening unavailable"}
        )
    if request.method == "POST" and awakener.awaken_now() is not None:
        awakener.reset_timer()
    state = awakener.state()
    state["clock"] = _awaken_clock(state.get("seconds_left"), awakener, state)
    state["detail"] = _awaken_detail(state)
    return jsonify(state)


@dashboard_bp.route("/admin/api/keys/<int:key_id>/session", methods=["POST", "GET"])
@require_dashboard_auth
def api_key_session(key_id: int):
    """Provision the desktop-client session for one key and report whether it sees images.

    POST runs the handshake (privacy preferences, usage summary, catalogue, a check-in
    chain, the `session_turn` viewing-client registration) and then measures vision;
    GET only reads the last stored verdict.
    """
    repo = current_app.config["KEY_REPO"]
    settings = current_app.config["SETTINGS"]
    rec = repo.get_key(key_id)
    if not rec:
        return jsonify({"ok": False, "error": "key_not_found"}), 404
    if request.method == "GET":
        summary = client_session.session_summary(rec.api_key)
        return jsonify({"ok": True, **summary})
    result = client_session.provision(settings, rec.api_key)
    return jsonify(result), 200
