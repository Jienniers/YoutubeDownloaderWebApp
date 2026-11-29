"""
Main Flask routes and application logic for YouTube Downloader.

This module contains all the Flask routes, request handling,
and integration between frontend and backend services.
"""

import logging
import os
import re
import tempfile
import threading
import time
import uuid
import zipfile
from urllib.parse import parse_qs, urlparse

from flask import Blueprint, jsonify, render_template, request, send_file, session
from werkzeug.utils import secure_filename

from .services.youtube_service import YouTubeService
from .utils.helpers import format_video_length

# Setup logger
logger = logging.getLogger(__name__)

main_bp = Blueprint("main", __name__)
_jobs = {}
_jobs_lock = threading.Lock()
_bulk_sessions = {}
ENABLE_BULK_DOWNLOAD = True  # Set to False to hide and disable bulk downloads.
BULK_HEARTBEAT_TIMEOUT_SECONDS = 120


def _is_youtube_video_url(url):
    try:
        parsed = urlparse(url.strip())
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or parsed.username or parsed.password:
            return False
        allowed_hosts = {
            "youtube.com",
            "www.youtube.com",
            "m.youtube.com",
            "music.youtube.com",
            "youtu.be",
            "www.youtu.be",
        }
        if host not in allowed_hosts:
            return False
        if host.endswith("youtu.be"):
            video_id = parsed.path.strip("/").split("/")[0]
        elif parsed.path == "/watch":
            video_id = parse_qs(parsed.query).get("v", [""])[0]
        else:
            parts = parsed.path.strip("/").split("/")
            video_id = (
                parts[1]
                if len(parts) == 2 and parts[0] in {"shorts", "live", "embed"}
                else ""
            )
        return bool(re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id))
    except (AttributeError, ValueError):
        return False


def _run_video_job(job_id, url, resolution):
    with _jobs_lock:
        job = _jobs[job_id]
        job["status"] = "processing"
    try:
        if _job_cancelled(job_id):
            _mark_job_cancelled(job_id)
            return
        service = YouTubeService()
        info = service.get_video_info(url)
        if not info:
            raise RuntimeError("Could not read video information")
        if resolution == "best":
            available_resolutions = service.get_video_resolutions(url)
            if not available_resolutions:
                raise RuntimeError("No downloadable video resolutions were found")
            resolution = available_resolutions[0]
        if _job_cancelled(job_id):
            _mark_job_cancelled(job_id)
            return
        with _jobs_lock:
            _jobs[job_id]["title"] = info.title
        buffer = service.download_video_to_buffer(
            url,
            resolution,
            progress_callback=lambda percent: _update_progress(job_id, percent),
            cancel_check=lambda: _job_cancelled(job_id),
        )
        if not buffer:
            if _job_cancelled(job_id):
                _mark_job_cancelled(job_id)
                return
            raise RuntimeError("Video processing failed")
        with _jobs_lock:
            if _jobs[job_id]["cancel_event"].is_set():
                _jobs[job_id].update(status="cancelled", progress=0)
                if _jobs[job_id].get("orphaned"):
                    _jobs.pop(job_id, None)
                return
            _jobs[job_id].update(
                status="complete",
                progress=100,
                buffer=buffer,
                filename=f"{info.title}.mp4",
                mimetype="video/mp4",
            )
    except Exception as error:
        logger.exception("Video job %s failed", job_id)
        with _jobs_lock:
            _jobs[job_id].update(status="error", error=str(error))


