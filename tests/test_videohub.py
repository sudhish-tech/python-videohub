import sqlite3
import time
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from app import processing
from conftest import make_app, post, register, token, upload


def row(app, video_id):
    conn = sqlite3.connect(app.config["DATABASE"])
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM videos WHERE id=?", (video_id,)).fetchone()
    finally:
        conn.close()


# ----------------------------------------------------------------------------- auth
def test_register_login_logout(client):
    register(client)
    assert client.get("/dashboard").status_code == 200
    post(client, "/logout")
    assert client.get("/dashboard").status_code == 302  # redirected to login
    bad = client.post("/login", data={"csrf_token": token(client), "username": "alice", "password": "nope-nope"})
    assert bad.status_code == 200 and "Wrong username or password" in bad.get_data(as_text=True)
    ok = client.post("/login?next=/dashboard", data={"csrf_token": token(client), "username": "ALICE",
                                                     "password": "correct-horse"})
    assert ok.status_code == 302 and ok.headers["Location"].endswith("/dashboard")


def test_registration_validation(client):
    tok = token(client, "/register")
    for data, msg in [({"username": "a", "password": "longenough", "confirm": "longenough"}, "3-32"),
                      ({"username": "alice", "password": "short", "confirm": "short"}, "at least 8"),
                      ({"username": "alice", "password": "longenough", "confirm": "different1"}, "match")]:
        r = client.post("/register", data={"csrf_token": tok, **data})
        assert r.status_code == 200 and msg in r.get_data(as_text=True)
    register(client)
    r = client.post("/register", data={"csrf_token": token(client, "/register"), "username": "Alice",
                                                       "password": "longenough", "confirm": "longenough"})
    assert "taken" in r.get_data(as_text=True)


def test_csrf_required(client):
    assert client.post("/register", data={"username": "bob", "password": "longenough", "confirm": "longenough"}
                       ).status_code == 400
    register(client)
    assert client.post("/logout").status_code == 400
    assert client.post("/logout", data={"csrf_token": "forged"}).status_code == 400


def test_open_redirect_blocked(client):
    register(client)
    post(client, "/logout")
    r = client.post("/login?next=//evil.example", data={"csrf_token": token(client), "username": "alice",
                                                        "password": "correct-horse"})
    assert r.headers["Location"].endswith("/dashboard")


# ----------------------------------------------------------------------------- upload + processing
def test_upload_transcodes_to_hls(app, client, clip_hd):
    register(client)
    r = upload(client, clip_hd, title="Sunrise", description="first clip")
    assert r.status_code == 201
    vid = r.get_json()["id"]
    v = row(app, vid)
    assert v["status"] == "ready" and v["renditions"] == "720,480,360"
    assert 2.5 < v["duration"] < 3.5 and (v["width"], v["height"]) == (1280, 720) and v["size_bytes"] > 0
    assert not list((app.config["DATA_DIR"] / "uploads").glob("*")), "temporary upload should be removed"

    master = client.get(f"/media/{vid}/master.m3u8")
    assert master.status_code == 200 and master.mimetype == "application/vnd.apple.mpegurl"
    text = master.get_data(as_text=True)
    assert text.startswith("#EXTM3U") and "RESOLUTION=1280x720" in text and "RESOLUTION=640x360" in text
    playlist = client.get(f"/media/{vid}/r720/index.m3u8").get_data(as_text=True)
    assert "#EXT-X-ENDLIST" in playlist and "seg_000.ts" in playlist
    thumb = client.get(f"/media/{vid}/thumb.jpg")
    assert thumb.status_code == 200 and thumb.mimetype == "image/jpeg" and thumb.data[:2] == b"\xff\xd8"

    seg = client.get(f"/media/{vid}/r720/seg_000.ts")
    assert seg.status_code == 200 and seg.mimetype == "video/mp2t" and len(seg.data) > 1000
    part = client.get(f"/media/{vid}/r720/seg_000.ts", headers={"Range": "bytes=0-99"})
    assert part.status_code == 206 and len(part.data) == 100  # seeking works

    assert "Sunrise" in client.get(f"/watch/{vid}").get_data(as_text=True)


def test_small_silent_clip(app, client, clip_small):
    register(client)
    vid = upload(client, clip_small).get_json()["id"]
    v = row(app, vid)
    assert v["status"] == "ready" and v["renditions"] == "240"  # never upscaled


def test_pick_ladder():
    assert [h for h, _ in processing.pick_ladder(2160)] == [1080, 720, 480]
    assert [h for h, _ in processing.pick_ladder(720)] == [720, 480, 360]
    assert [h for h, _ in processing.pick_ladder(100)] == [100]


