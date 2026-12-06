"""Storage backends for processed video files (HLS playlists, segments, thumbnails).

* LocalStorage - files under DATA_DIR/storage, served by Flask (HTTP Range supported).
* S3Storage    - files in an S3 bucket; the app answers media requests with a short-lived
                 presigned-URL redirect, so video bytes never pass through the web server.
"""
from __future__ import annotations

import shutil
from pathlib import Path

from flask import redirect, send_from_directory

CONTENT_TYPES = {
    ".m3u8": "application/vnd.apple.mpegurl",
    ".ts": "video/mp2t",
    ".jpg": "image/jpeg",
    ".mp4": "video/mp4",
}


def content_type(key: str) -> str:
    return CONTENT_TYPES.get(Path(key).suffix.lower(), "application/octet-stream")


def cache_seconds(key: str) -> int:
    return 60 if key.endswith(".m3u8") else 86400


class LocalStorage:
    name = "local"

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def put_file(self, src: Path, key: str) -> None:
        dest = self.root / key
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)

    def delete_prefix(self, prefix: str) -> None:
        shutil.rmtree(self.root / prefix, ignore_errors=True)

    def exists(self, key: str) -> bool:
        return (self.root / key).is_file()

    def serve(self, key: str):
        # send_from_directory rejects path traversal and honours Range / If-Modified-Since.
        return send_from_directory(self.root, key, mimetype=content_type(key), conditional=True,
                                   max_age=cache_seconds(key))


class S3Storage:
    name = "s3"

    def __init__(self, bucket: str, prefix: str = "", region: str | None = None,
                 endpoint_url: str | None = None, expires: int = 3600):
        import boto3  # imported lazily so local-only installs don't need it

        if not bucket:
            raise ValueError("S3_BUCKET is required when STORAGE=s3")
        self.bucket, self.expires = bucket, expires
        self.prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
        self.client = boto3.client("s3", region_name=region, endpoint_url=endpoint_url)

    def _k(self, key: str) -> str:
        return self.prefix + key

    def put_file(self, src: Path, key: str) -> None:
        self.client.upload_file(str(src), self.bucket, self._k(key),
                                ExtraArgs={"ContentType": content_type(key)})

    def delete_prefix(self, prefix: str) -> None:
        paginator = self.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=self._k(prefix)):
            objs = [{"Key": o["Key"]} for o in page.get("Contents", [])]
            if objs:
                self.client.delete_objects(Bucket=self.bucket, Delete={"Objects": objs})

    def exists(self, key: str) -> bool:
        from botocore.exceptions import ClientError
        try:
            self.client.head_object(Bucket=self.bucket, Key=self._k(key))
            return True
        except ClientError:
            return False

    def serve(self, key: str):
        url = self.client.generate_presigned_url(
            "get_object", Params={"Bucket": self.bucket, "Key": self._k(key)}, ExpiresIn=self.expires)
        resp = redirect(url, code=302)
        resp.headers["Cache-Control"] = f"private, max-age={min(self.expires // 2, 1800)}"
        return resp


def build_storage(cfg) -> LocalStorage | S3Storage:
    if cfg["STORAGE"] == "s3":
        return S3Storage(cfg["S3_BUCKET"], cfg.get("S3_PREFIX", ""), cfg.get("AWS_REGION"),
                         cfg.get("S3_ENDPOINT_URL"))
    if cfg["STORAGE"] != "local":
        raise ValueError(f"STORAGE must be 'local' or 's3', got {cfg['STORAGE']!r}")
    return LocalStorage(Path(cfg["DATA_DIR"]) / "storage")
