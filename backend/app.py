import os
import re
import json
import hashlib
import shutil
import subprocess
import tempfile
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.error import URLError
from urllib.request import Request, urlopen

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.auth import get_current_user
from backend.db import BetaToken, Feedback, Job, SessionLocal, get_db, init_db
from backend.pipeline import AudioTranslationPipeline
from backend.storage import download_r2_file, upload_public_file, upload_r2_file

BASE_DIR = Path(__file__).resolve().parent
ROOT_DIR = BASE_DIR.parent
UPLOAD_DIR = ROOT_DIR / "uploads"
OUTPUT_DIR = ROOT_DIR / "outputs"
FFMPEG_PATH = os.getenv("FFMPEG_PATH", "ffmpeg")

ALLOWED_EXTENSIONS = {"mp3", "wav", "ogg", "flac", "m4a", "mp4", "mov", "avi", "mkv", "webm"}
VIDEO_EXTENSIONS = {"mp4", "mov", "avi", "mkv", "webm"}
AUDIO_OUTPUT_FORMATS = {"wav", "mp3"}
FEEDBACK_CATEGORIES = {"bug", "feature", "general"}
EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
DISCORD_FEEDBACK_WEBHOOK_URL = os.getenv("DISCORD_FEEDBACK_WEBHOOK_URL")
BETA_ACCESS_REQUIRED = os.getenv("BETA_ACCESS_REQUIRED", "1").lower() in {"1", "true", "yes", "on"}
BETA_MAX_JOB_SECONDS = float(os.getenv("BETA_MAX_JOB_SECONDS", "300"))

LANGUAGE_ALIASES = {
    "english": "en",
    "en": "en",
    "spanish": "es",
    "es": "es",
    "french": "fr",
    "fr": "fr",
    "german": "de",
    "de": "de",
    "hindi": "hi",
    "hi": "hi",
    "arabic": "ar",
    "ar": "ar",
    "portuguese": "pt",
    "pt": "pt",
    "japanese": "ja",
    "ja": "ja",
    "bengali": "bn",
    "bn": "bn",
}

UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize database on application startup."""
    init_db()
    yield


app = FastAPI(title="AI Dubbing API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_origin_regex=r"https://[a-zA-Z0-9-]+\.vercel\.app",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/outputs", StaticFiles(directory=str(OUTPUT_DIR)), name="outputs")

def normalize_language(value: str, default: str) -> str:
    normalized = (value or "").strip().lower()
    if not normalized:
        return default
    return LANGUAGE_ALIASES.get(normalized, normalized)


def normalize_output_format(value: str) -> str:
    normalized = (value or "").strip().lower()
    if normalized not in AUDIO_OUTPUT_FORMATS:
        raise HTTPException(status_code=400, detail="outputFormat must be 'wav' or 'mp3'.")
    return normalized


def is_video_file(filename: str) -> bool:
    if "." not in filename:
        return False
    return filename.rsplit(".", 1)[1].lower() in VIDEO_EXTENSIONS


def has_allowed_extension(filename: str) -> bool:
    if "." not in filename:
        return False
    return filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def parse_flag(value: str) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def is_ffmpeg_available() -> bool:
    return shutil.which(FFMPEG_PATH) is not None


def run_ffmpeg(command: list[str]) -> None:
    try:
        subprocess.run(command, check=True, capture_output=True)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=500, detail="FFmpeg is required but was not found on PATH."
        ) from exc
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.decode("utf-8", errors="ignore").strip() if exc.stderr else ""
        stdout = exc.stdout.decode("utf-8", errors="ignore").strip() if exc.stdout else ""
        message = stderr or stdout or str(exc)
        raise HTTPException(
            status_code=500, detail=f"FFmpeg processing failed: {message}"
        ) from exc


def extract_audio(source_path: Path, target_path: Path, enhance_audio: bool) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    command = [
        FFMPEG_PATH,
        "-y",
        "-i",
        str(source_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
    ]
    if enhance_audio:
        command += ["-af", "loudnorm=I=-16:TP=-1.5:LRA=11"]
    command.append(str(target_path))
    run_ffmpeg(command)


def replace_audio_in_video(video_path: Path, audio_path: Path, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    command = [
        FFMPEG_PATH,
        "-y",
        "-i",
        str(video_path),
        "-i",
        str(audio_path),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-shortest",
        str(output_path),
    ]
    run_ffmpeg(command)


@app.get("/api/health")
def health_check() -> dict:
    return {"ok": True, "ffmpegAvailable": is_ffmpeg_available()}


class BetaTokenRequest(BaseModel):
    token: str = Field(..., min_length=8, max_length=128)


def hash_beta_token(token: str) -> str:
    return hashlib.sha256(token.strip().encode("utf-8")).hexdigest()


def beta_token_response(token: BetaToken) -> dict:
    remaining_seconds = max(
        0.0,
        token.allowed_seconds - token.used_seconds - token.reserved_seconds,
    )
    return {
        "valid": True,
        "remainingSeconds": round(remaining_seconds, 1),
        "expiresAt": token.expires_at.isoformat(),
        "hasActiveJob": bool(token.active_job_id),
    }


def find_beta_token(db: Session, raw_token: str, lock: bool = False) -> Optional[BetaToken]:
    query = db.query(BetaToken).filter(BetaToken.token_hash == hash_beta_token(raw_token))
    if lock:
        query = query.with_for_update()
    return query.first()


def reserve_beta_token(db: Session, raw_token: str, job_id: str, duration_seconds: float) -> None:
    token = find_beta_token(db, raw_token, lock=True)
    if not token:
        raise HTTPException(status_code=403, detail="This beta access token is invalid.")
    if token.expires_at <= datetime.utcnow():
        raise HTTPException(status_code=403, detail="This beta access token has expired.")
    if token.active_job_id:
        raise HTTPException(status_code=409, detail="This beta token already has a job in progress.")
    if duration_seconds > BETA_MAX_JOB_SECONDS:
        raise HTTPException(
            status_code=413,
            detail=f"Beta uploads are limited to {int(BETA_MAX_JOB_SECONDS)} seconds per job.",
        )

    remaining_seconds = token.allowed_seconds - token.used_seconds - token.reserved_seconds
    if duration_seconds > remaining_seconds + 0.01:
        raise HTTPException(
            status_code=402,
            detail=f"This beta token has {max(0, int(remaining_seconds))} seconds remaining.",
        )

    token.active_job_id = job_id
    token.reserved_seconds = duration_seconds
    token.redeemed_at = token.redeemed_at or datetime.utcnow()
    db.commit()


def settle_beta_token(db: Session, job_id: str, completed: bool) -> None:
    token = db.query(BetaToken).filter(BetaToken.active_job_id == job_id).with_for_update().first()
    if not token:
        return
    if completed:
        token.used_seconds += token.reserved_seconds
    token.reserved_seconds = 0
    token.active_job_id = None
    db.commit()


@app.post("/api/beta/validate")
def validate_beta_token(payload: BetaTokenRequest, db: Session = Depends(get_db)) -> dict:
    token = find_beta_token(db, payload.token)
    if not token:
        raise HTTPException(status_code=403, detail="This beta access token is invalid.")
    if token.expires_at <= datetime.utcnow():
        raise HTTPException(status_code=403, detail="This beta access token has expired.")
    return beta_token_response(token)


def get_media_duration(source_path: Path) -> float:
    ffprobe_path = shutil.which("ffprobe")
    if not ffprobe_path:
        raise HTTPException(status_code=503, detail="FFprobe is required to validate beta upload duration.")
    try:
        result = subprocess.run(
            [
                ffprobe_path,
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(source_path),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        duration_seconds = float(result.stdout.strip())
    except (ValueError, FileNotFoundError, subprocess.CalledProcessError) as exc:
        raise HTTPException(status_code=400, detail="Could not determine the uploaded media duration.") from exc
    if duration_seconds <= 0:
        raise HTTPException(status_code=400, detail="The uploaded media has no usable duration.")
    return duration_seconds


class FeedbackRequest(BaseModel):
    category: str = Field(..., max_length=32)
    rating: int = Field(..., ge=1, le=5)
    message: str = Field(..., min_length=1, max_length=2000)
    email: Optional[str] = Field(default=None, max_length=320)
    page: Optional[str] = Field(default=None, max_length=200)


class DubJobRequest(BaseModel):
    objectKey: str = Field(..., min_length=9, max_length=512)
    filename: str = Field(..., min_length=1, max_length=255)
    srcLang: str = "en"
    tgtLang: str = "es"
    voiceClone: str = "off"
    voiceMethod: Optional[str] = None
    outputFormat: str = "wav"
    enhanceAudio: str = "off"
    betaToken: Optional[str] = None


class GenerateTTSRequest(BaseModel):
    translatedSegments: list[dict] = Field(..., min_length=1, max_length=2000)
    outputFormat: str = "wav"
    targetLanguage: str = "en"


def notify_discord(feedback: Feedback) -> None:
    if not DISCORD_FEEDBACK_WEBHOOK_URL:
        return

    payload = {
        "embeds": [
            {
                "title": "New beta feedback",
                "color": 5793266,
                "fields": [
                    {"name": "Category", "value": feedback.category, "inline": True},
                    {"name": "Rating", "value": f"{feedback.rating}/5", "inline": True},
                    {"name": "Page", "value": feedback.page or "Unknown", "inline": True},
                    {"name": "Message", "value": feedback.message[:4096], "inline": False},
                    {"name": "Email", "value": feedback.email or "Not provided", "inline": False},
                ],
                "timestamp": feedback.created_at.isoformat() if feedback.created_at else None,
            }
        ]
    }
    request = Request(
        DISCORD_FEEDBACK_WEBHOOK_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=10):
            pass
    except (URLError, TimeoutError) as exc:
        print(f"Discord feedback notification failed: {exc}")


@app.post("/api/feedback")
def create_feedback(payload: FeedbackRequest, db: Session = Depends(get_db)) -> dict:
    category = payload.category.strip().lower()
    message = payload.message.strip()
    email = payload.email.strip() if payload.email else None
    page = payload.page.strip() if payload.page else None

    if category not in FEEDBACK_CATEGORIES:
        raise HTTPException(status_code=400, detail="Choose a valid feedback category.")
    if not message:
        raise HTTPException(status_code=400, detail="Feedback message cannot be empty.")
    if email and not EMAIL_PATTERN.fullmatch(email):
        raise HTTPException(status_code=400, detail="Enter a valid email address or leave it blank.")

    feedback = Feedback(
        category=category,
        rating=payload.rating,
        message=message,
        email=email,
        page=page,
    )
    db.add(feedback)
    db.commit()
    db.refresh(feedback)
    notify_discord(feedback)

    return {"ok": True, "message": "Thanks for helping improve AI Dubbing Studio."}


def run_dubbing_pipeline(
    job_id: str,
    source_path: Path,
    working_audio_path: Path,
    dubbed_audio_path: Path,
    transcript_path: Path,
    dubbed_video_path: Path,
    is_video: bool,
    source_language: str,
    target_language: str,
    voice_method: Optional[str],
    output_format: str,
    enhance_flag: bool,
    warnings: list[str],
) -> None:
    db = SessionLocal()
    job = None
    try:
        print(f"[{job_id}] Starting dubbing process...")
        job = db.query(Job).filter(Job.job_id == job_id).first()
        if job:
            job.status = "processing"
            db.commit()

        print(f"[{job_id}] Extracting audio...")
        extract_audio(source_path, working_audio_path, enhance_flag)

        print(f"[{job_id}] Initializing translation pipeline...")
        pipeline = AudioTranslationPipeline(
            src_lang=source_language,
            tgt_lang=target_language,
            voice_method=voice_method,
        )

        print(f"[{job_id}] Running pipeline (STT, Translate, TTS)...")
        pipeline_result = pipeline.run(
            audio_path=str(working_audio_path),
            output_audio_path=str(dubbed_audio_path),
            transcript_path=str(transcript_path),
            save_translated_text=True,
        )
        (OUTPUT_DIR / f"{job_id}_segments.json").write_text(
            json.dumps(pipeline_result.get("translated_segments", [])),
            encoding="utf-8",
        )

        if is_video:
            print(f"[{job_id}] Merging audio back into video...")
            replace_audio_in_video(source_path, dubbed_audio_path, dubbed_video_path)

        if job:
            output_uploader = upload_r2_file if os.getenv("R2_BUCKET_NAME") else upload_public_file
            audio_url = output_uploader(dubbed_audio_path, job_id, "audio")
            transcript_url = output_uploader(transcript_path, job_id, "transcript")
            video_url = (
                output_uploader(dubbed_video_path, job_id, "video") if is_video else None
            )
            job.audio_url = audio_url
            job.video_url = video_url
            job.transcript_url = transcript_url
            job.download_url = video_url or audio_url
            job.status = "completed"
            db.commit()
            if BETA_ACCESS_REQUIRED:
                settle_beta_token(db, job_id, completed=True)
        print(f"[{job_id}] Task completed successfully!")

    except Exception as exc:
        print(f"[{job_id}] ERROR: {exc}")
        if job:
            job.status = "failed"
            job.error = str(exc)
            db.commit()
            if BETA_ACCESS_REQUIRED:
                settle_beta_token(db, job_id, completed=False)
    finally:
        db.close()


@app.post("/api/dub")
def dub_audio(
    background_tasks: BackgroundTasks,
    audioFile: UploadFile = File(...),
    srcLang: str = Form("en"),
    tgtLang: str = Form("es"),
    voiceClone: str = Form("off"),
    voiceMethod: Optional[str] = Form(None),
    outputFormat: str = Form("wav"),
    enhanceAudio: str = Form("off"),
    betaToken: Optional[str] = Form(None),
    current_user: dict = Depends(get_current_user),
) -> dict:
    if not audioFile.filename:
        raise HTTPException(status_code=400, detail="A file name is required.")

    if not is_ffmpeg_available():
        raise HTTPException(
            status_code=503,
            detail="FFmpeg is required for video/audio uploads but was not found on PATH.",
        )

    if not has_allowed_extension(audioFile.filename):
        raise HTTPException(status_code=400, detail="Unsupported file type.")
    if BETA_ACCESS_REQUIRED and not betaToken:
        raise HTTPException(status_code=401, detail="A beta access token is required.")

    job_id = uuid.uuid4().hex[:12]
    original_ext = audioFile.filename.rsplit(".", 1)[1].lower()
    safe_stem = Path(audioFile.filename).stem.replace(" ", "_")

    # Local upload path
    source_path = UPLOAD_DIR / f"{job_id}_{safe_stem}.{original_ext}"

    with source_path.open("wb") as buffer:
        shutil.copyfileobj(audioFile.file, buffer)

    try:
        audioFile.file.close()
    except Exception:
        pass

    is_video = is_video_file(audioFile.filename)
    source_language = normalize_language(srcLang, "en")
    target_language = normalize_language(tgtLang, "es")
    output_format = normalize_output_format(outputFormat)
    enhance_flag = parse_flag(enhanceAudio)
    voice_method = voiceMethod if voiceMethod and voiceMethod != "off" else "zonos2"
    warnings = []

    working_audio_path = OUTPUT_DIR / f"{job_id}_input.wav"
    dubbed_audio_path = OUTPUT_DIR / f"{job_id}_dubbed.{output_format}"
    transcript_path = OUTPUT_DIR / f"{job_id}_transcript.txt"
    dubbed_video_path = OUTPUT_DIR / f"{job_id}_dubbed.mp4"

    db = SessionLocal()
    job = None
    try:
        job = Job(job_id=job_id, status="queued", user_id=current_user["sub"])
        db.add(job)
        db.commit()
        if BETA_ACCESS_REQUIRED:
            duration_seconds = get_media_duration(source_path)
            reserve_beta_token(db, betaToken, job_id, duration_seconds)
    except Exception:
        db.rollback()
        if job and db.query(Job).filter(Job.job_id == job_id).first():
            db.delete(job)
            db.commit()
        raise
    finally:
        db.close()

    modal_pipeline = os.getenv("MODAL_PIPELINE") == "1"
    if modal_pipeline:
        from modal_app import SHARED_VOLUME, run_modal_job

        # 1. Define shared storage path where Modal workers can access it
        SHARED_STORAGE_DIR = "/root/shared_storage"
        job_shared_dir = os.path.join(SHARED_STORAGE_DIR, job_id)
        os.makedirs(job_shared_dir, exist_ok=True)
        
        # 2. Save file to the shared storage path
        shared_source_path = os.path.join(job_shared_dir, f"input.{original_ext}")
        shutil.copyfile(source_path, shared_source_path)
        SHARED_VOLUME.commit()

        # 3. Sanitize strings to avoid null bytes
        clean_job_id = str(job_id).replace("\x00", "").strip()
        clean_source_path = str(shared_source_path).replace("\x00", "").strip()

        # 4. Pass the string file path (NOT file_bytes) to Modal
        try:
            run_modal_job.spawn(
                job_id=clean_job_id,
                source_path=clean_source_path,
                is_video=is_video,
                source_language=source_language,
                target_language=target_language,
                output_format=output_format,
                enhance_audio=enhance_flag,
            )
        except Exception:
            cleanup_db = SessionLocal()
            try:
                settle_beta_token(cleanup_db, job_id, completed=False)
            finally:
                cleanup_db.close()
            raise
    else:
        background_tasks.add_task(
            run_dubbing_pipeline,
            job_id,
            source_path,
            working_audio_path,
            dubbed_audio_path,
            transcript_path,
            dubbed_video_path,
            is_video,
            source_language,
            target_language,
            voice_method,
            output_format,
            enhance_flag,
            warnings,
        )

    return {"jobId": job_id, "status": "queued"}


@app.post("/api/dub-from-storage")
def dub_from_storage(
    payload: DubJobRequest,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_user),
) -> dict:
    """Create a job after the browser has uploaded the source directly to R2."""
    if not is_ffmpeg_available():
        raise HTTPException(status_code=503, detail="FFmpeg is required for uploads.")
    if not has_allowed_extension(payload.filename):
        raise HTTPException(status_code=400, detail="Unsupported file type.")
    if BETA_ACCESS_REQUIRED and not payload.betaToken:
        raise HTTPException(status_code=401, detail="A beta access token is required.")
    if not payload.objectKey.startswith(f"uploads/{current_user['sub']}/"):
        raise HTTPException(status_code=403, detail="This uploaded file does not belong to your account.")

    job_id = uuid.uuid4().hex[:12]
    original_ext = payload.filename.rsplit(".", 1)[1].lower()
    safe_stem = Path(payload.filename).stem.replace(" ", "_")
    source_path = UPLOAD_DIR / f"{job_id}_{safe_stem}.{original_ext}"

    try:
        download_r2_file(payload.objectKey, source_path)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Could not retrieve the uploaded file.") from exc

    is_video = is_video_file(payload.filename)
    source_language = normalize_language(payload.srcLang, "en")
    target_language = normalize_language(payload.tgtLang, "es")
    output_format = normalize_output_format(payload.outputFormat)
    enhance_flag = parse_flag(payload.enhanceAudio)
    voice_method = payload.voiceMethod if payload.voiceMethod and payload.voiceMethod != "off" else "zonos2"
    warnings = []
    working_audio_path = OUTPUT_DIR / f"{job_id}_input.wav"
    dubbed_audio_path = OUTPUT_DIR / f"{job_id}_dubbed.{output_format}"
    transcript_path = OUTPUT_DIR / f"{job_id}_transcript.txt"
    dubbed_video_path = OUTPUT_DIR / f"{job_id}_dubbed.mp4"

    db = SessionLocal()
    job = None
    try:
        job = Job(job_id=job_id, status="queued", user_id=current_user["sub"])
        db.add(job)
        db.commit()
        if BETA_ACCESS_REQUIRED:
            reserve_beta_token(db, payload.betaToken, job_id, get_media_duration(source_path))
    except Exception:
        db.rollback()
        if job and db.query(Job).filter(Job.job_id == job_id).first():
            db.delete(job)
            db.commit()
        raise
    finally:
        db.close()

    modal_pipeline = os.getenv("MODAL_PIPELINE") == "1"
    if modal_pipeline:
        from modal_app import SHARED_VOLUME, run_modal_job

        job_shared_dir = os.path.join("/root/shared_storage", job_id)
        os.makedirs(job_shared_dir, exist_ok=True)
        shared_source_path = os.path.join(job_shared_dir, f"input.{original_ext}")
        shutil.copyfile(source_path, shared_source_path)
        SHARED_VOLUME.commit()
        try:
            run_modal_job.spawn(
                job_id=job_id,
                source_path=shared_source_path,
                is_video=is_video,
                source_language=source_language,
                target_language=target_language,
                output_format=output_format,
                enhance_audio=enhance_flag,
            )
        except Exception:
            cleanup_db = SessionLocal()
            try:
                settle_beta_token(cleanup_db, job_id, completed=False)
            finally:
                cleanup_db.close()
            raise
    else:
        background_tasks.add_task(
            run_dubbing_pipeline,
            job_id, source_path, working_audio_path, dubbed_audio_path,
            transcript_path, dubbed_video_path, is_video, source_language,
            target_language, voice_method, output_format, enhance_flag, warnings,
        )

    return {"jobId": job_id, "status": "queued"}


def regenerate_tts_job(job_id: str, translated_segments: list[dict], output_format: str, target_language: str) -> None:
    from pydub import AudioSegment
    from pydub.effects import speedup

    db = SessionLocal()
    job = db.query(Job).filter(Job.job_id == job_id).first()
    if not job:
        db.close()
        return

    working_audio_path = OUTPUT_DIR / f"{job_id}_input.wav"
    dubbed_audio_path = OUTPUT_DIR / f"{job_id}_dubbed.{output_format}"
    transcript_path = OUTPUT_DIR / f"{job_id}_transcript.txt"
    try:
        source_audio = AudioSegment.from_file(working_audio_path)
        timeline_audio = AudioSegment.silent(duration=len(source_audio))
        pipeline = AudioTranslationPipeline(tgt_lang=target_language, voice_method="zonos2")

        with tempfile.TemporaryDirectory() as temp_dir:
            for index, segment in enumerate(translated_segments):
                translated_text = str(segment.get("translated", "")).strip()
                if not translated_text:
                    continue
                start_ms = max(0, int(float(segment.get("start", 0)) * 1000))
                end_ms = min(len(source_audio), int(float(segment.get("end", 0)) * 1000))
                target_duration_ms = max(100, end_ms - start_ms)
                reference_path = Path(temp_dir) / f"reference_{index}.wav"
                segment_path = Path(temp_dir) / f"segment_{index}.wav"
                source_audio[start_ms:end_ms].export(reference_path, format="wav")
                pipeline.synthesize(translated_text, str(segment_path), reference_audio=str(reference_path))
                generated_audio = AudioSegment.from_file(segment_path)
                if len(generated_audio) > target_duration_ms:
                    generated_audio = speedup(
                        generated_audio,
                        playback_speed=min(len(generated_audio) / target_duration_ms, 1.35),
                    )[:target_duration_ms]
                timeline_audio = timeline_audio.overlay(generated_audio, position=start_ms)

        timeline_audio.export(dubbed_audio_path, format=output_format)
        with transcript_path.open("a", encoding="utf-8") as transcript:
            transcript.write("\n\nEdited translated segments:\n")
            for segment in translated_segments:
                transcript.write(f"[{float(segment.get('start', 0)):.2f} - {float(segment.get('end', 0)):.2f}] {segment.get('translated', '')}\n")

        output_uploader = upload_r2_file if os.getenv("R2_BUCKET_NAME") else upload_public_file
        job.audio_url = output_uploader(dubbed_audio_path, job_id, "audio")
        job.transcript_url = output_uploader(transcript_path, job_id, "transcript")
        job.download_url = job.audio_url
        (OUTPUT_DIR / f"{job_id}_segments.json").write_text(
            json.dumps(translated_segments),
            encoding="utf-8",
        )
        job.status = "completed"
        db.commit()
    except Exception as exc:
        job.status = "failed"
        job.error = str(exc)
        db.commit()
    finally:
        db.close()


@app.post("/api/jobs/{job_id}/generate-tts")
def generate_tts(
    job_id: str,
    payload: GenerateTTSRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
) -> dict:
    job = db.query(Job).filter(
        Job.job_id == job_id,
        Job.user_id == current_user["sub"],
    ).first()
    if not job:
        raise HTTPException(status_code=404, detail="Dubbing job not found.")
    output_format = normalize_output_format(payload.outputFormat)
    job.status = "processing"
    job.error = None
    db.commit()
    target_language = normalize_language(payload.targetLanguage, "en")
    if os.getenv("MODAL_PIPELINE") == "1":
        from modal_app import run_modal_job

        run_modal_job.spawn(
            job_id=job_id,
            source_path="",
            is_video=False,
            source_language="",
            target_language=target_language,
            output_format=output_format,
            enhance_audio=False,
            translated_segments=payload.translatedSegments,
            job_name="edited-tts",
        )
    else:
        background_tasks.add_task(
            regenerate_tts_job,
            job_id,
            payload.translatedSegments,
            output_format,
            target_language,
        )
    return {"jobId": job_id, "status": "processing"}

@app.get("/api/status/{job_id}")
def get_job_status(
    job_id: str,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
) -> dict:
    job = db.query(Job).filter(
        Job.job_id == job_id,
        Job.user_id == current_user["sub"],
    ).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    translated_segments = []
    segment_paths = [OUTPUT_DIR / f"{job_id}_segments.json"]
    if os.getenv("MODAL_PIPELINE") == "1":
        segment_paths.insert(0, Path("/root/shared_storage") / job_id / "translated_segments.json")
    for segments_path in segment_paths:
        if not segments_path.exists():
            continue
        try:
            translated_segments = json.loads(segments_path.read_text(encoding="utf-8"))
            break
        except (OSError, json.JSONDecodeError):
            continue
    return {
        "jobId": job.job_id,
        "status": job.status,
        "error": job.error,
        "downloadUrl": job.download_url,
        "result": (
            {
                "audioUrl": job.audio_url,
                "videoUrl": job.video_url,
                "transcriptUrl": job.transcript_url,
                "translatedSegments": translated_segments,
                "translatedText": " ".join(segment.get("translated", "") for segment in translated_segments),
            }
            if job.status in {"completed", "awaiting_review"}
            else None
        ),
        "createdAt": job.created_at.isoformat(),
        "updatedAt": job.updated_at.isoformat(),
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=5000)