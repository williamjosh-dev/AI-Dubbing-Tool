import gc
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import modal
import requests

ROOT_DIR = Path(__file__).parent
MODEL_VOLUME = modal.Volume.from_name("ai-models-cache", create_if_missing=True)
SHARED_VOLUME = modal.Volume.from_name("dubbing-shared-storage", create_if_missing=True)

MODEL_CACHE_DIR = "/root/model_cache"
STORAGE_DIR = "/root/shared_storage"

# ==========================================
# 1. CPU IMAGE
# ==========================================
cpu_image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install(
        "ffmpeg",
        "libavcodec-extra",
        "gstreamer1.0-tools",
        "gstreamer1.0-plugins-base",
        "gstreamer1.0-plugins-good",
    )
    .pip_install(
        "fastapi",
        "uvicorn",
        "python-multipart",
        "groq",
        "numpy<2.0.0",
        "protobuf>=5.0.0",
        "pydub",
        "python-dotenv>=1.0",
        "requests",
        "boto3>=1.34.0,<2.0",
        "modal",
        "supabase",
        "sqlalchemy>=2.0",
        "psycopg2-binary",
        "deep-translator",
    )
    .add_local_dir(ROOT_DIR / "backend", remote_path="/root/backend")
)
# ==========================================
# WHISPERX + DEMUCS L4 GPU IMAGE
# ==========================================
l4_image = (
    modal.Image.from_registry("nvidia/cuda:12.1.1-devel-ubuntu22.04", add_python="3.11")
    .apt_install(
        "ffmpeg",
        "git",
        "libsndfile1",
        "build-essential",
        "g++",
    )
    # Upgrade pip & lock NumPy FIRST
    .pip_install("pip>=25.0", "wheel", "setuptools", "packaging", "ninja", "numpy>=1.26.0,<2.0.0")
    
    # Base PyTorch Stack (CUDA 12.1)
    .pip_install(
        "torch==2.1.2",
        "torchaudio==2.1.2",
        "torchvision==0.16.2",
        index_url="https://download.pytorch.org/whl/cu121",
    )
    # Core Transformers & Whisper stack
    .pip_install(
        "ctranslate2>=4.4.0",
        "faster-whisper>=1.0.3",
        "transformers>=4.40.0,<4.48.0",
        "huggingface_hub>=0.24.0,<1.0.0",  
        "hf_transfer",
        extra_options="--timeout 120"
    )
        # Audio Processing & Pyannote Ecosystem (Locked to NumPy 1.x compatible versions)
    .pip_install(
        "pyannote.core==5.0.0",
        "pyannote.database==5.1.0",
        "pyannote.metrics==3.2.1",
        "pyannote.pipeline==3.0.1",
        "torch-audiomentations",
        "julius",
        "asteroid-filterbanks",
        "librosa",
        "soundfile",
        "pydub",
        "av",
        extra_options="--timeout 120"
    )
    # Demucs & Core Dependencies
    .pip_install(
        "demucs",
        "scipy",
        extra_options="--timeout 120"
    )
    # Utilities & Translation (Aligning pandas/datasets for compatibility)
    .pip_install(
        "semver",
        "matplotlib",
        "evaluate",
        "jiwer",
        "einops",
        "pyyaml",
        "safetensors",
        "sentencepiece",
        "tqdm",
        "pandas<2.2.0",
        "datasets<3.0.0",
        "nltk>=3.9.1",
        "groq",
        "protobuf>=5.0.0",
        "python-dotenv>=1.0",
        "msgpack",
        "pytorch-metric-learning",
        "tensorboardX",
        "pyzmq",
        "deep-translator",
        "pytorch_lightning",
        "rich",
        "omegaconf",
        "psycopg2-binary",
        extra_options="--timeout 120"
    )
    # Ensure NumPy stays pinned
    .pip_install("numpy>=1.26.0,<2.0.0")

        # 🛑 FORCE MODAL TO PURGE BROKEN VERSIONS HERE 🛑
    .run_commands(
        # Force reinstall your pinned NumPy version alongside your core transformers stack
        "pip install --force-reinstall 'numpy>=1.26.0,<2.0.0' 'huggingface_hub>=0.24.0,<1.0.0' 'transformers>=4.40.0,<4.48.0'",
        "pip install pyannote.audio==3.1.1 --no-deps",
        "pip install git+https://github.com/m-bain/whisperX.git --no-deps",
        "python -c 'import nltk; nltk.download(\"punkt\"); nltk.download(\"punkt_tab\")'"
    )

    
    # Environment Variables
    .env(
        {
            "HF_HOME": f"{MODEL_CACHE_DIR}/huggingface",
            "TORCH_HOME": f"{MODEL_CACHE_DIR}/torch",
            "XDG_CACHE_HOME": f"{MODEL_CACHE_DIR}/cache",
            "HF_XET_HIGH_PERFORMANCE": "1",  
            "WHISPER_MODEL": "large-v3",
            "WHISPER_BATCH_SIZE": "4",
            "WHISPER_COMPUTE_TYPE": "float16",
            "ENABLE_SPEAKER_DIARIZATION": "1",
            "PYTHONPATH": "/root/backend",
        }
    )
    .add_local_dir(ROOT_DIR / "backend", remote_path="/root/backend")
)