def test_invalid_uploads_rejected(app, client, tmp_path):
    register(client)
    fake = tmp_path / "notes.mp4"
    fake.write_text("this is not a video")
    r = upload(client, fake)
    assert r.status_code == 400 and "valid video" in r.get_json()["error"]
    exe = tmp_path / "evil.exe"
    exe.write_bytes(b"MZ")
    assert upload(client, exe).status_code == 400
    assert client.post("/upload", headers={"Accept": "application/json"},
                       data={"csrf_token": token(client, "/dashboard")}).status_code == 400
    assert not list((app.config["DATA_DIR"] / "uploads").glob("*"))
    conn = sqlite3.connect(app.config["DATABASE"])
    assert conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0] == 0


def test_upload_requires_login_and_size_limit(tmp_path, clip_hd):
    app = make_app(tmp_path, MAX_CONTENT_LENGTH=10_000)
    c = app.test_client()
    assert c.post("/upload", data={"csrf_token": token(c)}).status_code == 302
    register(c)
    r = upload(c, clip_hd)
    assert r.status_code == 413 and "limited" in r.get_json()["error"]


def test_processing_failure_is_reported(tmp_path, clip_small, monkeypatch):
    app = make_app(tmp_path)
    monkeypatch.setattr(processing, "transcode_hls",
                        lambda *a, **k: (_ for _ in ()).throw(processing.ProcessingError("ffmpeg failed: boom")))
    c = app.test_client()
    register(c)
    vid = upload(c, clip_small).get_json()["id"]
    v = row(app, vid)
    assert v["status"] == "failed" and "boom" in v["error"]
    assert not list((app.config["DATA_DIR"] / "uploads").glob("*"))
    assert "boom" in c.get("/dashboard").get_data(as_text=True)
    assert c.get(f"/api/videos/{vid}/status").get_json()["status"] == "failed"
    assert "Processing failed" in c.get(f"/watch/{vid}").get_data(as_text=True)
    assert c.get(f"/media/{vid}/master.m3u8").status_code == 404


def test_background_worker(tmp_path, clip_small):
    app = make_app(tmp_path, PROCESS_SYNC=False)
    c = app.test_client()
    register(c)
    r = upload(c, clip_small)
    assert r.status_code == 201
    vid = r.get_json()["id"]
    deadline = time.time() + 60
    while time.time() < deadline:
        if c.get(f"/api/videos/{vid}/status").get_json()["status"] != "processing":
            break
        time.sleep(0.3)
    assert c.get(f"/api/videos/{vid}/status").get_json()["status"] == "ready"


def test_unfinished_videos_resume_after_restart(tmp_path, clip_small):
    first = make_app(tmp_path, PROCESS_SYNC=False, TRANSCODE_WORKERS=1)
    first.extensions["executor"].shutdown(wait=True)  # simulate a server that never got to transcode
    c = first.test_client()
    register(c)
    first.extensions["executor"] = type("Dead", (), {"submit": staticmethod(lambda *a, **k: None)})()
    vid = upload(c, clip_small).get_json()["id"]
    assert row(first, vid)["status"] == "processing"
    make_app(tmp_path)  # "restart": startup requeues and (sync mode) finishes it
    assert row(first, vid)["status"] == "ready"


# ----------------------------------------------------------------------------- access control
def test_private_videos_are_private(app, client, clip_small):
    register(client)
    vid = upload(client, clip_small, title="Secret plans", visibility="private").get_json()["id"]
    assert client.get(f"/watch/{vid}").status_code == 200  # owner
    assert "Secret plans" not in client.get("/").get_data(as_text=True)

    anon = app.test_client()
    for url in (f"/watch/{vid}", f"/media/{vid}/master.m3u8", f"/media/{vid}/thumb.jpg"):
        assert anon.get(url).status_code == 404
    other = app.test_client()
    register(other, "bob")
    assert other.get(f"/watch/{vid}").status_code == 404
    assert other.get(f"/api/videos/{vid}/status").status_code == 404
    assert post(other, f"/video/{vid}/delete").status_code == 404
    assert other.get(f"/video/{vid}/edit").status_code == 404

    post(client, f"/video/{vid}/edit", title="Now public", description="", visibility="public")
    assert anon.get(f"/watch/{vid}").status_code == 200
    assert "Now public" in anon.get("/").get_data(as_text=True)


def test_media_path_traversal(client, clip_small):
    register(client)
    vid = upload(client, clip_small).get_json()["id"]
    for bad in ("../../uploads/x", "r240/../../../videohub.db", "..%2f..%2fvideohub.db", "a b", "r240/%00"):
        assert client.get(f"/media/{vid}/{bad}").status_code == 404
    assert client.get("/media/not-an-id/master.m3u8").status_code == 404
    assert client.get("/media/" + "a" * 12 + "/master.m3u8").status_code == 404