def _run_audio_job(job_id, url):
    with _jobs_lock:
        _jobs[job_id]["status"] = "processing"
    try:
        if _job_cancelled(job_id):
            _mark_job_cancelled(job_id)
            return
        service = YouTubeService()
        info = service.get_video_info(url)
        if not info:
            raise RuntimeError("Could not read video information")
        if _job_cancelled(job_id):
            _mark_job_cancelled(job_id)
            return
        with _jobs_lock:
            _jobs[job_id]["title"] = info.title
        buffer = service.download_audio_to_buffer(
            url,
            progress_callback=lambda percent: _update_progress(job_id, percent),
            cancel_check=lambda: _job_cancelled(job_id),
        )
        if not buffer:
            if _job_cancelled(job_id):
                _mark_job_cancelled(job_id)
                return
            raise RuntimeError("Audio processing failed")
        with _jobs_lock:
            if _jobs[job_id]["cancel_event"].is_set():
                _jobs[job_id].update(status="cancelled", progress=0)
                if _jobs[job_id].get("orphaned"):
                    _jobs.pop(job_id, None)
                return
            _jobs[job_id].update(
                status="complete",
                progress=100,
                buffer=buffer,
                filename=f"{info.title}.mp3",
                mimetype="audio/mpeg",
            )
    except Exception as error:
        logger.exception("Audio job %s failed", job_id)
        with _jobs_lock:
            _jobs[job_id].update(status="error", error=str(error))


def _job_cancelled(job_id):
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job or job["cancel_event"].is_set():
            return True
        bulk_id = job.get("bulk_id")
        bulk = _bulk_sessions.get(bulk_id) if bulk_id else None
        stale = bool(
            bulk
            and time.monotonic() - bulk["last_heartbeat"]
            > BULK_HEARTBEAT_TIMEOUT_SECONDS
        )
        if bulk and (bulk["cancelled"] or stale):
            bulk["cancelled"] = True
            job["cancel_event"].set()
            if stale:
                job["orphaned"] = True
                archive_path = bulk.get("archive_path")
                _bulk_sessions.pop(bulk_id, None)
                if archive_path:
                    try:
                        os.remove(archive_path)
                    except OSError:
                        pass
        return job["cancel_event"].is_set()


def _mark_job_cancelled(job_id):
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job:
            job.update(status="cancelled", progress=0)
            if job.get("orphaned"):
                _jobs.pop(job_id, None)


def _claim_bulk_job(payload, job_id):
    bulk_id = payload.get("bulkId")
    if not bulk_id:
        return None, None
    if not ENABLE_BULK_DOWNLOAD or not _is_youtube_video_url(payload.get("url", "")):
        return None, (
            jsonify(error="Bulk downloads require a valid YouTube video link."),
            400,
        )
    with _jobs_lock:
        bulk = _bulk_sessions.get(bulk_id)
        if not bulk or bulk["cancelled"] or bulk["completed"] >= bulk["total"]:
            return None, (jsonify(error="This bulk download is no longer active."), 409)
        bulk["last_heartbeat"] = time.monotonic()
        bulk["active_job_id"] = job_id
    return bulk_id, None


def _is_phone_user():
    return request.headers.get("Sec-CH-UA-Mobile") == "?1" or bool(
        re.search(
            r"iPhone|iPod|Android.*Mobile|Windows Phone|IEMobile|BlackBerry|Opera Mini",
            request.user_agent.string,
            re.IGNORECASE,
        )
    )


@main_bp.route("/api/bulk-download", methods=["POST"])
def create_bulk_download():
    if not ENABLE_BULK_DOWNLOAD:
        return jsonify(error="Bulk downloads are disabled."), 404
    if _is_phone_user():
        return (
            jsonify(error="Bulk downloads are available on desktop browsers only."),
            403,
        )
    payload = request.get_json(silent=True) or {}
    try:
        total = int(payload.get("total", 0))
    except (TypeError, ValueError):
        total = 0
    mode = payload.get("mode")
    if total < 1 or total > 1000 or mode not in {"individual", "zip"}:
        message = "Choose a valid download mode and include 1 to 1000 " "valid links."
        return (
            jsonify(error=message),
            400,
        )
    archive_path = None
    if mode == "zip":
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as archive:
            archive_path = archive.name
    bulk_id = uuid.uuid4().hex
    with _jobs_lock:
        _bulk_sessions[bulk_id] = {
            "mode": mode,
            "total": total,
            "completed": 0,
            "succeeded": 0,
            "cancelled": False,
            "last_heartbeat": time.monotonic(),
            "active_job_id": None,
            "archive_path": archive_path,
            "completed_job_ids": set(),
            "pending_skip_requests": {},
        }
    return jsonify(bulkId=bulk_id, total=total), 201