# ==========================================
# BUILD-TIME HELPER FUNCTION
# ==========================================
def bake_zonos_dependencies():
    """Pre-downloads Hugging Face models and compiles NeMo FST grammars during build time."""
    import sys
    # Add Zonos2 and its vendored libraries to Python's import search path
    sys.path.extend([
        "/root/Zonos2",
        "/root/Zonos2/python",
        "/root/Zonos2/python/zonos2/vendor"
    ])

    from huggingface_hub import snapshot_download
    from nemo_text_processing.text_normalization.normalize import Normalizer

    print("--> Baking Hugging Face weights into image...")
    snapshot_download("Zyphra/ZONOS2")
    snapshot_download("marksverdhei/Qwen3-Voice-Embedding-12Hz-1.7B")

    print("--> Pre-compiling NeMo text normalization grammars...")
    Normalizer(input_case="cased", lang="en")

# ==========================================
# 3. ZONOS 2 VOICE CLONING L4 GPU IMAGE
# ==========================================
zonos2_image = (
    modal.Image.from_registry("nvidia/cuda:12.8.0-devel-ubuntu22.04", add_python="3.11")
    .apt_install(
        "ffmpeg", "git", "espeak-ng", "libfst-dev", "libsndfile1", "build-essential", "g++"
    )
    .pip_install("uv==0.12.17")

    .run_commands(
        "uv pip install --system wheel"
    )

    # Clone Zonos2 repository
    .run_commands(
        "git clone https://github.com/Zyphra/Zonos2.git /root/Zonos2"
    )
    
    # Sync locked dependencies system-wide without attempting root package isolation install
    .run_commands(
        "cd /root/Zonos2 && "
        "UV_PROJECT_ENVIRONMENT=/usr/local "
        "TORCH_CUDA_ARCH_LIST='8.9' "
        "MAX_JOBS=4 "
        "CUDA_HOME=/usr/local/cuda "
        "uv sync --frozen --no-build-isolation --no-install-project"
    )
    .run_commands(
        "cd /root/Zonos2 && "
        "uv audit --frozen || "
        "(echo 'WARNING: uv audit reported findings; continuing image build.' && true)"
    )
    # Install Zonos2 root package in editable mode
    .run_commands(
        "cd /root/Zonos2 && uv pip install --system --no-build-isolation --no-deps -e ."
    )
    
        # Install NLTK tokenizers and missing backend dependencies
    .run_commands(
        "pip install nltk python-dotenv hf_transfer && python -c 'import nltk; nltk.download(\"punkt\"); nltk.download(\"punkt_tab\")'"
    )

     .run_commands(
        "pip install --force-reinstall 'protobuf>=4.25.0,<5.0.0'"
    )
    
    # Import verification check during image build
    .run_commands(
        "PYTHONPATH=/root/Zonos2:/root/Zonos2/python python -c 'import zonos2; print(\"Zonos 2 & dependencies loaded successfully!\")'"
    )
    
    .env({
        "PYTHONPATH": "/root/backend:/root/Zonos2:/root/Zonos2/python",
        "HF_HUB_ENABLE_HF_TRANSFER": "1",
        "HF_HOME": f"{MODEL_CACHE_DIR}/huggingface",
        "TORCH_HOME": f"{MODEL_CACHE_DIR}/torch",
        "XDG_CACHE_HOME": f"{MODEL_CACHE_DIR}/cache",
    })

    .run_function(bake_zonos_dependencies)

    .add_local_dir(ROOT_DIR / "backend", remote_path="/root/backend")

)