# ----------------------------------------------------------------------------- gallery, dashboard, manage
def test_gallery_search_pagination_and_views(tmp_path, clip_small):
    app = make_app(tmp_path, PER_PAGE=2)
    c = app.test_client()
    register(c)
    ids = [upload(c, clip_small, title=t).get_json()["id"] for t in ("Cats", "Dogs", "Cat tricks")]
    home = c.get("/").get_data(as_text=True)
    assert "Cat tricks" in home and "Dogs" in home and "Cats" not in home.split("Older")[0].replace("Cat tricks", "")
    assert "Page 1 of 2" in home
    page2 = c.get("/?page=2").get_data(as_text=True)
    assert "Cats" in page2
    found = c.get("/?q=cat").get_data(as_text=True)
    assert "Cats" in found and "Cat tricks" in found and "Dogs" not in found

    v = ids[0]
    anon = app.test_client()
    anon.get(f"/watch/{v}")
    anon.get(f"/watch/{v}")  # same session: counted once
    app.test_client().get(f"/watch/{v}")  # new session: counted again
    assert row(app, v)["views"] == 2


def test_dashboard_stats_edit_and_delete(app, client, clip_small):
    register(client)
    vid = upload(client, clip_small, title="Original").get_json()["id"]
    dash = client.get("/dashboard").get_data(as_text=True)
    assert "Original" in dash and 'class="badge ready"' in dash

    r = post(client, f"/video/{vid}/edit", title="Renamed", description="desc", visibility="private")
    assert r.status_code == 302
    v = row(app, vid)
    assert (v["title"], v["description"], v["visibility"]) == ("Renamed", "desc", "private")

    storage_dir = app.config["DATA_DIR"] / "storage" / "videos" / vid
    assert storage_dir.is_dir()
    assert post(client, f"/video/{vid}/delete").status_code == 302
    assert row(app, vid) is None and not storage_dir.exists()
    assert client.get(f"/watch/{vid}").status_code == 404


def test_xss_in_title_is_escaped(client, clip_small):
    register(client)
    vid = upload(client, clip_small, title="<script>alert(1)</script>").get_json()["id"]
    for page in ("/", "/dashboard", f"/watch/{vid}"):
        assert "<script>alert(1)</script>" not in client.get(page).get_data(as_text=True)


def test_health(client):
    assert client.get("/health").get_json() == {"status": "ok", "storage": "local"}


# ----------------------------------------------------------------------------- S3
@pytest.fixture()
def aws(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="vh-test")
        yield s3


def test_s3_backend_end_to_end(tmp_path, clip_small, aws):
    app = make_app(tmp_path, STORAGE="s3", S3_BUCKET="vh-test", S3_PREFIX="prod", AWS_REGION="us-east-1")
    c = app.test_client()
    assert c.get("/health").get_json()["storage"] == "s3"
    register(c)
    vid = upload(c, clip_small).get_json()["id"]
    assert row(app, vid)["status"] == "ready"

    keys = {o["Key"] for o in aws.list_objects_v2(Bucket="vh-test")["Contents"]}
    assert {f"prod/videos/{vid}/master.m3u8", f"prod/videos/{vid}/thumb.jpg", f"prod/videos/{vid}/r240/index.m3u8"} <= keys
    head = aws.head_object(Bucket="vh-test", Key=f"prod/videos/{vid}/master.m3u8")
    assert head["ContentType"] == "application/vnd.apple.mpegurl"
    assert not (app.config["DATA_DIR"] / "storage").exists(), "nothing should be stored locally"

    r = c.get(f"/media/{vid}/r240/seg_000.ts")
    assert r.status_code == 302 and "vh-test" in r.headers["Location"] and "Signature" in r.headers["Location"]
    assert f"prod/videos/{vid}/r240/seg_000.ts" in r.headers["Location"]

    anon = app.test_client()  # private video: no redirect (no presigned URL) for strangers
    post(c, f"/video/{vid}/edit", title="x", description="", visibility="private")
    assert anon.get(f"/media/{vid}/master.m3u8").status_code == 404

    post(c, f"/video/{vid}/delete")
    assert aws.list_objects_v2(Bucket="vh-test").get("KeyCount", 0) == 0


def test_s3_requires_bucket(tmp_path):
    with pytest.raises(ValueError):
        make_app(tmp_path, STORAGE="s3", S3_BUCKET="")
    with pytest.raises(ValueError):
        make_app(tmp_path, STORAGE="floppy")
