# VideoHub: upload, stream and manage videos

A small video platform. Users sign up, upload videos, and manage them from a dashboard. Each upload is transcoded
by **FFmpeg** into an adaptive **HLS** stream (up to 3 qualities), stored locally or in **AWS S3**, and played in the
browser with automatic quality switching. Metadata lives in **SQLite**.

**Stack:** Python 3.10+, Flask, FFmpeg/ffprobe, boto3 (S3), SQLite, hls.js (player, loaded from a CDN).

## Quick start

Requires `ffmpeg` and `ffprobe` on your PATH (`apt install ffmpeg` / `brew install ffmpeg`).

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
SECRET_KEY=change-me flask --app "app:create_app()" run --debug     # http://127.0.0.1:5000
pytest -q                                                            # 20 tests, needs ffmpeg
```

Sign up, open **Dashboard**, upload a clip, and watch the status go *processing → ready*.

## Features

| Area | What you get |
|---|---|
| Accounts | Register / log in (hashed passwords), CSRF protection on every POST, session cookies `HttpOnly` + `SameSite=Lax` |
| Upload | Progress bar, type + size validation, ffprobe check that the file really contains video |
| Processing | Background FFmpeg worker: H.264/AAC HLS ladder (1080/720/480/360p, never upscaled, max 3 rungs), thumbnail, duration |
| Streaming | `master.m3u8` adaptive playlist, 6 s segments, HTTP Range requests, quality picker, Safari native HLS |
| Dashboard | Totals (videos, views, storage), per-video status, edit title/description/visibility, copy link, delete |
| Sharing | Public videos appear in the home gallery (search + pagination); private videos are visible to the owner only |
| Resilience | Failed jobs show the FFmpeg error; videos left "processing" by a restart are resumed |

## Architecture

```
browser ──upload──► Flask ──ffprobe check──► uploads/<id>.mp4 ──► worker thread (FFmpeg)
   ▲                  │ SQLite (users, videos)                          │ HLS + thumb
   │ hls.js           ▼                                                 ▼
   └──── /media/<id>/master.m3u8 ◄──── Storage: local folder  or  S3 bucket (presigned redirect)
```

Storage layout: `videos/<id>/master.m3u8`, `videos/<id>/r720/index.m3u8` + `seg_000.ts…`, `videos/<id>/thumb.jpg`.
The original upload is deleted once processing finishes (keep it if you need downloads; see `processing.py`).

| File | Role |
|---|---|
| `app/__init__.py` | App factory, config, CSRF, error pages |
| `app/views.py` | All routes |
| `app/processing.py` | ffprobe / FFmpeg pipeline, worker queue, restart recovery |
| `app/storage.py` | `LocalStorage` and `S3Storage` |
| `app/db.py` | SQLite schema + helpers |
| `app/templates`, `app/static` | UI |

## Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `SECRET_KEY` | insecure dev value | **Set this in production** (signs sessions) |
| `DATA_DIR` | `./data` | SQLite file, temporary uploads, local media |
| `STORAGE` | `local` | `local` or `s3` |
| `S3_BUCKET`, `S3_PREFIX`, `AWS_REGION`, `S3_ENDPOINT_URL` | | S3 settings (`S3_ENDPOINT_URL` for MinIO/R2) |
| `MAX_UPLOAD_MB` | `500` | Upload size limit |
| `TRANSCODE_WORKERS` | `1` | Parallel FFmpeg jobs |
| `FFMPEG_PRESET` | `veryfast` | x264 preset (slower = smaller files) |
| `TRANSCODE_TIMEOUT` | `3600` | Seconds before a job is killed |
| `COOKIE_SECURE` | off | Set `1` when served over HTTPS |

## Using S3

```bash
pip install boto3
export STORAGE=s3 S3_BUCKET=my-video-bucket AWS_REGION=ap-south-1 SECRET_KEY=...
# credentials: IAM role, or AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY
```

1. Keep the bucket **private** (block public access). The app redirects each media request to a presigned URL that
   expires after an hour, after checking that the viewer is allowed to see the video.
2. IAM permissions needed: `s3:PutObject`, `s3:GetObject`, `s3:DeleteObject`, `s3:ListBucket` on the bucket.
3. Because the player fetches segments from S3 directly, add a **CORS rule** to the bucket:
   ```json
   [{"AllowedMethods": ["GET", "HEAD"], "AllowedOrigins": ["https://your-site.example"],
     "AllowedHeaders": ["*"], "ExposeHeaders": ["Content-Length", "Content-Range"], "MaxAgeSeconds": 3000}]
   ```

## Deploy

```bash
docker build -t videohub .
docker run -p 8000:8000 -e SECRET_KEY=... -e COOKIE_SECURE=1 -v $PWD/vh-data:/data videohub
```
The container runs gunicorn with **one worker process and several threads**. This is deliberate: the transcode queue
lives inside the process. Put it behind HTTPS (nginx, Caddy, a load balancer) and raise the proxy's
upload-size and timeout limits to match `MAX_UPLOAD_MB`.

## Limitations and next steps
- The job queue is in-process. For many users or several servers, move `processing.submit` to Celery/RQ/SQS.
- SQLite suits a single server. Use PostgreSQL if you scale out.
- No rate limiting on login/upload and no email verification, so add them before opening to the public.
- Videos you serve to the public are your responsibility: consider moderation, size quotas per user and a takedown flow.
- hls.js is loaded from jsDelivr; vendor it into `app/static` for offline or locked-down deployments.
- The test suite exercises real FFmpeg and a mocked S3 (moto). The browser player (hls.js) has not been run in a real
  browser here, only verified by decoding the served streams with FFmpeg.