app = modal.App("ai-dubbing-full-pipeline")

@app.function(image=cpu_image, secrets=[modal.Secret.from_name("my-repo-secrets")])
def create_beta_token(minutes: int = 5, expires_days: int = 7) -> str:
    import hashlib
    import secrets
    from datetime import datetime, timedelta

    from backend.db import BetaToken, SessionLocal, init_db

    if minutes <= 0 or expires_days <= 0:
        raise ValueError("minutes and expires_days must be positive")

    init_db()
    token = secrets.token_urlsafe(12)
    db = SessionLocal()
    try:
        db.add(
            BetaToken(
                token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
                allowed_seconds=minutes * 60,
                expires_at=datetime.utcnow() + timedelta(days=expires_days),
            )
        )
        db.commit()
    finally:
        db.close()

    print(token)
    return token
# -------------------------------------------------------------
# STEP 1: CPU Worker - Audio Extraction
# -------------------------------------------------------------
@app.function(image=cpu_image, volumes={STORAGE_DIR: SHARED_VOLUME}, timeout=300)
def extract_audio_container(job_id: str, video_path: str) -> str:
    if "/root" not in sys.path:
        sys.path.insert(0, "/root")

    job_id = str(job_id).replace("\x00", "").strip()
    video_path = str(video_path).replace("\x00", "").strip()

    if len(video_path) > 1024:
        raise ValueError("video_path is unusually long. Ensure you are passing a file path.")

    SHARED_VOLUME.reload()
    job_dir = os.path.join(STORAGE_DIR, job_id)
    os.makedirs(job_dir, exist_ok=True)
    extracted_wav = os.path.join(job_dir, "extracted.wav")

    cmd = [
        "ffmpeg", "-y", "-i", video_path,
        "-vn", "-acodec", "pcm_s16le", "-ar", "44100", "-ac", "2",
        extracted_wav
    ]
    
    result = subprocess.run(cmd, capture_output=True, check=False, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"FFmpeg audio extraction failed: {result.stderr}")
    
    SHARED_VOLUME.commit()
    return extracted_wav


# -------------------------------------------------------------
# STEP 2: Dedicated Zonos 2 Worker (Voice Cloning)
# -------------------------------------------------------------
@app.cls(
    image=zonos2_image,
    gpu="L4",
    max_containers=1,
    scaledown_window=5,
    volumes={"/root/models": MODEL_VOLUME, STORAGE_DIR: SHARED_VOLUME},
    secrets=[modal.Secret.from_name("my-repo-secrets")],
    timeout=1800,
)
class generate_zonos_speech_worker:
    @modal.enter()
    def setup(self):
        """Preload the model before snapshot creation and restore."""
        SHARED_VOLUME.reload()
        
        # Import your helper and main generation function
        from backend.module.tts import _get_zonos_model, generate_speech
        
        print("Pre-warming Zonos2 model into GPU memory...")
        # 1. Triggers VRAM loading, CUDA graph capturing, etc. right now on boot!
        _get_zonos_model()
        
        self.generate_speech = generate_speech

    @modal.method()
    def warmup(self, job_id: str, timeout_seconds: int = 1700) -> None:
        """Keep the initialized worker available until the pipeline is ready."""
        marker_dir = Path(STORAGE_DIR) / str(job_id)
        ready_marker = marker_dir / ".zonos-ready"
        failed_marker = marker_dir / ".zonos-failed"
        deadline = time.monotonic() + timeout_seconds

        while time.monotonic() < deadline:
            SHARED_VOLUME.reload()
            if failed_marker.exists():
                raise RuntimeError(
                    f"Zonos warm-up cancelled because the pipeline failed for job {job_id}."
                )
            if ready_marker.exists():
                print(f"[{job_id}] Zonos2 worker is warmed and ready.")
                return
            time.sleep(2)

        raise TimeoutError(
            f"Timed out waiting for the pipeline to prepare Zonos references for job {job_id}."
        )

    @modal.method()
    def generate(
        self,
        text: str,
        output_path: str,
        reference_audio: str,
        language: str,
        clean_speaker_background: bool = False,
    ):
        import os

        print(f"[ZONOS] Reference: {reference_audio}")
        print(f"[ZONOS] Exists: {os.path.exists(reference_audio)}")

        if not os.path.exists(reference_audio):
            raise FileNotFoundError(
                f"Reference audio not found in Zonos worker: {reference_audio}"
            )

        # Generate ONCE
        self.generate_speech(
            text=text,
            output_path=output_path,
            reference_audio=reference_audio,
            language=language,
            clean_speaker_background=clean_speaker_background,
        )

        print(f"[ZONOS] Generated: {output_path}")
        print(f"[ZONOS] Output exists: {os.path.exists(output_path)}")

