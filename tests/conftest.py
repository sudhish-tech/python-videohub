import re
import subprocess
from pathlib import Path

import pytest

from app import create_app


def _make_clip(path: Path, size: str, seconds: int, audio: bool) -> Path:
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc=duration={seconds}:size={size}:rate=24"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "aac"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-shortest", str(path)]
    subprocess.run(cmd, check=True)
    return path


@pytest.fixture(scope="session")
def clip_hd(tmp_path_factory):
    """3 s, 1280x720, with audio -> should produce 720/480/360 renditions."""
    return _make_clip(tmp_path_factory.mktemp("clips") / "hd.mp4", "1280x720", 3, True)


@pytest.fixture(scope="session")
def clip_small(tmp_path_factory):
    """2 s, 320x240, no audio track."""
    return _make_clip(tmp_path_factory.mktemp("clips") / "small.mp4", "320x240", 2, False)


def make_app(tmp_path, **cfg):
    base = {"TESTING": True, "SECRET_KEY": "test", "DATA_DIR": tmp_path / "data", "PROCESS_SYNC": True,
            "FFMPEG_PRESET": "ultrafast"}
    return create_app({**base, **cfg})


@pytest.fixture()
def app(tmp_path):
    return make_app(tmp_path)


@pytest.fixture()
def client(app):
    return app.test_client()


def token(client, path="/login") -> str:
    html = client.get(path).get_data(as_text=True)
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def register(client, username="alice", password="correct-horse"):
    r = client.post("/register", data={"csrf_token": token(client, "/register"), "username": username,
                                       "password": password, "confirm": password})
    assert r.status_code == 302, r.get_data(as_text=True)
    return r


def upload(client, path, title="My clip", visibility="public", name=None, description=""):
    tok = token(client, "/dashboard")
    with open(path, "rb") as fh:
        return client.post("/upload", headers={"Accept": "application/json"}, content_type="multipart/form-data",
                           data={"csrf_token": tok, "title": title, "visibility": visibility,
                                 "description": description, "file": (fh, name or Path(path).name)})


def post(client, url, page="/dashboard", **data):
    return client.post(url, data={"csrf_token": token(client, page), **data})
