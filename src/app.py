import json
import math
import subprocess
import tempfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from flask import Flask, abort, jsonify, request, send_from_directory

app = Flask(__name__, static_folder="static")
LIMIT = 250 * 1024 * 1024
app.config["MAX_CONTENT_LENGTH"] = LIMIT + 1024 * 1024
ROOT = Path(tempfile.mkdtemp(prefix="video-transpose-"))
POOL = ThreadPoolExecutor(max_workers=2)
SLOTS = threading.BoundedSemaphore(6)
LOCK = threading.Lock()
JOBS = {}
MEDIA = {"original.mp4", "transposed.mp4", "waveform.png"}


def run(*args):
    result = subprocess.run(
        args, capture_output=True, text=True, timeout=600
    )
    if result.returncode:
        app.logger.warning("%s", result.stderr[-3000:])
        raise ValueError(
            "Could not read or process this video. Check that it has a "
            "decodable audio track and that FFmpeg has Rubber Band and libx264."
        )
    return result.stdout


def ffmpeg(*args):
    return run("ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
               "-y", *map(str, args))


def update(job_id, stage, error=None):
    with LOCK:
        JOBS[job_id] = {"stage": stage, "error": error}


def process(job_id, semitones):
    folder = ROOT / job_id
    source = folder / "upload"
    wave = folder / "aligned.wav"
    pitched = folder / "pitched.wav"
    video = folder / "video.mp4"

    try:
        update(job_id, "Extracting audio")
        info = json.loads(run(
            "ffprobe", "-v", "error", "-show_streams", "-show_format",
            "-of", "json", str(source)
        ))
        tracks = info["streams"]
        picture = next((s for s in tracks if s["codec_type"] == "video"
                        and not s.get("disposition", {}).get("attached_pic")), None)
        sound = next((s for s in tracks if s["codec_type"] == "audio"), None)
        if not picture or not sound:
            raise ValueError("Upload a video with at least one audio track.")

        # Anchor both tracks to the first video timestamp. Fall back to
        # the container start only when the video stream has no start time.
        fmt = info["format"]
        start = float(picture.get("start_time", fmt.get("start_time", 0)))
        duration = float(picture.get("duration", fmt.get("duration", "nan")))
        if not math.isfinite(start) or not 0 < duration <= 1200:
            raise ValueError(
                "The video must have a readable duration of 20 minutes or less."
            )

        # Normalize source timestamps onto a 48 kHz sample clock. Insert
        # leading silence for late audio, trim pre-video audio, and fill gaps.
        align = (
            f"asetpts=PTS-({start:.9f})/TB,"
            "aresample=48000:async=1:first_pts=0,"
            f"apad,atrim=duration={duration:.9f}"
        )
        ffmpeg("-copyts", "-i", source, "-map", f"0:{sound['index']}",
               "-af", align, "-ac", 2, "-c:a", "pcm_f32le", wave)
        ffmpeg("-i", wave, "-filter_complex", "showwavespic=s=1400x120:colors=0x60e2bd",
               "-frames:v", 1, "-update", 1, folder / "waveform.png")

        update(job_id, "Pitch shifting")
        if semitones:
            ratio = 2 ** (semitones / 12)
            # Reset output timestamps to the sample clock and enforce the
            # same audio length for both previews.
            shift = (
                f"rubberband=tempo=1:pitch={ratio:.12f}:formant=preserved:"
                "pitchq=quality:channels=together,"
                f"asetpts=N/SR/TB,apad,atrim=duration={duration:.9f}"
            )
            ffmpeg("-i", wave, "-af", shift, "-c:a", "pcm_f32le", pitched)

        update(job_id, "Merging video")
        # Encode video once; both A/B files then receive the same video stream.
        ffmpeg("-copyts", "-i", source, "-map", f"0:{picture['index']}",
               "-an", "-vf",
               f"setpts=PTS-({start:.9f})/TB,pad=ceil(iw/2)*2:ceil(ih/2)*2",
               "-fps_mode", "passthrough", "-enc_time_base", "filter",
               "-c:v", "libx264", "-preset", "fast", "-crf", 20,
               "-pix_fmt", "yuv420p", video)

        def mux(audio, name):
            ffmpeg("-i", video, "-i", audio, "-map", "0:v:0", "-map", "1:a:0",
                   "-c:v", "copy", "-c:a", "aac", "-b:a", "256k",
                   "-movflags", "+faststart", folder / name)

        mux(wave, "original.mp4")
        if semitones:
            mux(pitched, "transposed.mp4")
        else:
            (folder / "transposed.mp4").hardlink_to(folder / "original.mp4")
        update(job_id, "Ready")

    except subprocess.TimeoutExpired:
        update(job_id, "Error", "Processing timed out. Try a shorter clip.")
    except ValueError as exc:
        update(job_id, "Error", str(exc))
    except Exception:
        app.logger.exception("Video processing failed")
        update(job_id, "Error", "The render failed. Try a different file.")
    finally:
        try:
            for path in (source, wave, pitched, video):
                path.unlink(missing_ok=True)
        finally:
            SLOTS.release()


@app.get("/")
def index():
    return app.send_static_file("index.html")


@app.errorhandler(413)
def too_large(_):
    return jsonify(error="The file exceeds the 250 MiB limit."), 413


@app.post("/jobs")
def create_job():
    upload = request.files.get("video")
    if not upload or Path(upload.filename or "").suffix.lower() not in {
        ".mp4", ".mov", ".webm"
    }:
        return jsonify(error="Choose an MP4, MOV, or WebM file."), 400
    try:
        shift = int(request.form.get("shift", "0"))
        if not -6 <= shift <= 6:
            raise ValueError()
    except ValueError:
        return jsonify(error="Choose a whole semitone offset from −6 to +6."), 400

    upload.stream.seek(0, 2)
    size = upload.stream.tell()
    upload.stream.seek(0)
    if not 0 < size <= LIMIT:
        return jsonify(error="Choose a nonempty file no larger than 250 MiB."), 400

    if not SLOTS.acquire(blocking=False):
        return jsonify(error="The render queue is full. Try again shortly."), 503

    job_id = uuid.uuid4().hex
    try:
        folder = ROOT / job_id
        folder.mkdir()
        upload.save(folder / "upload")
        update(job_id, "Queued")
        POOL.submit(process, job_id, shift)
    except Exception:
        SLOTS.release()
        raise
    return jsonify(id=job_id), 202


@app.get("/jobs/<job_id>")
def status(job_id):
    with LOCK:
        job = JOBS.get(job_id)
    if job is None:
        abort(404)
    return jsonify(job)


@app.get("/jobs/<job_id>/media/<name>")
def media(job_id, name):
    with LOCK:
        ready = JOBS.get(job_id, {}).get("stage") == "Ready"
    if not ready or name not in MEDIA:
        abort(404)
    return send_from_directory(ROOT / job_id, name, conditional=True,
                               as_attachment=request.args.get("download") == "1")


if __name__ == "__main__":
    print(f"Temporary media directory: {ROOT}", flush=True)
    app.run(host="127.0.0.1", port=5000)