@main_bp.route("/api/bulk-download/<bulk_id>/heartbeat", methods=["POST"])
def bulk_download_heartbeat(bulk_id):
    with _jobs_lock:
        bulk = _bulk_sessions.get(bulk_id)
        if not bulk or bulk["cancelled"]:
            return jsonify(error="Bulk download is no longer active."), 410
        bulk["last_heartbeat"] = time.monotonic()
    return jsonify(status="active")


@main_bp.route("/api/bulk-download/<bulk_id>/cancel", methods=["POST"])
def cancel_bulk_download(bulk_id):
    with _jobs_lock:
        bulk = _bulk_sessions.pop(bulk_id, None)
        if not bulk:
            return jsonify(status="finished"), 200
        bulk["cancelled"] = True
        active_job = _jobs.get(bulk.get("active_job_id"))
        if active_job:
            active_job["cancel_event"].set()
            active_job["status"] = "cancelling"
            active_job["orphaned"] = True
        archive_path = bulk.get("archive_path")
    if archive_path:
        try:
            os.remove(archive_path)
        except OSError:
            pass
    return jsonify(status="cancelling"), 202


@main_bp.route("/api/bulk-download/<bulk_id>/items/<job_id>/complete", methods=["POST"])
def complete_bulk_download_item(bulk_id, job_id):
    with _jobs_lock:
        bulk = _bulk_sessions.get(bulk_id)
        job = _jobs.get(job_id)
        if not bulk or bulk["cancelled"]:
            return jsonify(error="Bulk download item is no longer active."), 409
        if job_id in bulk["completed_job_ids"]:
            return jsonify(
                completed=bulk["completed"],
                total=bulk["total"],
                succeeded=bulk["succeeded"],
                mode=bulk["mode"],
            )
        if bulk["active_job_id"] != job_id:
            return jsonify(error="Bulk download item is no longer active."), 409
        if bulk["mode"] == "zip":
            if not job or job["status"] != "complete" or job.get("bulk_id") != bulk_id:
                return (
                    jsonify(error="The processed file is not ready for the archive."),
                    409,
                )
            try:
                safe_name = secure_filename(job["filename"]) or (
                    f"video-{bulk['succeeded'] + 1}.mp4"
                )
                archive_name = f"{bulk['succeeded'] + 1:03d}_{safe_name}"
                with zipfile.ZipFile(
                    bulk["archive_path"], "a", compression=zipfile.ZIP_DEFLATED
                ) as archive:
                    archive.writestr(archive_name, job["buffer"].getvalue())
            except (OSError, zipfile.BadZipFile) as error:
                logger.exception("Could not add bulk download item to ZIP")
                return jsonify(error=str(error)), 500
            _jobs.pop(job_id, None)
        bulk["completed"] += 1
        bulk["succeeded"] += 1
        bulk["completed_job_ids"].add(job_id)
        bulk["active_job_id"] = None
        bulk["last_heartbeat"] = time.monotonic()
        result = {
            "completed": bulk["completed"],
            "total": bulk["total"],
            "succeeded": bulk["succeeded"],
            "mode": bulk["mode"],
        }
        if bulk["mode"] == "individual" and bulk["completed"] >= bulk["total"]:
            _bulk_sessions.pop(bulk_id, None)
    return jsonify(result)


