"""Musical - turn a recording into sheet music and a playable keyboard roll."""

from __future__ import annotations

import logging
import os
import shutil
import threading
import uuid
from pathlib import Path

from flask import (
    Flask,
    Response,
    abort,
    jsonify,
    render_template,
    request,
    send_file,
)
from werkzeug.utils import secure_filename

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
UPLOAD_DIR = DATA_DIR / "uploads"
OUTPUT_DIR = DATA_DIR / "outputs"
CACHE_DIR = DATA_DIR / "cache"

# Public origin, used for canonical URLs, Open Graph tags and the sitemap.
SITE_URL = os.environ.get("MUSICAL_SITE_URL", "https://musical.dailygraces.app").rstrip("/")

MAX_UPLOAD_MB = int(os.environ.get("MUSICAL_MAX_UPLOAD_MB", "400"))
JOB_RETENTION_HOURS = float(os.environ.get("MUSICAL_RETENTION_HOURS", "6"))

# Peak memory scales with the length of the recording at roughly 75 MB per
# minute, so this - not the upload size cap - is what keeps a job inside the
# RAM available. 20 minutes fits comfortably on a 4 GB server; raise it if you
# have more headroom (budget ~75 MB of RAM per extra minute).
MAX_DURATION_MIN = float(os.environ.get("MUSICAL_MAX_DURATION_MIN", "20"))

# Cloudflare Turnstile. Leave the secret unset to disable the challenge, which
# is what local development wants.
TURNSTILE_SITE_KEY = os.environ.get("MUSICAL_TURNSTILE_SITE_KEY", "").strip()
TURNSTILE_SECRET = os.environ.get("MUSICAL_TURNSTILE_SECRET", "").strip()

# Nightly clear-out of uploaded and generated files, local server time.
CLEANUP_HOUR = int(os.environ.get("MUSICAL_CLEANUP_HOUR", "3"))
CLEANUP_MINUTE = int(os.environ.get("MUSICAL_CLEANUP_MINUTE", "0"))

# Set when nginx (or any proxy) sits in front, so client IPs and https are
# read from X-Forwarded-* instead of the proxy's own connection.
TRUST_PROXY = os.environ.get("MUSICAL_TRUST_PROXY", "").lower() in ("1", "true", "yes")

# How many transcriptions one client may start per window. 0 disables it.
RATE_LIMIT = int(os.environ.get("MUSICAL_RATE_LIMIT", "10"))
RATE_WINDOW_MIN = float(os.environ.get("MUSICAL_RATE_WINDOW_MIN", "10"))

