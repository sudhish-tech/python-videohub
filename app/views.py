"""All HTTP routes: auth, public gallery, dashboard, upload, edit/delete, watch page, media."""
from __future__ import annotations

import functools
import re
import sqlite3
import uuid
from pathlib import Path

from flask import (Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from . import db, processing
from .db import get_db, now

bp = Blueprint("main", __name__)

USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,32}$")
VIDEO_ID_RE = re.compile(r"^[a-f0-9]{12}$")
MEDIA_NAME_RE = re.compile(r"^[A-Za-z0-9_./-]{1,100}$")
MIN_PASSWORD = 8


# --------------------------------------------------------------------------- helpers
@bp.before_app_request
def load_user():
    g.user = None
    uid = session.get("uid")
    if uid is not None:
        g.user = get_db().execute("SELECT id, username FROM users WHERE id=?", (uid,)).fetchone()
        if g.user is None:
            session.pop("uid", None)


def login_required(view):
    @functools.wraps(view)
    def wrapped(*a, **kw):
        if g.user is None:
            return redirect(url_for("main.login", next=request.full_path.rstrip("?")))
        return view(*a, **kw)
    return wrapped


def safe_next(target: str | None) -> str:
    """Only allow same-site relative redirects."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return url_for("main.dashboard")


def get_video(video_id: str):
    if not VIDEO_ID_RE.match(video_id or ""):
        return None
    return get_db().execute(
        "SELECT v.*, u.username FROM videos v JOIN users u ON u.id = v.user_id WHERE v.id=?",
        (video_id,)).fetchone()


def is_owner(video) -> bool:
    return g.user is not None and video["user_id"] == g.user["id"]


def owned_or_404(video_id: str):
    video = get_video(video_id)
    if video is None or not is_owner(video):
        abort(404)  # 404 (not 403) so private video ids don't leak
    return video


def can_view(video) -> bool:
    return video is not None and (video["visibility"] == "public" or is_owner(video))


def clean_title(raw: str, fallback: str) -> str:
    return (raw or "").strip()[:120] or fallback


def clean_visibility(raw: str) -> str:
    return "private" if raw == "private" else "public"


# --------------------------------------------------------------------------- auth
@bp.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        error = None
        if not USERNAME_RE.match(username):
            error = "Username must be 3-32 letters, digits or underscores."
        elif len(password) < MIN_PASSWORD:
            error = f"Password must be at least {MIN_PASSWORD} characters."
        elif password != request.form.get("confirm", ""):
            error = "Passwords don't match."
        else:
            try:
                conn = get_db()
                cur = conn.execute("INSERT INTO users (username, password_hash, created_at) VALUES (?,?,?)",
                                   (username, generate_password_hash(password), now()))
                conn.commit()
            except sqlite3.IntegrityError:  # UNIQUE (case-insensitive) violation
                error = "That username is taken."
        if error is None:
            session.clear()
            session.permanent = True
            session["uid"] = cur.lastrowid
            flash("Welcome to VideoHub!", "ok")
            return redirect(url_for("main.dashboard"))
        flash(error, "error")
    return render_template("register.html")


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        row = get_db().execute("SELECT * FROM users WHERE username=?",
                               (request.form.get("username", "").strip(),)).fetchone()
        if row and check_password_hash(row["password_hash"], request.form.get("password", "")):
            session.clear()  # new session + new CSRF token on login
            session.permanent = True
            session["uid"] = row["id"]
            return redirect(safe_next(request.args.get("next")))
        flash("Wrong username or password.", "error")
    return render_template("login.html")


@bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("main.index"))


# --------------------------------------------------------------------------- public pages
@bp.get("/")
def index():
    q = request.args.get("q", "").strip()[:80]
    page = max(request.args.get("page", 1, type=int), 1)
    per = current_app.config["PER_PAGE"]
    where, args = "v.status='ready' AND v.visibility='public'", []
    if q:
        where += " AND v.title LIKE ?"
        args.append(f"%{q}%")
    conn = get_db()
    total = conn.execute(f"SELECT COUNT(*) FROM videos v WHERE {where}", args).fetchone()[0]
    videos = conn.execute(
        f"SELECT v.*, u.username FROM videos v JOIN users u ON u.id=v.user_id WHERE {where} "
        f"ORDER BY v.created_at DESC, v.rowid DESC LIMIT ? OFFSET ?", (*args, per, (page - 1) * per)).fetchall()
    return render_template("index.html", videos=videos, q=q, page=page, pages=max(-(-total // per), 1), total=total)


@bp.get("/health")
def health():
    return jsonify(status="ok", storage=current_app.extensions["storage"].name)


# --------------------------------------------------------------------------- dashboard
@bp.get("/dashboard")
@login_required
def dashboard():
    videos = get_db().execute("SELECT * FROM videos WHERE user_id=? ORDER BY created_at DESC, rowid DESC",
                              (g.user["id"],)).fetchall()
    stats = {
        "count": len(videos),
        "views": sum(v["views"] for v in videos),
        "bytes": sum(v["size_bytes"] for v in videos),
        "processing": sum(v["status"] == "processing" for v in videos),
    }
    return render_template("dashboard.html", videos=videos, stats=stats,
                           max_mb=current_app.config["MAX_CONTENT_LENGTH"] // (1024 * 1024),
                           exts=", ".join(sorted(current_app.config["ALLOWED_EXT"])))


@bp.post("/upload")
@login_required
def upload():
    def fail(msg: str, code: int = 400):
        if request.headers.get("Accept", "").startswith("application/json"):
            return jsonify(error=msg), code
        flash(msg, "error")
        return redirect(url_for("main.dashboard"))

    f = request.files.get("file")
    if f is None or not f.filename:
        return fail("Choose a video file to upload.")
    safe_name = secure_filename(f.filename) or "video"
    ext = Path(safe_name).suffix.lower()
    if ext not in current_app.config["ALLOWED_EXT"]:
        return fail(f"Unsupported file type '{ext or 'none'}'. Allowed: {', '.join(sorted(current_app.config['ALLOWED_EXT']))}.")

    video_id = uuid.uuid4().hex[:12]
    path = Path(current_app.config["DATA_DIR"]) / "uploads" / f"{video_id}{ext}"
    f.save(path)
    try:
        info = processing.probe(path)  # reject non-video files right away
    except ValueError as exc:
        path.unlink(missing_ok=True)
        return fail(f"That doesn't look like a valid video ({exc}).")

    conn = get_db()
    conn.execute(
        "INSERT INTO videos (id, user_id, title, description, visibility, original_name, duration, width, "
        "height, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (video_id, g.user["id"], clean_title(request.form.get("title"), Path(safe_name).stem),
         request.form.get("description", "").strip()[:2000], clean_visibility(request.form.get("visibility")),
         safe_name, info["duration"], info["width"], info["height"], now()))
    conn.commit()
    processing.submit(current_app._get_current_object(), video_id)

    if request.headers.get("Accept", "").startswith("application/json"):
        return jsonify(id=video_id, status=get_video(video_id)["status"]), 201
    flash("Upload received. Processing will take a moment.", "ok")
    return redirect(url_for("main.dashboard"))


@bp.get("/api/videos/<video_id>/status")
@login_required
def video_status(video_id):
    v = owned_or_404(video_id)
    return jsonify(id=v["id"], status=v["status"], error=v["error"])


@bp.route("/video/<video_id>/edit", methods=["GET", "POST"])
@login_required
def edit(video_id):
    video = owned_or_404(video_id)
    if request.method == "POST":
        conn = get_db()
        conn.execute("UPDATE videos SET title=?, description=?, visibility=? WHERE id=?",
                     (clean_title(request.form.get("title"), video["title"]),
                      request.form.get("description", "").strip()[:2000],
                      clean_visibility(request.form.get("visibility")), video_id))
        conn.commit()
        flash("Saved.", "ok")
        return redirect(url_for("main.dashboard"))
    return render_template("edit.html", video=video)


@bp.post("/video/<video_id>/delete")
@login_required
def delete(video_id):
    owned_or_404(video_id)
    current_app.extensions["storage"].delete_prefix(f"videos/{video_id}/")
    conn = get_db()
    conn.execute("DELETE FROM videos WHERE id=?", (video_id,))
    conn.commit()
    # If it is still being processed, the worker notices the missing row and cleans up after itself.
    pending = processing.upload_path(current_app, video_id)
    if pending is not None:
        pending.unlink(missing_ok=True)
    flash("Video deleted.", "ok")
    return redirect(url_for("main.dashboard"))


# --------------------------------------------------------------------------- watching
@bp.get("/watch/<video_id>")
def watch(video_id):
    video = get_video(video_id)
    if not can_view(video):
        abort(404)
    if video["status"] == "ready":
        seen = session.get("seen", [])
        if video_id not in seen:  # count one view per browser session
            conn = get_db()
            conn.execute("UPDATE videos SET views = views + 1 WHERE id=?", (video_id,))
            conn.commit()
            session["seen"] = (seen + [video_id])[-200:]
            video = get_video(video_id)
    return render_template("watch.html", v=video, owner=is_owner(video))


@bp.get("/media/<video_id>/<path:name>")
def media(video_id, name):
    """Playlists, segments and thumbnails. Same visibility rules as the watch page."""
    video = get_video(video_id)
    if not can_view(video) or video["status"] != "ready":
        abort(404)
    if not MEDIA_NAME_RE.match(name) or ".." in name.split("/"):
        abort(404)
    return current_app.extensions["storage"].serve(f"videos/{video_id}/{name}")