# -------------------------------------------------------------
# STEP 3: L4 GPU Worker Pipeline (Demucs + WhisperX + Translation)
# -------------------------------------------------------------
@app.function(
    image=l4_image,
    gpu="L4",
    max_containers=1,
    scaledown_window=5,
    volumes={MODEL_CACHE_DIR: MODEL_VOLUME, STORAGE_DIR: SHARED_VOLUME},
    secrets=[modal.Secret.from_name("my-repo-secrets")],
    timeout=1800,
)
def process_gpu_pipeline(
    audio_path: str,
    job_id: str,
    src_lang: str,
    tgt_lang: str,
    separate_stems: bool = True,
) -> dict:
    if "/root" not in sys.path:
        sys.path.insert(0, "/root")
    
    SHARED_VOLUME.reload()
    import torch
    from pydub import AudioSegment
    from backend.demcus_service import DemucsBackend
    from backend.module.transcribe import transcribe_audio_whisperx_full
    from backend.module.translate import translate_segments
    from backend.db import Job, SessionLocal

    def update_status(status: str) -> None:
        status_db = SessionLocal()
        try:
            job = status_db.query(Job).filter(Job.job_id == job_id).first()
            if job:
                job.status = status
                status_db.commit()
        finally:
            status_db.close()

 
    # ---- 1. Demucs separation ----
    job_dir = Path(STORAGE_DIR) / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    vocals_path = str(job_dir / "isolated_vocals.wav")
    background_path = str(job_dir / "background_track.wav")
    target_transcription_audio = audio_path
    reference_background_clean = False

    if separate_stems:
        update_status("separating_audio")
        print(f"[{job_id}] Demucs Separation")

        demucs_worker = DemucsBackend(
            model_name="htdemucs",
            device="cuda",
        )

        with open(audio_path, "rb") as f:
            raw_audio_bytes = f.read()

        stems = demucs_worker.separate_stems(
            raw_audio_bytes,
            stems=["vocals", "no_vocals"],
        )

        with open(vocals_path, "wb") as f:
            f.write(stems["vocals"])

        with open(background_path, "wb") as f:
            f.write(stems["no_vocals"])

        # Diagnose the actual files produced by Demucs
        original = AudioSegment.from_file(audio_path)
        vocals = AudioSegment.from_file(vocals_path)
        background = AudioSegment.from_file(background_path)

        print(f"[AUDIO] Original duration: {len(original)} ms")
        print(f"[AUDIO] Vocals duration: {len(vocals)} ms")
        print(f"[AUDIO] Background duration: {len(background)} ms")
        print(f"[AUDIO] Original RMS: {original.dBFS:.2f} dBFS")
        print(f"[AUDIO] Vocals RMS: {vocals.dBFS:.2f} dBFS")
        print(f"[AUDIO] Background RMS: {background.dBFS:.2f} dBFS")

        target_transcription_audio = vocals_path
        reference_background_clean = True
        SHARED_VOLUME.commit()

        del demucs_worker
        gc.collect()
        torch.cuda.empty_cache()


    # ---- 2. WhisperX transcription ----
    update_status("transcribing_audio")
    print(f"[{job_id}] WhisperX Transcription")
    segments = transcribe_audio_whisperx_full(
        target_transcription_audio,
        src_lang,
        device="cuda",
        model_name="large-v3",
        compute_type=os.getenv("WHISPER_COMPUTE_TYPE", "float16"),
        batch_size=int(os.getenv("WHISPER_BATCH_SIZE", "4")),
        enable_diarization=True,
    )
    if not segments and separate_stems:
        print(f"[{job_id}] No speech found in isolated vocals; retrying original audio")
        target_transcription_audio = audio_path
        reference_background_clean = False
        segments = transcribe_audio_whisperx_full(
            audio_path,
            src_lang,
            device="cuda",
            model_name="large-v3",
            compute_type=os.getenv("WHISPER_COMPUTE_TYPE", "float16"),
            batch_size=int(os.getenv("WHISPER_BATCH_SIZE", "4")),
            enable_diarization=True,
        )
    if not segments:
        raise RuntimeError(
            "WhisperX found no speech in the audio. Check that the source contains "
            "audible speech and that the selected language is correct."
        )

    MODEL_VOLUME.commit()
    gc.collect()
    torch.cuda.empty_cache()

    # ---- 3. Translation ----
    update_status("translating_text")
    print(f"[{job_id}] Translation ({len(segments)} segments)")
    translated_segments = translate_segments(
        segments,
        src_lang,
        tgt_lang,
    )

    # ---- 4. Voice Cloning references ----
    update_status("preparing_voice")
    print(f"[{job_id}] Zonos Voice Cloning - Preparing speaker references")
    ref_source_path = target_transcription_audio

    def normalize_reference_clip(
        clip: AudioSegment,
        target_dbfs: float = -20.0,
        max_peak_dbfs: float = -1.0,
    ) -> AudioSegment:
        if clip.dBFS == float("-inf"):
            return clip
        gain = min(target_dbfs - clip.dBFS, max_peak_dbfs - clip.max_dBFS)
        return clip.apply_gain(gain)

    source_audio = AudioSegment.from_file(ref_source_path)
    speaker_reference_paths: dict[str, str] = {}
    for speaker in sorted({segment.get("speaker") for segment in segments if segment.get("speaker")}):
        speaker_audio = AudioSegment.empty()
        for segment in segments:
            if segment.get("speaker") != speaker:
                continue
            start_ms = max(0, int(float(segment.get("start", 0.0)) * 1000))
            end_ms = min(len(source_audio), int(float(segment.get("end", 0.0)) * 1000))
            if end_ms > start_ms:
                speaker_audio += source_audio[start_ms:end_ms]
            if len(speaker_audio) >= 10_000:
                break
        if len(speaker_audio) > 0:
            reference_path = job_dir / f"voice_reference_{speaker}.wav"
            reference_clip = normalize_reference_clip(speaker_audio[:10_000])
            reference_clip.export(str(reference_path), format="wav")
            speaker_reference_paths[str(speaker)] = str(reference_path)

    default_reference_path = job_dir / "voice_reference.wav"
    default_reference_clip = normalize_reference_clip(
        source_audio[: min(len(source_audio), 10_000)]
    )
    default_reference_clip.export(
        str(default_reference_path), format="wav"
    )
    speaker_reference_paths.setdefault("default", str(default_reference_path))

    SHARED_VOLUME.commit()

    (job_dir / ".zonos-ready").write_text("ready", encoding="utf-8")
    SHARED_VOLUME.commit()

    return {
        "translated_segments": translated_segments,
        "speaker_reference_audios": speaker_reference_paths,
        "speaker_reference_background_clean": reference_background_clean,
    }

