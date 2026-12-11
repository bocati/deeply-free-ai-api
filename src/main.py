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
from src.db.turso import TursoDB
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

    db = TursoDB(settings.turso_database_url, settings.turso_auth_token)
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
    port = settings.port or _free_port(host)
    # Publish the bound port so the dashboard shows the URL clients must use.
    app.config["BOUND_PORT"] = port

    chat_url = f"http://{host}:{port}/v1/chat/completions"

    # Production mode: a real WSGI server, never Flask's dev server, debugger or
    # auto-reloader (the reloader also runs the app twice and can drop streams).
    try:
        from waitress import create_server
    except ImportError:  # pragma: no cover - fallback when waitress is absent
        app.logger.warning(
            "waitress not installed; using the Flask server without debug/reload (install waitress "
            "for production serving)"
        )
        app.logger.info("Chat completions API ready at %s", chat_url)
        print(f"Chat completions API ready at {chat_url}", flush=True)
        app.run(host=host, port=port, debug=False, use_reloader=False, threaded=True)
        return

    app.logger.info("Serving with waitress (production mode), threads=16")
    print(f"Running on http://{host}:{port}", flush=True)
    # Bind first, then announce readiness: the line means a client can connect now.
    server = create_server(app, host=host, port=port, threads=16)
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
        # The attest helper ignores stdin EOF; stop it so a restart leaves no orphan.
        attest.reset()


if __name__ == "__main__":
    main()