@main_bp.route("/api/bulk-download/<bulk_id>/items/<job_id>/skip", methods=["POST"])
def skip_bulk_download_item(bulk_id, job_id):
    is_pending = job_id.startswith("pending-")
    with _jobs_lock:
        bulk = _bulk_sessions.get(bulk_id)
        if not bulk or bulk["cancelled"]:
            return jsonify(error="Bulk download is no longer active."), 410
        if job_id in bulk["completed_job_ids"]:
            return jsonify(
                completed=bulk["completed"],
                total=bulk["total"],
                succeeded=bulk["succeeded"],
                mode=bulk["mode"],
            )
        if not is_pending and bulk["active_job_id"] not in {None, job_id}:
            return jsonify(error="Another bulk item is currently active."), 409
        if not is_pending:
            job = _jobs.get(job_id)
            if job and job["status"] not in {"complete", "error", "cancelled"}:
                job["cancel_event"].set()
            _jobs.pop(job_id, None)
        elif bulk["active_job_id"]:
            job = _jobs.get(bulk["active_job_id"])
            if job:
                job["cancel_event"].set()
                job["orphaned"] = True
        bulk["completed"] += 1
        bulk["completed_job_ids"].add(job_id)
        if job_id != "pending":
            bulk["completed_job_ids"].add(job_id)
        bulk["active_job_id"] = None
        bulk["last_heartbeat"] = time.monotonic()
        result = {
            "completed": bulk["completed"],
            "total": bulk["total"],
            "succeeded": bulk["succeeded"],
            "mode": bulk["mode"],
        }
        if bulk["mode"] == "individual" and bulk["completed"] >= bulk["total"]:
            _bulk_sessions.pop(bulk_id, None)
        elif (
            bulk["mode"] == "zip"
            and bulk["completed"] >= bulk["total"]
            and bulk["succeeded"] == 0
        ):
            archive_path = bulk.get("archive_path")
            _bulk_sessions.pop(bulk_id, None)
            if archive_path:
                try:
                    os.remove(archive_path)
                except OSError:
                    pass
    return jsonify(result)


@main_bp.route("/api/bulk-download/<bulk_id>/skip-pending", methods=["POST"])
def skip_pending_bulk_items(bulk_id):
    payload = request.get_json(silent=True) or {}
    request_id = payload.get("requestId")
    try:
        count = int(payload.get("count", 0))
    except (TypeError, ValueError):
        count = 0
    with _jobs_lock:
        bulk = _bulk_sessions.get(bulk_id)
        if not bulk or bulk["cancelled"]:
            return jsonify(error="Bulk download is no longer active."), 410
        if request_id in bulk["pending_skip_requests"]:
            return jsonify(bulk["pending_skip_requests"][request_id])
        active_count = 1 if bulk["active_job_id"] else 0
        remaining_pending = bulk["total"] - bulk["completed"] - active_count
        if count < 1 or count > remaining_pending:
            return (
                jsonify(error="The requested queue items are no longer pending."),
                409,
            )
        bulk["completed"] += count
        bulk["last_heartbeat"] = time.monotonic()
        result = {
            "completed": bulk["completed"],
            "total": bulk["total"],
            "succeeded": bulk["succeeded"],
            "mode": bulk["mode"],
        }
        if request_id:
            bulk["pending_skip_requests"][request_id] = result
        if bulk["mode"] == "individual" and bulk["completed"] >= bulk["total"]:
            _bulk_sessions.pop(bulk_id, None)
        elif (
            bulk["mode"] == "zip"
            and bulk["completed"] >= bulk["total"]
            and bulk["succeeded"] == 0
        ):
            archive_path = bulk.get("archive_path")
            _bulk_sessions.pop(bulk_id, None)
            if archive_path:
                try:
                    os.remove(archive_path)
                except OSError:
                    pass
    return jsonify(result)