ALLOWED_EXTENSIONS = {
    # audio
    ".mp3", ".wav", ".flac", ".ogg", ".oga", ".opus", ".m4a", ".aac", ".wma", ".aiff", ".aif",
    # video
    ".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".flv", ".wmv", ".mpeg", ".mpg", ".3gp",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("musical")

for directory in (UPLOAD_DIR, OUTPUT_DIR, CACHE_DIR):
    directory.mkdir(parents=True, exist_ok=True)

# Must run before cairo touches fontconfig, so the PDF engraver can find the
# music font. See transcribe/fonts.py.
from transcribe import fonts  # noqa: E402

fonts.ensure_music_font(CACHE_DIR)

from transcribe import audio, pitch, ratelimit, turnstile  # noqa: E402
from transcribe.jobs import JobManager, Options  # noqa: E402
from transcribe.ratelimit import SlidingWindowLimiter  # noqa: E402
from transcribe.scheduler import NightlyTask  # noqa: E402

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024

if TRUST_PROXY:
    from werkzeug.middleware.proxy_fix import ProxyFix

    # One proxy hop (nginx). Without this every visitor looks like 127.0.0.1,
    # which would make the IP we hand to Turnstile useless.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

manager = JobManager(UPLOAD_DIR, OUTPUT_DIR)

TURNSTILE_ON = turnstile.is_enabled(TURNSTILE_SECRET)


@app.url_defaults
def _version_static_urls(endpoint: str, values: dict) -> None:
    """Stamp every static URL with the file's mtime.

    Flask serves static files with a four-hour max-age and no revalidation, so
    after a deploy returning visitors keep the previous CSS and JS until it
    expires - the page renders with mismatched styling and nothing about it
    looks like a caching problem. Changing the URL when the file changes makes
    the new asset a different resource, so the browser has to fetch it.
    """
    if endpoint != "static" or "filename" not in values:
        return
    try:
        stamp = (Path(app.static_folder) / values["filename"]).stat().st_mtime
    except OSError:
        return
    values["v"] = int(stamp)


@app.after_request
def _no_store_html(response):
    """Never let a page be reused without asking.

    The HTML carries the versioned asset URLs, so a stale copy of it would go
    on requesting stale assets no matter how they are versioned.
    """
    if response.mimetype == "text/html":
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response

limiter = (
    SlidingWindowLimiter(RATE_LIMIT, RATE_WINDOW_MIN * 60)
    if RATE_LIMIT > 0
    else None
)


def client_key() -> str:
    """Identity the rate limiter counts against.

    Behind a proxy this is only meaningful with MUSICAL_TRUST_PROXY set -
    otherwise every visitor arrives as 127.0.0.1 and one busy user would lock
    out everyone else.
    """
    return request.remote_addr or "unknown"


# --------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------

@app.get("/")
def index():
    return render_template(
        "index.html",
        max_upload_mb=MAX_UPLOAD_MB,
        max_duration_min=int(MAX_DURATION_MIN),
        turnstile_site_key=TURNSTILE_SITE_KEY if TURNSTILE_ON else "",
        site_url=SITE_URL,
    )


@app.get("/robots.txt")
def robots():
    # Job artefacts are per-visitor and expire within hours; keeping crawlers
    # out of them avoids a pile of soft 404s in Search Console.
    body = (
        "User-agent: *\n"
        "Allow: /$\n"
        "Disallow: /api/\n"
        "\n"
        f"Sitemap: {SITE_URL}/sitemap.xml\n"
    )
    return Response(body, mimetype="text/plain")


@app.get("/sitemap.xml")
def sitemap():
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"  <url>\n    <loc>{SITE_URL}/</loc>\n"
        "    <changefreq>weekly</changefreq>\n    <priority>1.0</priority>\n  </url>\n"
        "</urlset>\n"
    )
    return Response(body, mimetype="application/xml")


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------

@app.post("/api/transcribe")
def create_job():
    manager.purge_older_than(JOB_RETENTION_HOURS * 3600)

    # Rate limit before the Turnstile call: this check is local and free,
    # whereas verification is a round trip to Cloudflare.
    if limiter is not None:
        decision = limiter.check(client_key())
        if not decision.allowed:
            window = int(RATE_WINDOW_MIN)
            noun = "transcription" if RATE_LIMIT == 1 else "transcriptions"
            unit = "minute" if window == 1 else "minutes"
            response = jsonify(
                error=(
                    f"You've reached the limit of {RATE_LIMIT} {noun} per "
                    f"{window} {unit}. Please try again in "
                    f"{ratelimit.describe_wait(decision.retry_after)}."
                ),
                retryAfter=decision.retry_after,
                rateLimited=True,
            )
            response.headers["Retry-After"] = str(decision.retry_after)
            log.info("rate limited %s", client_key())
            return response, 429

    # Challenge next: everything past this point costs CPU or disk.
    if TURNSTILE_ON:
        ok, message = turnstile.verify(
            request.form.get("cf-turnstile-response"),
            TURNSTILE_SECRET,
            remote_ip=request.remote_addr,
        )
        if not ok:
            return jsonify(error=message, turnstile=True), 403

    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return jsonify(error="Choose an audio or video file to transcribe."), 400

    filename = secure_filename(upload.filename) or "upload"
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        return jsonify(
            error=f"'{suffix or 'that file type'}' isn't supported. "
                  "Upload a common audio or video file such as MP3, WAV, M4A, MP4 or MOV."
        ), 400

    staging = UPLOAD_DIR / uuid.uuid4().hex
    staging.mkdir(parents=True, exist_ok=True)
    source = staging / f"source{suffix}"
    upload.save(source)

    def reject(message: str, status: int = 400):
        shutil.rmtree(staging, ignore_errors=True)
        return jsonify(error=message), status

    if source.stat().st_size == 0:
        return reject("That file is empty.")

    # Probe here rather than inside the job: ffprobe is quick, and it means an
    # over-long or unreadable file is refused immediately instead of occupying
    # a worker first. The job reuses this result.
    try:
        info = audio.probe(source, max_duration_seconds=MAX_DURATION_MIN * 60)
    except audio.MediaError as exc:
        return reject(str(exc))

    options = Options.from_form(request.form, upload.filename)
    job = manager.submit(source, upload.filename, options, info)
    return jsonify(job.as_dict()), 202


