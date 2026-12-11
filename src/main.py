from __future__ import annotations

import logging
import os
import sys
import threading
import time
from pathlib import Path

# Ensure project root is importable when run as `python src/main.py`
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from flask import Flask

from src.config import PRODUCT_NAME, load_settings
from src.db.sqlite import Database
from src.files.store import FileStore
from src.keys.profiles import ProfileStore
from src.keys.repository import KeyRepository
from src.proxy import attest, deepai_headers, replay, session, upstream
from src.proxy.awaken import Awakener
from src.routes.dashboard import dashboard_bp
from src.routes.files import files_bp
from src.routes.proxy import proxy_bp


def _measure_reasoning(settings, repo) -> None:
    """Classify the pool's reasoning capability in the background after startup.

    The lane publishes reasoning text only for keys whose account it knows as the
    desktop app, so the answer has to be measured per key. This runs off the request
    path; a live reasoning turn only pays when a verdict is still missing.
    """
    try:
        # Let the awakening pass take the lane first; both touch the same accounts.
        time.sleep(5.0)
        keys = [(record.id, record.api_key) for record in repo.list_enabled_keys_in_order()]
        session.measure_reasoning(settings, keys)
    except Exception:
        logging.getLogger(__name__).exception("Reasoning capability scan failed")


def _warm_up() -> None:
    """Fill the per-process caches so the first real turn is not the slow one."""
    try:
        deepai_headers.machine_fingerprint()
    except Exception:  # a warm-up must never break startup
        pass
    try:
        attest.warm()
    except Exception:
        pass