@main_bp.route("/api/bulk-download/<bulk_id>/file")
def download_bulk_archive(bulk_id):
    with _jobs_lock:
        bulk = _bulk_sessions.get(bulk_id)
        if (
            not bulk
            or bulk["cancelled"]
            or bulk["mode"] != "zip"
            or bulk["completed"] < bulk["total"]
            or not bulk["succeeded"]
        ):
            message = (
                "The ZIP archive is not ready or contains no successful " "downloads."
            )
            return (
                jsonify(error=message),
                409,
            )
        archive_path = bulk["archive_path"]
    response = send_file(
        archive_path,
        as_attachment=True,
        download_name="youtube-videos.zip",
        mimetype="application/zip",
    )

    def discard_archive():
        try:
            os.remove(archive_path)
        except OSError:
            pass
        with _jobs_lock:
            _bulk_sessions.pop(bulk_id, None)

    response.call_on_close(discard_archive)
    return response


def _update_progress(job_id, percent):
    with _jobs_lock:
        if job_id in _jobs:
            _jobs[job_id]["progress"] = round(percent)


@main_bp.route("/api/video-download", methods=["POST"])
def start_video_download():
    payload = request.get_json(silent=True) or {}
    url, resolution = payload.get("url"), payload.get("resolution")
    if not url or not resolution:
        return jsonify(error="A video URL and resolution are required."), 400
    job_id = uuid.uuid4().hex
    bulk_id, error_response = _claim_bulk_job(payload, job_id)
    if error_response:
        return error_response
    with _jobs_lock:
        _jobs[job_id] = {
            "status": "queued",
            "progress": 0,
            "buffer": None,
            "cancel_event": threading.Event(),
            "bulk_id": bulk_id,
        }
    threading.Thread(
        target=_run_video_job, args=(job_id, url, resolution), daemon=True
    ).start()
    return jsonify(jobId=job_id), 202


@main_bp.route("/api/video-download/<job_id>/cancel", methods=["POST"])
@main_bp.route("/api/audio-download/<job_id>/cancel", methods=["POST"])
def cancel_video_download(job_id):
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            return jsonify(error="Download job not found."), 404
        if job["status"] in {"complete", "error", "cancelled"}:
            return jsonify(status=job["status"]), 409
        job["cancel_event"].set()
        job["status"] = "cancelling"
    return jsonify(status="cancelling"), 202


@main_bp.route("/api/audio-download", methods=["POST"])
def start_audio_download():
    payload = request.get_json(silent=True) or {}
    url = payload.get("url")
    if not url:
        return jsonify(error="A video URL is required."), 400
    job_id = uuid.uuid4().hex
    bulk_id, error_response = _claim_bulk_job(payload, job_id)
    if error_response:
        return error_response
    with _jobs_lock:
        _jobs[job_id] = {
            "status": "queued",
            "progress": 0,
            "buffer": None,
            "cancel_event": threading.Event(),
            "bulk_id": bulk_id,
        }
    threading.Thread(target=_run_audio_job, args=(job_id, url), daemon=True).start()
    return jsonify(jobId=job_id), 202


@main_bp.route("/api/video-info", methods=["POST"])
def video_info():
    payload = request.get_json(silent=True) or {}
    url = payload.get("url", "")
    if not url.lower().startswith("https://"):
        return jsonify(error="Enter a valid HTTPS video URL."), 400
    service = YouTubeService()
    info = service.get_video_info(url)
    if not info:
        return jsonify(error="Could not fetch video information."), 400
    session["stored_url"] = url
    return jsonify(
        title=info.title,
        thumbnail=info.thumbnail_url,
        length=format_video_length(info.length),
        resolutions=service.get_video_resolutions(url),
    )


@main_bp.route("/api/video-download/<job_id>")
@main_bp.route("/api/audio-download/<job_id>")
def video_download_status(job_id):
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            return jsonify(error="Download job not found."), 404
        bulk_id = job.get("bulk_id")
        if bulk_id in _bulk_sessions:
            _bulk_sessions[bulk_id]["last_heartbeat"] = time.monotonic()
        return jsonify(
            status=job["status"],
            progress=job["progress"],
            title=job.get("title", ""),
            error=job.get("error", ""),
        )