@app.get("/api/jobs/<job_id>")
def job_status(job_id: str):
    job = manager.get(job_id)
    if job is None:
        return jsonify(error="That transcription has expired or never existed."), 404
    return jsonify(job.as_dict())


@app.get("/api/jobs/<job_id>/media/<path:name>")
def job_media(job_id: str, name: str):
    return _send_artifact(job_id, name, as_attachment=False)


@app.get("/api/jobs/<job_id>/pages/<path:name>")
def job_page(job_id: str, name: str):
    return _send_artifact(job_id, name, as_attachment=False)


@app.get("/api/jobs/<job_id>/sheet.pdf")
def job_pdf(job_id: str):
    job = manager.get(job_id)
    title = (job.result or {}).get("title", "sheet") if job else "sheet"
    return _send_artifact(
        job_id, "sheet.pdf", as_attachment=False, download_name=f"{title} - sheet music.pdf"
    )


@app.get("/api/jobs/<job_id>/transcription.mid")
def job_midi(job_id: str):
    job = manager.get(job_id)
    title = (job.result or {}).get("title", "transcription") if job else "transcription"
    return _send_artifact(
        job_id, "transcription.mid", as_attachment=True, download_name=f"{title}.mid"
    )


@app.get("/api/jobs/<job_id>/score.musicxml")
def job_musicxml(job_id: str):
    job = manager.get(job_id)
    title = (job.result or {}).get("title", "score") if job else "score"
    return _send_artifact(
        job_id, "score.musicxml", as_attachment=True, download_name=f"{title}.musicxml"
    )


def _send_artifact(job_id: str, name: str, *, as_attachment: bool, download_name=None):
    # secure_filename would mangle the extension-bearing names we generate, so
    # validate by resolving inside the job directory instead.
    root = manager.output_dir(job_id).resolve()
    try:
        target = (root / name).resolve()
        target.relative_to(root)
    except (ValueError, OSError):
        abort(404)

    if not target.is_file():
        abort(404)

    return send_file(
        target,
        as_attachment=as_attachment,
        download_name=download_name,
        conditional=True,
    )


@app.get("/api/health")
def health():
    # activeJobs lets a deploy script wait for in-flight transcriptions to
    # finish instead of killing them on restart.
    return jsonify(status="ok", activeJobs=manager.active_job_count())


@app.errorhandler(413)
def too_large(_):
    return jsonify(
        error=f"That file is larger than the {MAX_UPLOAD_MB} MB limit. "
              "Trim the clip or export it at a lower bitrate."
    ), 413


@app.errorhandler(500)
def server_error(exc):
    log.exception("unhandled error", exc_info=exc)
    return jsonify(error="Something went wrong on the server."), 500


def _startup_checks() -> None:
    try:
        audio.ensure_ffmpeg()
    except audio.MediaError as exc:
        log.error("%s", exc)

    if TURNSTILE_ON:
        log.info("Turnstile enabled; uploads require a challenge token")
    else:
        log.warning(
            "Turnstile is DISABLED (MUSICAL_TURNSTILE_SECRET unset) - uploads are open"
        )

    if limiter is not None:
        log.info(
            "Rate limit: %d transcriptions per %g minutes per client",
            RATE_LIMIT, RATE_WINDOW_MIN,
        )
        if not TRUST_PROXY:
            log.warning(
                "MUSICAL_TRUST_PROXY is off - if a proxy sits in front, every "
                "visitor looks like one client and they will share the limit"
            )
    else:
        log.warning("Rate limiting is DISABLED (MUSICAL_RATE_LIMIT=0)")

    NightlyTask(
        lambda: manager.sweep_disk(),
        hour=CLEANUP_HOUR,
        minute=CLEANUP_MINUTE,
        name="nightly-cleanup",
    ).start()

    threading.Thread(target=pitch.warm_up, name="warmup", daemon=True).start()


_startup_checks()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    log.info("Musical is running at http://127.0.0.1:%d", port)
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=port, debug=False, threaded=True)
