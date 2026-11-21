"""Uploadarr: validated uploads, filed into Jellyfin, Kavita and Audiobookshelf libraries."""
from __future__ import annotations

import threading

from flask import Flask, abort, g, jsonify, redirect, render_template, request, url_for

from . import notify
from .auth import identify
from .config import Config
from .db import connect
from .media import UploadRejected, ingest_many, list_for_user, list_items

_write_lock = threading.Lock()
PUBLIC_ENDPOINTS = ("healthz", "stats", "static")


def create_app(cfg: Config | None = None, start_background: bool = True) -> Flask:
    cfg = cfg or Config.from_env()
    if not cfg.auth_disabled and not cfg.trusted_proxies:
        raise RuntimeError("Set TRUSTED_PROXIES to the reverse proxy's address, or AUTH_DISABLED=1 for development.")
    cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    connect(cfg.db_path).close()

    app = Flask(__name__)
    app.config["UPLOADARR"] = cfg
    if start_background and cfg.discord_webhook_url:
        notify.start_worker(cfg)

    def db():
        if "db" not in g:
            g.db = connect(cfg.db_path)
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    @app.before_request
    def guard():
        if request.endpoint in PUBLIC_ENDPOINTS:
            return None
        g.identity = identify(cfg, request.remote_addr, request.headers)
        if g.identity is None:
            abort(403)
        # Browsers resend credentials on cross-site requests, so block those from changing anything.
        if request.method == "POST":
            site = request.headers.get("Sec-Fetch-Site")
            origin = request.headers.get("Origin")
            if site is not None:
                if site not in ("same-origin", "none"):
                    abort(403)
            elif origin and origin.split("://", 1)[-1] != request.host:
                abort(403)
        return None

    @app.context_processor
    def inject():
        return {"identity": g.get("identity"), "dry_run": cfg.dry_run}

    def require_admin() -> None:
        if not g.identity.is_admin:
            abort(403)

    app.require_admin = require_admin  # used by the admin routes
    app.db = db
    app.write_lock = _write_lock

    @app.get("/healthz")
    def healthz():
        folders = (("staging", cfg.staging_dir), ("shows", cfg.shows_dir), ("movies", cfg.movies_dir),
                   ("videos", cfg.videos_dir), ("music", cfg.music_dir), ("books", cfg.books_dir),
                   ("audiobooks", cfg.audiobooks_dir))
        missing = [name for name, path in folders if not path.is_dir()]
        db().execute("SELECT 1").fetchone()
        if missing:
            return {"status": "degraded", "missing": missing}, 503
        return {"status": "ok"}

    @app.get("/stats")
    def stats():
        conn = db()
        count = lambda state: conn.execute("SELECT COUNT(*) FROM uploads WHERE state = ?", (state,)).fetchone()[0]
        return {"queue": count("queued"), "filed": count("filed")}

    @app.get("/")
    def index():
        return redirect(url_for("queue" if g.identity.is_admin else "upload_page"))

    @app.get("/session")
    def session_check():
        """A cheap authenticated request the upload page makes before sending a file, to catch an expired login."""
        response = jsonify(ok=True)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/upload")
    def upload_page():
        return render_template("upload.html", max_bytes=cfg.max_upload_bytes)

    @app.post("/upload")
    def upload():
        name = request.args.get("name", "")
        if not name:
            return jsonify(ok=False, error="No filename was given."), 422
        try:
            items = ingest_many(cfg, db(), g.identity.user, name, request.stream, request.content_length,
                                allow_zip=g.identity.can_zip)
        except UploadRejected as exc:
            return jsonify(ok=False, error=str(exc)), exc.status
        for item in items:
            notify.spawn(notify.notify_upload, cfg, item)
        problems = [{"severity": p.severity, "message": (f"{item.suggestion.album}: " if len(items) > 1 else "") + p.message}
                    for item in items for p in item.problems]
        return jsonify(ok=True, id=items[0].item_id, albums=len(items), problems=problems), 201

    @app.get("/mine")
    def mine():
        return render_template("mine.html", items=list_for_user(db(), g.identity.user))

    from .admin import register as register_admin
    register_admin(app, cfg)
    return app