@main_bp.route("/api/video-download/<job_id>/file")
@main_bp.route("/api/audio-download/<job_id>/file")
def video_download_file(job_id):
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job or job["status"] != "complete":
            return jsonify(error="The video is not ready yet."), 409
        buffer, filename = job["buffer"], job["filename"]
        mimetype = job.get("mimetype", "video/mp4")
    response = send_file(
        buffer, as_attachment=True, download_name=filename, mimetype=mimetype
    )

    def discard_job():
        with _jobs_lock:
            _jobs.pop(job_id, None)

    response.call_on_close(discard_job)
    return response


@main_bp.route("/", methods=["GET", "POST"])
def home():
    """Handle the main page and all user interactions."""
    # Initialize session variables
    session["thumbnail"] = ""
    session["title"] = ""
    session["visibility"] = "hidden"
    session["resolutions"] = ""
    session["videoLength"] = ""

    if request.method == "POST":
        url_text = request.form.get("search_url", "")

        # Handle search functionality
        if "search" in request.form:
            if "search_url" in request.form and "https" in url_text.lower():
                try:
                    logger.info(f"Searching for video: {url_text}")

                    session["stored_url"] = url_text

                    youtube_service = YouTubeService()
                    youtube_data = youtube_service.get_video_info(url_text)

                    if not youtube_data:
                        return render_template(
                            "index.html",
                            error="Failed to fetch video information",
                            enable_bulk_download=ENABLE_BULK_DOWNLOAD,
                        )

                    # Store video data in session
                    session["thumbnail"] = youtube_data.thumbnail_url
                    session["title"] = youtube_data.title
                    session["visibility"] = "visible"
                    session["videoLength"] = (
                        f"Video Length: {format_video_length(youtube_data.length)}"
                    )
                    session["resolutions"] = youtube_service.get_video_resolutions(
                        url_text
                    )

                    logger.info(
                        f"Successfully fetched video info for: {youtube_data.title}"
                    )

                except Exception as e:
                    logger.error(f"Error during search: {e}")
                    return render_template(
                        "index.html",
                        error="Failed to fetch video information",
                        enable_bulk_download=ENABLE_BULK_DOWNLOAD,
                    )

        # Handle video download
        elif "download_button_mine" in request.form:
            try:
                url = session.get("stored_url")
                if not url:
                    return "Invalid URL", 400

                selected_resolution = request.form.get("resolutions")
                if not selected_resolution:
                    return "No resolution selected", 400

                return "Video downloads must be started from the download queue.", 400
            except Exception as e:
                logger.error(f"Error during video download: {e}")
                return "Error processing video", 500

        # Handle audio download
        elif "download_audio_button_mine" in request.form:
            try:
                url = session.get("stored_url")
                if not url:
                    return "Invalid URL", 400

                logger.info(f"Downloading audio: {url}")

                youtube_service = YouTubeService()
                mp3_buffer = youtube_service.download_audio_to_buffer(url)

                if not mp3_buffer:
                    return "Error processing audio", 500

                # Get video title for filename
                youtube_data = youtube_service.get_video_info(url)
                if not youtube_data:
                    return "Failed to get video info", 500

                logger.info(f"Audio download completed: {youtube_data.title}")

                return send_file(
                    mp3_buffer,
                    as_attachment=True,
                    download_name=f"{youtube_data.title}.mp3",
                    mimetype="audio/mpeg",
                )
            except Exception as e:
                logger.error(f"Error during audio download: {e}")
                return "Error processing audio", 500

    # Render the main page with current session data
    return render_template(
        "index.html",
        thumbnail=session.get("thumbnail"),
        title=session.get("title"),
        un_visible=session.get("visibility"),
        res_visibility=session.get("visibility"),
        resolutions=session.get("resolutions"),
        videoLength=session.get("videoLength"),
        enable_bulk_download=ENABLE_BULK_DOWNLOAD,
    )