# -------------------------------------------------------------
# STEP 3: Time-Stretch & Assembly
# -------------------------------------------------------------
def build_tts_polish_filter_chain(tempo_factor: float | None = None) -> str:
    filters = []
    if tempo_factor is not None and tempo_factor > 1.0:
        filters.append(f"atempo={tempo_factor:.3f}")

    filters.extend([
        "highpass=f=85:poles=2",
        "equalizer=f=240:t=q:w=1.4:g=-2.5",
        "equalizer=f=160:t=q:w=1.2:g=1.5",
        "equalizer=f=3200:t=q:w=1.2:g=2.5",
        "equalizer=f=6500:t=q:w=1.6:g=-3.5",
        "lowpass=f=14500:poles=2",
        "acompressor=threshold=-18dB:ratio=3:attack=12:release=140:knee=4:makeup=1.5",
        "aecho=0.8:0.88:12:0.12",
        "alimiter=limit=0.95:attack=5:release=50",
    ])
    return ",".join(filters)


@app.function(
    image=cpu_image,
    volumes={STORAGE_DIR: SHARED_VOLUME},
    secrets=[modal.Secret.from_name("my-repo-secrets")],
    timeout=900,
)
def assemble_and_finish_container(
    job_id: str,
    original_video_path: str,
    translated_segments: list[dict],
    webhook_url: str = "",
    is_video: bool = True,
    output_format: str = "wav",
) -> dict:
    from pydub import AudioSegment
    from pydub.generators import WhiteNoise
    if "/root" not in sys.path:
        sys.path.insert(0, "/root")
    from backend.storage import upload_public_file, upload_r2_file

    SHARED_VOLUME.reload()
    job_dir = os.path.join(STORAGE_DIR, job_id)
    os.makedirs(job_dir, exist_ok=True)
    
    final_audio_path = os.path.join(job_dir, f"dubbed_timeline.{output_format}")
    final_video_path = os.path.join(job_dir, "final_dubbed.mp4")

    background_path = os.path.join(job_dir, "background_track.wav")

    if os.path.exists(background_path):
        base_audio = AudioSegment.from_file(background_path)
        print(f"[ASSEMBLY] Using background stem: {background_path}")
    else:
        base_audio = AudioSegment.from_file(original_video_path)
        print("[ASSEMBLY] WARNING: No background stem; using original audio")

    timeline = AudioSegment.silent(duration=len(base_audio)).overlay(base_audio)
    room_tone = WhiteNoise().to_audio_segment(duration=len(timeline)).low_pass_filter(800)
    if room_tone.dBFS != float("-inf"):
        room_tone = room_tone.apply_gain(-50.0 - room_tone.dBFS)
    timeline = timeline.overlay(room_tone)

    for i, seg in enumerate(translated_segments):
        raw_seg_file = os.path.join(job_dir, f"raw_seg_{i}.wav")
        if not os.path.exists(raw_seg_file):
            continue

        start_ms = int(seg["start"] * 1000)
        target_dur_ms = int((seg["end"] - seg["start"]) * 1000)
        if target_dur_ms <= 0:
            continue

        if i + 1 < len(translated_segments):
            next_start_ms = int(translated_segments[i + 1]["start"] * 1000)
            max_allowed_ms = max(target_dur_ms, next_start_ms - start_ms - 50)
        else:
            max_allowed_ms = max(target_dur_ms, len(timeline) - start_ms)

        seg_audio = AudioSegment.from_file(raw_seg_file)
        actual_dur_ms = len(seg_audio)
        if actual_dur_ms <= 0:
            continue

        tempo_factor = None
        if actual_dur_ms > max_allowed_ms:
            tempo_factor = min(actual_dur_ms / max_allowed_ms, 1.35)

        processed_file = os.path.join(job_dir, f"processed_seg_{i}.wav")
        polish_cmd = [
            "ffmpeg", "-y", "-i", raw_seg_file,
            "-filter:a", build_tts_polish_filter_chain(tempo_factor),
            "-c:a", "pcm_s16le", "-ar", "44100",
            processed_file,
        ]
        polish_result = subprocess.run(
            polish_cmd, capture_output=True, check=False, text=True
        )
        if polish_result.returncode != 0 or not os.path.exists(processed_file):
            raise RuntimeError(
                f"FFmpeg TTS post-processing failed for segment {i}: {polish_result.stderr}"
            )
        processed_clip = AudioSegment.from_file(processed_file)

        if processed_clip.dBFS != float("-inf"):
            gain = min(-18.0 - processed_clip.dBFS, -1.0 - processed_clip.max_dBFS)
            processed_clip = processed_clip.apply_gain(gain)

        processed_clip = processed_clip.fade_in(20).fade_out(30)

        if len(processed_clip) > max_allowed_ms:
            processed_clip = processed_clip[:max_allowed_ms].fade_out(30)

        timeline = timeline.overlay(processed_clip, position=start_ms)

    timeline.export(final_audio_path, format=output_format)

    if is_video:
        cmd_merge = [
            "ffmpeg", "-y",
            "-i", original_video_path,
            "-i", final_audio_path,
            "-c:v", "copy",
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c:a", "aac",
            "-shortest",
            final_video_path,
        ]
        result = subprocess.run(cmd_merge, capture_output=True, check=False, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"FFmpeg merge failed: {result.stderr}")

    output_uploader = upload_r2_file if os.getenv("R2_BUCKET_NAME") else upload_public_file
    audio_url = output_uploader(Path(final_audio_path), job_id, "audio")
    video_url = output_uploader(Path(final_video_path), job_id, "video") if is_video else None
    public_url = video_url or audio_url

    if webhook_url:
        try:
            requests.post(
                webhook_url,
                json={"job_id": job_id, "status": "COMPLETED", "download_url": public_url},
                timeout=10,
            )
        except requests.RequestException:
            pass

    SHARED_VOLUME.commit()
    return {"audio_url": audio_url, "video_url": video_url, "download_url": public_url}