def create_app() -> Flask:
    settings = load_settings()

    template_dir = str(Path(__file__).resolve().parent / "templates")
    static_dir = str(Path(__file__).resolve().parent / "static")
    app = Flask(__name__, template_folder=template_dir, static_folder=static_dir)
    app.config["SETTINGS"] = settings
    app.config["JSON_SORT_KEYS"] = False
    # One cap for every request body, so a single POST cannot buffer the machine out
    # of memory on the 16 Waitress threads. Uploads and chat bodies share it; the
    # per-file routes check their own (lower) limits first.
    app.config["MAX_CONTENT_LENGTH"] = settings.max_request_bytes

    db = Database(settings.db_path)
    db.connect()
    repo = KeyRepository(db)
    app.config["DB"] = db
    app.config["KEY_REPO"] = repo

    # Uploaded attachments (`POST /v1/files`) live outside the credential database;
    # the proxy resolves `file_id` references from here when shaping a chat body.
    if settings.attachments_dir is not None:
        app.config["FILE_STORE"] = FileStore(settings.attachments_dir)

    # Heal ids left non-contiguous by the old AUTOINCREMENT counter (a table that
    # once reached #16 should present itself as 1..N again).
    try:
        repo.normalize_ids()
    except Exception:
        app.logger.exception("Could not normalise stored api key ids")

    # One sweep at boot: attachments are never referenced again once their
    # conversation is over, and nothing else deletes them.
    store = app.config.get("FILE_STORE")
    if store is not None and settings.attachment_ttl_seconds:
        try:
            swept = store.prune(settings.attachment_ttl_seconds)
            if swept:
                app.logger.info("Swept %s expired attachment(s)", swept)
        except OSError:
            app.logger.exception("Attachment sweep failed")

    # Awakening: every pooled key boots under its own persisted device identity, on a
    # repeating timer that starts with the server (see src/proxy/awaken.py).
    profiles = ProfileStore(style=settings.awaken_machine_style)
    awakener = Awakener(
        settings,
        keys_provider=lambda: [(key.id, key.api_key) for key in repo.list_enabled_keys_in_order()],
        profiles=profiles,
        interval_seconds=settings.awaken_interval_seconds,
        concurrency=settings.awaken_concurrency,
        delay_ms=settings.awaken_delay_ms,
        skip_models=settings.awaken_skip_models,
        vision_refresh_seconds=settings.vision_refresh_seconds,
        style=settings.awaken_machine_style,
        enabled=settings.awaken_enabled,
    )
    app.config["PROFILES"] = profiles
    app.config["AWAKENER"] = awakener

    # Startup warm-up, off the request path. The machine digest costs a PowerShell or
    # `wmic` round trip (~240 ms) and the attest helper a process spawn (~270 ms); both
    # used to be paid by whichever request happened to arrive first.
    threading.Thread(
        target=_warm_up, name="startup-warm-up", daemon=True
    ).start()

    app.register_blueprint(proxy_bp)
    app.register_blueprint(files_bp)
    app.register_blueprint(dashboard_bp)

    @app.get("/health")
    def health():
        # The two lane features the proxy depends on: proof minting through the
        # desktop helper, and the reasoning text kept for replay. Both are read-only.
        return {
            "status": "ok",
            "product": PRODUCT_NAME,
            "attest": attest.status(),
            "reasoning_replay_cache": replay.count(),
        }

    # DEBUG only raises log verbosity now; the server never runs in debug mode.
    logging.basicConfig(
        level=logging.DEBUG if settings.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    app.logger.info("%s starting; upstream=%s", PRODUCT_NAME, settings.upstream.base_url)
    return app


def _warn_exposed_dashboard(app, settings) -> None:
    """Say once, at startup, that a tokenless dashboard is reachable off-box."""
    # A dashboard with no token is open to anyone who can reach the port. That is a
    # deliberate default for a laptop; it is a warning when the socket is not loopback.
    if settings.dashboard_token is None and not _is_loopback(settings.host):
        app.logger.warning(
            "Dashboard has no DASHBOARD_TOKEN and is bound to %s: anyone who can reach "
            "this port can add, read (masked) and delete keys. Set DASHBOARD_TOKEN before "
            "exposing it.",
            settings.host,
        )


def _is_loopback(host: str) -> bool:
    bare = (host or "").strip("[]").lower()
    return bare in {"localhost", "::1"} or bare.startswith("127.")


def _free_port(host: str) -> int:
    """Resolve PORT=0 to a concrete free port so the bound address can be logged."""
    import socket as _socket

    with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def main() -> None:
    app = create_app()
    settings = app.config["SETTINGS"]
    host = settings.host

    # Production mode: a real WSGI server, never Flask's dev server, debugger or
    # auto-reloader (the reloader also runs the app twice and can drop streams).
    try:
        from waitress import create_server
    except ImportError:  # pragma: no cover - fallback when waitress is absent
        port = settings.port or _free_port(host)
        app.config["BOUND_PORT"] = port
        chat_url = f"http://{host}:{port}/v1/chat/completions"
        app.logger.warning(
            "waitress not installed; using the Flask server without debug/reload (install waitress "
            "for production serving)"
        )
        app.logger.info("Chat completions API ready at %s", chat_url)
        print(f"Chat completions API ready at {chat_url}", flush=True)
        app.run(host=host, port=port, debug=False, use_reloader=False, threaded=True)
        return

    # Bind `PORT` directly (0 means "any free port") and read the port the socket
    # actually got. Probing for a free port first and binding later leaves a window
    # in which another process can take it, which fails startup.
    _warn_exposed_dashboard(app, settings)
    threads = max(1, int(settings.worker_threads))
    app.logger.info("Serving with waitress (production mode), threads=%s", threads)
    server = create_server(app, host=host, port=settings.port or 0, threads=threads)
    port = server.effective_port
    # Publish the bound port so the dashboard shows the URL clients must use.
    app.config["BOUND_PORT"] = port
    chat_url = f"http://{host}:{port}/v1/chat/completions"
    print(f"Running on http://{host}:{port}", flush=True)
    app.logger.info("Chat completions API ready at %s", chat_url)
    print(f"Chat completions API ready at {chat_url}", flush=True)
    awakener = app.config.get("AWAKENER")
    if awakener is not None:
        awakener.start()
    repo = app.config.get("KEY_REPO")
    if repo is not None and settings.reasoning_key_routing:
        threading.Thread(
            target=_measure_reasoning,
            args=(settings, repo),
            name="reasoning-scan",
            daemon=True,
        ).start()
    try:
        server.run()
    finally:
        if awakener is not None:
            awakener.stop()
        server.close()
        upstream.close_shared_client()
        session.close_http()
        # Checkpoint and release the database file; without this Windows keeps it
        # locked and the WAL sidecars are left behind.
        db = app.config.get("DB")
        if db is not None:
            db.close()
        # The attest helper ignores stdin EOF; stop it so a restart leaves no orphan.
        attest.reset()


if __name__ == "__main__":
    main()
