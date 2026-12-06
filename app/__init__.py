"""VideoHub: upload, transcode (FFmpeg -> HLS), stream and manage videos."""
from __future__ import annotations

import hmac
import logging
import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from flask import Flask, abort, jsonify, render_template, request, session

from . import db, processing, storage

log = logging.getLogger("videohub")


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__)
    env = os.getenv
    data_dir = Path(env("DATA_DIR", "data")).resolve()
    app.config.update(
        SECRET_KEY=env("SECRET_KEY", "dev-change-me"),
        DATA_DIR=data_dir,
        STORAGE=env("STORAGE", "local"),                 # local | s3
        S3_BUCKET=env("S3_BUCKET", ""),
        S3_PREFIX=env("S3_PREFIX", ""),
        AWS_REGION=env("AWS_REGION"),
        S3_ENDPOINT_URL=env("S3_ENDPOINT_URL"),          # e.g. MinIO
        MAX_CONTENT_LENGTH=int(env("MAX_UPLOAD_MB", "500")) * 1024 * 1024,
        ALLOWED_EXT={".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"},
        TRANSCODE_WORKERS=int(env("TRANSCODE_WORKERS", "1")),
        TRANSCODE_TIMEOUT=int(env("TRANSCODE_TIMEOUT", "3600")),
        FFMPEG_PRESET=env("FFMPEG_PRESET", "veryfast"),
        PROCESS_SYNC=False,                              # True = transcode inside the request (tests)
        PER_PAGE=12,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=env("COOKIE_SECURE") == "1",
        PERMANENT_SESSION_LIFETIME=14 * 24 * 3600,
    )
    if config:
        app.config.update(config)
    app.config["DATA_DIR"] = Path(app.config["DATA_DIR"])
    app.config.setdefault("DATABASE", str(app.config["DATA_DIR"] / "videohub.db"))
    if app.config["SECRET_KEY"] == "dev-change-me" and not app.testing:
        log.warning("SECRET_KEY is the insecure default; set SECRET_KEY before deploying")

    (app.config["DATA_DIR"] / "uploads").mkdir(parents=True, exist_ok=True)
    db.init_db(app.config["DATABASE"])
    app.extensions["storage"] = storage.build_storage(app.config)
    app.extensions["executor"] = ThreadPoolExecutor(max_workers=app.config["TRANSCODE_WORKERS"],
                                                    thread_name_prefix="transcode")
    app.teardown_appcontext(db.close_db)

    # ---- CSRF: every state-changing request must echo the per-session token --------------
    def csrf_token() -> str:
        if "_csrf" not in session:
            session["_csrf"] = secrets.token_urlsafe(24)
        return session["_csrf"]

    @app.before_request
    def csrf_protect():
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""
            expected = session.get("_csrf", "")
            # An empty expected token (no session yet) must never match an empty submitted one.
            if not expected or not hmac.compare_digest(expected, sent):
                abort(400, "Invalid or missing CSRF token. Reload the page and try again.")

    @app.after_request
    def security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        return resp

    app.jinja_env.globals["csrf_token"] = csrf_token

    @app.template_filter("duration")
    def fmt_duration(sec):
        if not sec:
            return "--:--"
        sec = int(round(sec))
        h, rem = divmod(sec, 3600)
        m, s = divmod(rem, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

    @app.template_filter("filesize")
    def fmt_size(n):
        n = float(n or 0)
        for unit in ("B", "KB", "MB", "GB"):
            if n < 1024 or unit == "GB":
                return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
            n /= 1024

    @app.template_filter("date")
    def fmt_date(iso):
        return (iso or "")[:10]

    def wants_json() -> bool:
        return request.headers.get("Accept", "").startswith("application/json")

    def error_page(code: int, title: str, message: str):
        if wants_json():
            return jsonify(error=message), code
        return render_template("error.html", code=code, title=title, message=message), code

    @app.errorhandler(400)
    def bad_request(e):
        return error_page(400, "Bad request", getattr(e, "description", "Bad request"))

    @app.errorhandler(404)
    def not_found(_e):
        return error_page(404, "Not found", "That page or video doesn't exist, or you don't have access to it.")

    @app.errorhandler(413)
    def too_large(_e):
        mb = app.config["MAX_CONTENT_LENGTH"] // (1024 * 1024)
        return error_page(413, "File too large", f"Uploads are limited to {mb} MB.")

    from .views import bp
    app.register_blueprint(bp)

    resumed = processing.requeue_unfinished(app)
    if resumed:
        log.info("resumed %d unfinished video(s)", resumed)
    return app