# -------------------------------------------------------------
# STEP 4: Main Orchestrator Function
# -------------------------------------------------------------
@app.function(
    image=cpu_image,
    volumes={STORAGE_DIR: SHARED_VOLUME},
    secrets=[modal.Secret.from_name("my-repo-secrets")],
    timeout=1800,
)
def run_modal_job(
    job_id: str,
    source_path: str,
    is_video: bool,
    source_language: str,
    target_language: str,
    output_format: str,
    enhance_audio: bool,
    translated_segments: list[dict] | None = None,
    job_name: str = "initial-dubbing",
) -> dict:
    if "/root" not in sys.path:
        sys.path.insert(0, "/root")
    from backend.db import BetaToken, Job, SessionLocal
    from backend.storage import upload_public_file, upload_r2_file

    job_id = str(job_id).replace("\x00", "").strip()
    job_name = str(job_name).replace("\x00", "").strip() or "dubbing"
    is_edit = translated_segments is not None
    job_dir = Path(STORAGE_DIR) / job_id
    SHARED_VOLUME.reload()

    job_dir.mkdir(parents=True, exist_ok=True)
    if not is_edit:
        (job_dir / ".zonos-ready").unlink(missing_ok=True)
        (job_dir / ".zonos-failed").unlink(missing_ok=True)
    
    def ensure_job_exists() -> None:
        db = SessionLocal()
        try:
            if not db.query(Job).filter(Job.job_id == job_id).first():
                raise RuntimeError(f"Job not found: {job_id}")
        finally:
            db.close()

    def update_job(
        status: str | None = None,
        transcript_url: str | None = None,
    ) -> None:
        db = SessionLocal()
        try:
            job = db.query(Job).filter(Job.job_id == job_id).first()
            if not job:
                raise RuntimeError(f"Job not found: {job_id}")
            if status is not None:
                job.status = status
            if transcript_url is not None:
                job.transcript_url = transcript_url
            db.commit()
        finally:
            db.close()

    def complete_job(result: dict) -> None:
        db = SessionLocal()
        try:
            job = db.query(Job).filter(Job.job_id == job_id).first()
            if not job:
                raise RuntimeError(f"Job not found: {job_id}")
            job.audio_url = result["audio_url"]
            job.video_url = result["video_url"]
            job.download_url = result["download_url"]
            job.status = "completed"
            db.commit()

            settle_token = db.query(BetaToken).filter(
                BetaToken.active_job_id == job_id
            ).with_for_update().first()
            if settle_token:
                settle_token.used_seconds += settle_token.reserved_seconds
                settle_token.reserved_seconds = 0
                settle_token.active_job_id = None
                db.commit()
        finally:
            db.close()

    def fail_job(exc: Exception) -> None:
        db = SessionLocal()
        try:
            job = db.query(Job).filter(Job.job_id == job_id).first()
            if job:
                job.status = "failed"
                job.error = str(exc)[:500]
                db.commit()

            settle_token = db.query(BetaToken).filter(
                BetaToken.active_job_id == job_id
            ).with_for_update().first()
            if settle_token:
                settle_token.reserved_seconds = 0
                settle_token.active_job_id = None
                db.commit()
        finally:
            db.close()

    ensure_job_exists()

    try:
        update_job(status="processing")

        if is_edit:
            source_candidates = list(job_dir.glob("input.*"))
            if not source_candidates:
                raise FileNotFoundError(f"Source media was not found for job {job_id}.")
            source_path = str(source_candidates[0])
            is_video = source_candidates[0].suffix.lower().lstrip(".") in {
                "mp4", "mov", "avi", "mkv", "webm"
            }

        update_job(status="starting_voice_worker")
        print(f"[{job_id}] Starting Modal job '{job_name}'")

        zonos_worker_instance = generate_zonos_speech_worker()
        zonos_warmup_call = zonos_worker_instance.warmup.spawn(job_id)

        def generate_and_finish(
            segments: list[dict],
            speaker_reference_background_clean: bool = False,
        ) -> dict:
            zonos_warmup_call.get()

            update_job(status="generating_speech")
            default_reference = str(job_dir / "voice_reference.wav")
            texts = []
            output_paths = []
            reference_audios = []
            languages = []
            clean_reference_flags = []
            for raw_path in job_dir.glob("raw_seg_*.wav"):
                raw_path.unlink()

            for index, segment in enumerate(segments):
                translated_text = str(segment.get("translated", "")).strip()
                if not translated_text:
                    continue
                speaker = str(segment.get("speaker", "default"))
                speaker_reference = job_dir / f"voice_reference_{speaker}.wav"
                texts.append(translated_text)
                output_paths.append(str(job_dir / f"raw_seg_{index}.wav"))
                reference_audios.append(
                    str(speaker_reference if speaker_reference.exists() else default_reference)
                )
                languages.append(target_language)
                clean_reference_flags.append(speaker_reference_background_clean)

            if texts:
                list(
                    zonos_worker_instance.generate.map(
                        texts,
                        output_paths,
                        reference_audios,
                        languages,
                        clean_reference_flags,
                    )
                )

            (job_dir / "translated_segments.json").write_text(
                json.dumps(segments), encoding="utf-8"
            )
            SHARED_VOLUME.commit()

            update_job(status="assembling")
            result = assemble_and_finish_container.remote(
                job_id, source_path, segments, "", is_video, output_format
            )
            complete_job(result)
            return {
                "audioUrl": result["audio_url"],
                "videoUrl": result["video_url"],
                "downloadUrl": result["download_url"],
            }

        if is_edit:
            return generate_and_finish(translated_segments)

        update_job(status="extracting_audio")
        working_audio_path = extract_audio_container.remote(job_id, source_path)

        update_job(status="transcribing_and_translating")
        
        # 1. Start the transcription process without blocking the Zonos warm-up.
        gpu_pipeline_call = process_gpu_pipeline.spawn(
            working_audio_path,
            job_id,
            source_language,
            target_language,
            separate_stems=enhance_audio,
        )

        gpu_results = gpu_pipeline_call.get()

        translated_segments = gpu_results["translated_segments"]
        transcript_path = job_dir / f"{job_id}_transcript.txt"
        transcript_path.write_text(
            "\n".join(
                f"[{segment['start']:.3f} - {segment['end']:.3f}] "
                f"{segment.get('text', '')} -> {segment.get('translated', '')}"
                for segment in translated_segments
            ),
            encoding="utf-8",
        )
        SHARED_VOLUME.commit()
        output_uploader = upload_r2_file if os.getenv("R2_BUCKET_NAME") else upload_public_file
        transcript_url = output_uploader(transcript_path, job_id, "transcript")
        update_job(transcript_url=transcript_url)
        return generate_and_finish(
            translated_segments,
            gpu_results["speaker_reference_background_clean"],
        )
    except Exception as exc:
        if "zonos_warmup_call" in locals():
            (job_dir / ".zonos-failed").write_text(str(exc)[:500], encoding="utf-8")
            SHARED_VOLUME.commit()
        fail_job(exc)
        raise

@app.function(
    image=cpu_image,
    volumes={STORAGE_DIR: SHARED_VOLUME},
    secrets=[modal.Secret.from_name("my-repo-secrets")],
    timeout=900,
)
@modal.asgi_app()
def fastapi_app():
    if "/root" not in sys.path:
        sys.path.insert(0, "/root")
    os.environ.setdefault("DUBBING_USE_MODAL_WORKERS", "1")
    os.environ.setdefault("MODAL_PIPELINE", "1")

    from backend.app import app as local_fastapi_app
    return local_fastapi_app

# modal run modal_app.py::create_beta_token --minutes 5 --expires-days 7
