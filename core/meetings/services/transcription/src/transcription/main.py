"""
Vexa-Compatible Transcription Service (PoC)
Implements OpenAI Whisper API format for seamless integration with Vexa
"""
import os
import io
import time
import logging
import asyncio
import threading
import uuid
import httpx
import json
import secrets
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any, Tuple, AsyncIterator
import numpy as np
import soundfile as sf
from fastapi import FastAPI, File, UploadFile, Form, HTTPException, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.security import APIKeyHeader, HTTPBasic, HTTPBasicCredentials
import uvicorn
from faster_whisper import WhisperModel
# faster-whisper uses CTranslate2 internally (no PyTorch needed)

# Logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Configuration
WORKER_ID = os.getenv("WORKER_ID", "1")
MODEL_SIZE = os.getenv("MODEL_SIZE", "large-v3")

# Device detection: Use environment variable or default to cuda for GPU containers
# CTranslate2 (used by faster-whisper) will automatically detect and use CUDA if available
# Normalized once here so every later `DEVICE == "..."` comparison in this file (health check,
# CPU thread setup, the concurrency default below) sees a clean value regardless of stray
# whitespace or casing (e.g. "CUDA", " cpu ") in the operator-set env var.
DEVICE = os.getenv("DEVICE", "cuda").strip().lower()

# Compute type optimization: Use INT8 for optimal VRAM efficiency
# Research shows: large-v3-turbo + INT8 = ~2.1 GB VRAM (validated)
# Provides 50-60% VRAM reduction with minimal accuracy loss (~1-2% WER increase)
COMPUTE_TYPE_ENV = os.getenv("COMPUTE_TYPE", "").strip().lower()
if COMPUTE_TYPE_ENV:
    COMPUTE_TYPE = COMPUTE_TYPE_ENV
else:
    # Default to INT8 for both GPU and CPU (optimal balance of speed, memory, and accuracy)
    COMPUTE_TYPE = "int8"

# CPU threads configuration (for CPU mode optimization)
CPU_THREADS = int(os.getenv("CPU_THREADS", "0"))  # 0 = auto-detect

# Quality / decoding parameters (optional)
def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, None)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "y", "on")

def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, None)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning(f"Invalid int env {name}={raw!r}, using default {default}")
        return default

def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, None)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning(f"Invalid float env {name}={raw!r}, using default {default}")
        return default

# Transcription defaults (can be overridden via env)
BEAM_SIZE = _env_int("BEAM_SIZE", 5)
BEST_OF = _env_int("BEST_OF", 5)
COMPRESSION_RATIO_THRESHOLD = _env_float("COMPRESSION_RATIO_THRESHOLD", 1.8)
LOG_PROB_THRESHOLD = _env_float("LOG_PROB_THRESHOLD", -1.0)
NO_SPEECH_THRESHOLD = _env_float("NO_SPEECH_THRESHOLD", 0.6)
CONDITION_ON_PREVIOUS_TEXT = _env_bool("CONDITION_ON_PREVIOUS_TEXT", False)
PROMPT_RESET_ON_TEMPERATURE = _env_float("PROMPT_RESET_ON_TEMPERATURE", 0.3)
REPETITION_PENALTY = _env_float("REPETITION_PENALTY", 1.1)
NO_REPEAT_NGRAM_SIZE = _env_int("NO_REPEAT_NGRAM_SIZE", 3)

# VAD parameters
VAD_FILTER = _env_bool("VAD_FILTER", True)
VAD_FILTER_THRESHOLD = _env_float("VAD_FILTER_THRESHOLD", 0.5)
VAD_MIN_SILENCE_DURATION_MS = _env_int("VAD_MIN_SILENCE_DURATION_MS", 160)
VAD_MAX_SPEECH_DURATION_S = _env_float("VAD_MAX_SPEECH_DURATION_S", 15.0)  # max segment length before forced split

# Temperature fallback chain
USE_TEMPERATURE_FALLBACK = _env_bool("USE_TEMPERATURE_FALLBACK", False)
TEMPERATURE_FALLBACK_CHAIN = [0.0, 0.2, 0.4, 0.6, 0.8, 1.0]

# Optional Deepgram shadow transcription. Whisper remains the primary backend.
DEEPGRAM_ENABLED = _env_bool("DEEPGRAM_ENABLED", False)
DEEPGRAM_API_KEY = os.getenv("DEEPGRAM_API_KEY", "").strip()
DEEPGRAM_MODEL = os.getenv("DEEPGRAM_MODEL", "nova-3").strip()
DEEPGRAM_LANGUAGE = os.getenv("DEEPGRAM_LANGUAGE", "en").strip()
DEEPGRAM_TIMEOUT_S = _env_float("DEEPGRAM_TIMEOUT_S", 60.0)
DEEPGRAM_MAX_IN_FLIGHT = max(1, _env_int("DEEPGRAM_MAX_IN_FLIGHT", 4))
DEEPGRAM_SHADOW_MAX_RECORDS = max(1, _env_int("DEEPGRAM_SHADOW_MAX_RECORDS", 50))

_deepgram_in_flight = 0
_deepgram_in_flight_lock = threading.Lock()
_deepgram_tasks: set[asyncio.Task] = set()
_deepgram_shadow_records: OrderedDict[str, Dict[str, Any]] = OrderedDict()
_deepgram_shadow_records_lock = threading.Lock()
_deepgram_shadow_revision = 0


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _create_deepgram_shadow_record(request_id: str, request_received_at: str) -> None:
    global _deepgram_shadow_revision
    record = {
        "request_id": request_id,
        "request_received_at": request_received_at,
        "audio_duration_seconds": None,
        "model": DEEPGRAM_MODEL,
        "deepgram_request_started_at": None,
        "deepgram_response_received_at": None,
        "deepgram_processing_seconds": None,
        "result_published_at": None,
        "status": "Pending",
        "transcript": None,
        "error": None,
    }
    with _deepgram_shadow_records_lock:
        _deepgram_shadow_records[request_id] = record
        while len(_deepgram_shadow_records) > DEEPGRAM_SHADOW_MAX_RECORDS:
            _deepgram_shadow_records.popitem(last=False)
        _deepgram_shadow_revision += 1


def _update_deepgram_shadow_record(request_id: str, **changes: Any) -> None:
    global _deepgram_shadow_revision
    with _deepgram_shadow_records_lock:
        record = _deepgram_shadow_records.get(request_id)
        if record is None:
            return
        record.update(changes)
        _deepgram_shadow_revision += 1


def _deepgram_shadow_snapshot() -> Tuple[int, List[Dict[str, Any]]]:
    with _deepgram_shadow_records_lock:
        return (
            _deepgram_shadow_revision,
            [dict(record) for record in reversed(_deepgram_shadow_records.values())],
        )


def _fail_deepgram_shadow(request_id: str, message: str, **details: Any) -> None:
    details.update(
        status="Failed",
        error=message,
        result_published_at=_utc_now(),
    )
    _update_deepgram_shadow_record(request_id, **details)


def _reserve_deepgram_slot() -> bool:
    global _deepgram_in_flight
    with _deepgram_in_flight_lock:
        if _deepgram_in_flight >= DEEPGRAM_MAX_IN_FLIGHT:
            return False
        _deepgram_in_flight += 1
        return True


def _release_deepgram_slot() -> None:
    global _deepgram_in_flight
    with _deepgram_in_flight_lock:
        _deepgram_in_flight = max(0, _deepgram_in_flight - 1)


async def _run_deepgram_shadow(
    audio_bytes: bytes,
    content_type: str,
    request_id: str,
    language: Optional[str],
) -> None:
    request_started = time.perf_counter()
    request_started_at = _utc_now()
    response_received_at = None
    processing_seconds = None
    try:
        _update_deepgram_shadow_record(
            request_id,
            deepgram_request_started_at=request_started_at,
        )
        params = {
            "model": DEEPGRAM_MODEL,
            "smart_format": "true",
            "utterances": "true",
            "language": language or DEEPGRAM_LANGUAGE,
        }
        headers = {
            "Authorization": f"Token {DEEPGRAM_API_KEY}",
            "Content-Type": content_type,
        }

        async with httpx.AsyncClient(timeout=DEEPGRAM_TIMEOUT_S) as client:
            response = await client.post(
                "https://api.deepgram.com/v1/listen",
                params=params,
                headers=headers,
                content=audio_bytes,
            )
            response_received_at = _utc_now()
            processing_seconds = round(time.perf_counter() - request_started, 3)
            response.raise_for_status()

        result = response.json()
        channels = result.get("results", {}).get("channels", [])
        alternatives = channels[0].get("alternatives", []) if channels else []
        transcript = alternatives[0].get("transcript", "") if alternatives else ""
        utterances = result.get("results", {}).get("utterances", [])
        published_at = _utc_now()
        _update_deepgram_shadow_record(
            request_id,
            deepgram_response_received_at=response_received_at,
            deepgram_processing_seconds=processing_seconds,
            result_published_at=published_at,
            status="Completed",
            transcript=transcript,
            error=None,
        )

        logger.info(
            f"[SHADOW][{request_id}] Deepgram completed in "
            f"{processing_seconds:.2f}s - "
            f"utterances={len(utterances)}, transcript={transcript!r}"
        )
    except asyncio.CancelledError:
        _fail_deepgram_shadow(
            request_id,
            "Deepgram request was cancelled",
            deepgram_processing_seconds=round(time.perf_counter() - request_started, 3),
        )
        raise
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        if processing_seconds is None:
            processing_seconds = round(time.perf_counter() - request_started, 3)
        _fail_deepgram_shadow(
            request_id,
            f"Deepgram HTTP {status_code}",
            deepgram_response_received_at=response_received_at,
            deepgram_processing_seconds=processing_seconds,
        )
        logger.error(f"[SHADOW][{request_id}] Deepgram HTTP {status_code}")
    except Exception as exc:
        if processing_seconds is None:
            processing_seconds = round(time.perf_counter() - request_started, 3)
        _fail_deepgram_shadow(
            request_id,
            f"Deepgram request failed ({type(exc).__name__})",
            deepgram_response_received_at=response_received_at,
            deepgram_processing_seconds=processing_seconds,
        )
        logger.error(
            f"[SHADOW][{request_id}] Deepgram failed: {type(exc).__name__}"
        )
    finally:
        _release_deepgram_slot()


def _schedule_deepgram_shadow(
    audio_bytes: bytes,
    content_type: str,
    request_id: str,
    language: Optional[str],
    request_received_at: str,
) -> None:
    _create_deepgram_shadow_record(request_id, request_received_at)

    if not DEEPGRAM_ENABLED:
        _fail_deepgram_shadow(request_id, "Deepgram shadow is disabled.")
        return

    if not DEEPGRAM_API_KEY:
        _fail_deepgram_shadow(request_id, "Deepgram API key is not configured.")
        return

    if not audio_bytes:
        _fail_deepgram_shadow(request_id, "No audio was received.")
        return

    if not _reserve_deepgram_slot():
        message = (
            "Deepgram concurrency limit reached; this request was skipped."
        )
        _fail_deepgram_shadow(request_id, message)
        logger.warning(
            f"[SHADOW][{request_id}] Deepgram skipped: "
            f"maximum in-flight requests reached ({DEEPGRAM_MAX_IN_FLIGHT})"
        )
        return

    try:
        task = asyncio.create_task(
            _run_deepgram_shadow(audio_bytes, content_type, request_id, language)
        )
        _deepgram_tasks.add(task)
        task.add_done_callback(_deepgram_tasks.discard)
        logger.info(
            f"[SHADOW][{request_id}] Deepgram copy scheduled "
            f"({len(audio_bytes)} bytes, content_type={content_type})"
        )
    except Exception as exc:
        _release_deepgram_slot()
        _fail_deepgram_shadow(
            request_id,
            f"Deepgram task could not be scheduled ({type(exc).__name__})",
        )
        logger.error(
            f"[SHADOW][{request_id}] Could not schedule Deepgram: "
            f"{type(exc).__name__}"
        )


def _looks_like_silence(segments: List[Dict[str, Any]]) -> bool:
    """Heuristic: treat as silence if all segments look like no-speech."""
    if not segments:
        return True
    for s in segments:
        if not (
            float(s.get("no_speech_prob", 0.0)) > NO_SPEECH_THRESHOLD
            and float(s.get("avg_logprob", 0.0)) < LOG_PROB_THRESHOLD
        ):
            return False
    return True

def _looks_like_hallucination(segments: List[Dict[str, Any]]) -> bool:
    """Heuristic: reject segments that look like hallucinations / low-confidence."""
    for s in segments:
        if float(s.get("compression_ratio", 0.0)) > COMPRESSION_RATIO_THRESHOLD:
            return True
        if float(s.get("avg_logprob", 0.0)) < LOG_PROB_THRESHOLD:
            return True
    return False

# API Token Authentication
API_TOKEN = os.getenv("API_TOKEN", "").strip()
API_KEY_HEADER = APIKeyHeader(name="X-API-Key", auto_error=False)
HTTP_BASIC = HTTPBasic(auto_error=False, realm="Deepgram comparison")

async def verify_api_token(
    request: Request,
    api_key: Optional[str] = Depends(API_KEY_HEADER)
) -> bool:
    """Verify API token - supports both X-API-Key and Authorization Bearer"""
    if not API_TOKEN:
        # If no token configured, allow all requests (backward compatibility)
        logger.warning("API_TOKEN not configured - allowing all requests")
        return True
    
    # Try X-API-Key header first
    if api_key and api_key == API_TOKEN:
        return True
    
    # Try Authorization Bearer header (for compatibility)
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header.replace("Bearer ", "").strip()
        if token == API_TOKEN:
            return True
    
    logger.warning(f"Invalid or missing API token - X-API-Key: {api_key is not None}, Authorization: {bool(auth_header)}")
    raise HTTPException(
        status_code=401,
        detail="Invalid or missing API token"
    )


async def verify_deepgram_comparison_access(
    request: Request,
    api_key: Optional[str] = Depends(API_KEY_HEADER),
    credentials: Optional[HTTPBasicCredentials] = Depends(HTTP_BASIC),
) -> bool:
    if not API_TOKEN:
        raise HTTPException(
            status_code=503,
            detail="Deepgram comparison requires API_TOKEN to be configured",
        )

    if (
        credentials
        and credentials.username == "vexa"
        and secrets.compare_digest(credentials.password, API_TOKEN)
    ):
        return True

    try:
        return await verify_api_token(request, api_key)
    except HTTPException as exc:
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing API token",
            headers={"WWW-Authenticate": 'Basic realm="Deepgram comparison"'},
        ) from exc


_VEXA_ENV = os.getenv("VEXA_ENV", "development")
_PUBLIC_DOCS = _VEXA_ENV != "production"
app = FastAPI(
    title="Vexa Transcription Service",
    description="OpenAI Whisper API compatible transcription service",
    version="1.0.0",
    docs_url="/docs" if _PUBLIC_DOCS else None,
    redoc_url="/redoc" if _PUBLIC_DOCS else None,
    openapi_url="/openapi.json" if _PUBLIC_DOCS else None,
)

# Global model instance
model: Optional[WhisperModel] = None

# Load management: Global concurrency limit and bounded queue
# These settings control how many transcription requests can be processed concurrently.
# CTranslate2 serializes ops per device, so concurrent requests queue on it.
# RTX 4090 benchmarks (2026-03-08): 20 concurrent handles fine, latency ~3s worst case - that
# number is GPU-specific. On CPU each admitted job only gets 1/Nth of the cores, so the same
# 20 means every job runs proportionally slower, none finish in bounded time, the semaphore
# never releases, and every request after that 503s forever (2026-08-13 CPU deadlock incident).
# Default is therefore device-aware; an operator-set env var always wins over the default.
# MAX_ACTIVE_REQUESTS is the preferred name; MAX_CONCURRENT_TRANSCRIPTIONS is kept for compatibility.
def _default_max_concurrent(device: str) -> int:
    """Only an explicit "cuda" gets the RTX-4090-benchmarked 20; everything else (cpu, auto, mps,
    or any other faster-whisper device string) gets the small CPU-safe cap. Inverted on purpose:
    faster-whisper's "auto" resolves to whatever CTranslate2 finds at runtime - which can be CPU -
    so it must not silently inherit the GPU default just because it isn't the literal "cpu". 2
    lets a couple of requests overlap without each one starving for cores on a typical (8-16
    core) CPU box - tune via MAX_ACTIVE_REQUESTS if your hardware differs."""
    return 20 if device == "cuda" else 2


MAX_CONCURRENT_TRANSCRIPTIONS = _env_int(
    "MAX_ACTIVE_REQUESTS", _env_int("MAX_CONCURRENT_TRANSCRIPTIONS", _default_max_concurrent(DEVICE))
)
MAX_QUEUE_SIZE = _env_int("MAX_QUEUE_SIZE", 10)  # Max requests waiting in queue

# Backpressure strategy:
# - If FAIL_FAST_WHEN_BUSY=true, we do NOT wait in a queue; we immediately return 503 so callers
#   callers can keep buffering and submit a newer/larger window later.
FAIL_FAST_WHEN_BUSY = _env_bool("FAIL_FAST_WHEN_BUSY", True)
BUSY_RETRY_AFTER_S = _env_int("BUSY_RETRY_AFTER_S", 1)
REALTIME_RESERVED_SLOTS = _env_int("REALTIME_RESERVED_SLOTS", 1)

# Bound on the ENTIRE per-request transcription work - all temperature-fallback attempts
# together (see the for-loop below), not each attempt individually. The semaphore permit for a
# request is only released in the handler's `finally`, which only runs once this awaited work
# returns - so work that never returns (pathological input, a hang inside
# CTranslate2/faster-whisper, thread contention under load) would hold its permit forever
# regardless of how small MAX_CONCURRENT_TRANSCRIPTIONS is. This is a backstop independent of the
# concurrency default above.
#
# What this DOES guarantee: the semaphore permit is always reclaimed within TRANSCRIPTION_TIMEOUT_S.
# What it does NOT guarantee: asyncio.wait_for only cancels the await - concurrent.futures.Future
# .cancel() is a no-op once a thread has started, so the underlying thread keeps running the real
# call to completion (or forever) and keeps occupying its transcription_executor slot. A reclaimed
# permit is only useful because that executor is sized with headroom over MAX_CONCURRENT_TRANSCRIPTIONS
# (see below) - without that headroom the next admitted request just queues behind the zombie
# thread and reclaiming the permit buys nothing. A genuinely hung native call still burns one
# thread and its CPU core for good; actually killing it would need subprocess isolation, which is
# deliberately out of scope here - this is a mitigation, not a hard kill switch.
#
# This is a HANG BACKSTOP, not a latency governor. Its only job is to guarantee the semaphore
# permit above is eventually reclaimed when model.transcribe() itself never returns; it is not
# meant to bound how long a legitimate transcription is allowed to run, and should fire rarely or
# never in normal operation. Do NOT align it under the bot's own 30s per-attempt
# AbortController (core/meetings/modules/whisper/src/transcription-client.ts:241-242): a bound
# below real worst-case work turns every full-size chunk into a guaranteed 504, which is a worse
# outage than the hang this backstop exists to catch. The client abandoning an attempt at 30s and
# the server going on to burn time on it anyway is accepted waste - the alternative (this timeout
# cutting off a transcription that was legitimately about to finish correctly) is worse.
#
# Measured 2026-08-13 on the reference CPU deployment this default is sized for (12-core NAS,
# DEVICE=cpu, COMPUTE_TYPE=int8, MODEL_SIZE=large-v3-turbo, MAX_ACTIVE_REQUESTS=2,
# CPU_THREADS=6, single request, zero contention): a ~30s audio chunk - the gmeet lane's
# maxBufferDuration hard cap, i.e. the largest chunk this service is ever handed - took 28.5-29.0s
# of wall clock per attempt (two runs: total=29.047187s http=200 and total=28.509628s http=200;
# faster-whisper's own log for the second run: "completed in 28.51s - Duration: 29.95s"). That is
# ~0.95x realtime: this CPU/model combination cannot keep pace with a live meeting no matter how
# concurrency is tuned, and a single legitimate attempt already sits close to 29s - a 25s bound
# would 504 every full-size chunk on exactly the deployment this fix targets. 120s leaves ~4x
# margin over that measured per-attempt time. Do not re-tighten this from guesswork; re-measure on
# the target hardware first. Note this bound covers the WHOLE request, not one attempt - with
# USE_TEMPERATURE_FALLBACK enabled, up to 6 attempts share this one budget, not 120s each; raise
# TRANSCRIPTION_TIMEOUT_S accordingly on CPU deployments that also enable temperature fallback.
TRANSCRIPTION_TIMEOUT_S = _env_float("TRANSCRIPTION_TIMEOUT_S", 120.0)

# Semaphore to limit concurrent transcriptions (protects GPU/CPU from overload)
transcription_semaphore = asyncio.Semaphore(MAX_CONCURRENT_TRANSCRIPTIONS)

# Thread pool for running blocking transcription calls. Sized ONE THREAD LARGER than the
# semaphore on purpose: TRANSCRIPTION_TIMEOUT_S above can only reclaim the semaphore permit, not
# the thread a timed-out call is still running in (see that comment) - a same-sized pool would let
# a freshly-admitted request find every thread busy (N-1 live requests + 1 zombie) and queue
# behind the zombie, making the reclaimed permit useless. +1 covers exactly one in-flight zombie,
# which is what a single timed-out request produces. If more than one request times out at once,
# later ones still queue behind the earlier zombies - that residual ceiling is accepted, not
# solved, here (see the comment above).
transcription_executor = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_TRANSCRIPTIONS + 1)

# Queue to track waiting requests (for 429/503 responses when full)
# We use a simple counter since FastAPI doesn't have a built-in queue
waiting_requests = 0
waiting_requests_lock = asyncio.Lock()

# Active in-flight counters per tier for admission decisions.
active_realtime_requests = 0
active_deferred_requests = 0
active_requests_lock = asyncio.Lock()


def _normalize_transcription_tier(raw: Optional[str]) -> str:
    tier = (raw or "realtime").strip().lower()
    return tier if tier in ("realtime", "deferred") else "realtime"


def _deferred_capacity_available(active_rt: int, active_df: int) -> bool:
    deferred_limit = max(0, MAX_CONCURRENT_TRANSCRIPTIONS - REALTIME_RESERVED_SLOTS)
    total_active = active_rt + active_df
    return deferred_limit > 0 and active_df < deferred_limit and total_active < MAX_CONCURRENT_TRANSCRIPTIONS


def _is_cpu_unsafe_model_size(model_size: str) -> bool:
    """True for the "medium"/"large" model family, which deploy/transcription/docker-compose.cpu.yml
    already documents as unfit for a CPU worker: `medium` sheds load with 503 "Service busy" (a
    fresh self-host on a modest VM gets NO transcript) and large-v3-turbo (this service's default
    MODEL_SIZE) measures ~0.95x realtime on CPU - see the TRANSCRIPTION_TIMEOUT_S comment above.
    That compose file's own default is `small`, witnessed to keep pace on 4-6 vCPU.

    Prefix match, not substring: `distil-large-v3` does NOT start with "large" or "medium" - it's a
    distilled model built specifically to be faster, and nothing measured here says otherwise, so
    it must not be flagged alongside the family it was distilled from."""
    size = model_size.strip().lower()
    return size.startswith("medium") or size.startswith("large")


@app.on_event("startup")
async def startup_event():
    """Initialize Whisper model on startup"""
    global model
    logger.info(f"Worker {WORKER_ID} starting up...")
    logger.info(f"Device: {DEVICE}, Model: {MODEL_SIZE}, Compute: {COMPUTE_TYPE}")
    if DEEPGRAM_ENABLED and DEEPGRAM_API_KEY:
        logger.info(
            f"Deepgram shadow enabled - model={DEEPGRAM_MODEL}, "
            f"language={DEEPGRAM_LANGUAGE}, max_in_flight={DEEPGRAM_MAX_IN_FLIGHT}"
        )
    elif DEEPGRAM_ENABLED:
        logger.warning("Deepgram shadow enabled but DEEPGRAM_API_KEY is missing")
    else:
        logger.info("Deepgram shadow disabled")
    if DEVICE == "cpu" and _is_cpu_unsafe_model_size(MODEL_SIZE):
        logger.warning(
            f"Worker {WORKER_ID} running {MODEL_SIZE} on CPU - the medium/large model family "
            "is known not to keep pace with real-time meeting audio on CPU regardless of "
            "concurrency tuning (medium sheds load with 503 'Service busy'; large-v3-turbo "
            "measured ~0.95x realtime - a ~30s chunk takes ~29s to transcribe), and the "
            "client's 30s abort will fire on full-size chunks. Use a smaller MODEL_SIZE "
            "(e.g. small) or a GPU device for realtime workloads."
        )
    logger.info(
        "Quality params - "
        f"beam_size={BEAM_SIZE}, best_of={BEST_OF}, "
        f"cond_prev_text={CONDITION_ON_PREVIOUS_TEXT}, "
        f"compression_ratio_threshold={COMPRESSION_RATIO_THRESHOLD}, "
        f"log_prob_threshold={LOG_PROB_THRESHOLD}, "
        f"no_speech_threshold={NO_SPEECH_THRESHOLD}, "
        f"vad_filter={VAD_FILTER}, "
        f"repetition_penalty={REPETITION_PENALTY}, "
        f"no_repeat_ngram_size={NO_REPEAT_NGRAM_SIZE}"
    )
    
    try:
        # Build model initialization parameters
        model_kwargs = {
            "model_size_or_path": MODEL_SIZE,
            "device": DEVICE,
            "compute_type": COMPUTE_TYPE,
            "download_root": "/app/models"
        }
        
        # Add CPU threads for CPU mode (optimization from research)
        if DEVICE == "cpu" and CPU_THREADS > 0:
            model_kwargs["cpu_threads"] = CPU_THREADS
            logger.info(f"Worker {WORKER_ID} using {CPU_THREADS} CPU threads")
        
        model = WhisperModel(**model_kwargs)
        logger.info(f"Worker {WORKER_ID} ready - Model loaded successfully")
    except Exception as e:
        logger.error(f"Failed to load model: {e}")
        raise


@app.get("/health")
async def health_check():
    """Health check endpoint for load balancer"""
    health_status = {
        "status": "healthy" if model is not None else "unhealthy",
        "worker_id": WORKER_ID,
        "timestamp": datetime.utcnow().isoformat(),
        "model": MODEL_SIZE,
        "device": DEVICE,
        "gpu_available": DEVICE == "cuda",
    }
    
    if DEVICE == "cuda":
        # CTranslate2 (via faster-whisper) handles GPU automatically
        health_status["compute_type"] = COMPUTE_TYPE
    
    if model is None:
        return JSONResponse(content=health_status, status_code=503)
    
    return health_status


@app.post("/v1/audio/transcriptions")
async def transcribe_audio(
    request: Request,
    file: UploadFile = File(...),
    requested_model: str = Form(..., alias="model"),
    temperature: str = Form("0"),
    language: Optional[str] = Form(None),
    prompt: Optional[str] = Form(None),
    response_format: str = Form("verbose_json"),
    timestamp_granularities: str = Form("segment"),
    max_speech_duration_s: Optional[str] = Form(None),
    min_silence_duration_ms: Optional[str] = Form(None),
    transcription_tier_form: Optional[str] = Form(None, alias="transcription_tier"),
    task: str = Form("transcribe"),
    _: bool = Depends(verify_api_token)
):
    """
    OpenAI Whisper API compatible transcription endpoint
    
    Required by Vexa's RemoteTranscriber:
    - Accepts multipart/form-data with audio file
    - Returns verbose_json format with segments
    - Includes timing, language, and segment details
    
    Load management:
    - Limits concurrent transcriptions to prevent GPU/CPU overload
    - Returns 429/503 when queue is full to signal backpressure
    """
    if not requested_model:
        raise HTTPException(status_code=400, detail="Model parameter is required")
    request_received_at = _utc_now()
    comparison_id = uuid.uuid4().hex[:10]
    global waiting_requests, active_realtime_requests, active_deferred_requests

    tier_from_header = request.headers.get("X-Transcription-Tier")
    transcription_tier = _normalize_transcription_tier(transcription_tier_form or tier_from_header)

    semaphore_acquired = False
    waiting_counted = False
    active_counted = False
    
    # Load management: Check queue size before accepting request
    async with waiting_requests_lock:
        async with active_requests_lock:
            current_active_rt = active_realtime_requests
            current_active_df = active_deferred_requests

        if transcription_tier == "deferred":
            if not _deferred_capacity_available(current_active_rt, current_active_df):
                raise HTTPException(
                    status_code=503,
                    detail="Deferred tier is out of capacity. Please retry later.",
                    headers={"Retry-After": str(max(1, BUSY_RETRY_AFTER_S))},
                )
        # Fail-fast mode: don't accept work we can't start immediately.
        # This avoids "processing the first chunk" (small/old) and lets upstream buffer/coalesce.
        if FAIL_FAST_WHEN_BUSY and (transcription_semaphore.locked() or waiting_requests > 0):
            raise HTTPException(
                status_code=503,
                detail="Service busy. Please retry later.",
                headers={"Retry-After": str(max(1, BUSY_RETRY_AFTER_S))},
            )
        if waiting_requests >= MAX_QUEUE_SIZE:
            logger.warning(
                f"Worker {WORKER_ID} queue full ({waiting_requests}/{MAX_QUEUE_SIZE}). "
                f"Rejecting request with 503."
            )
            raise HTTPException(
                status_code=503,
                detail="Service temporarily overloaded. Please retry later.",
                headers={"Retry-After": str(max(1, BUSY_RETRY_AFTER_S))}
            )
        waiting_requests += 1
        waiting_counted = True
    
    try:
        # Acquire semaphore (blocks if MAX_CONCURRENT_TRANSCRIPTIONS is reached)
        await transcription_semaphore.acquire()
        semaphore_acquired = True
        
        async with waiting_requests_lock:
            if waiting_counted:
                waiting_requests -= 1
                waiting_counted = False

        async with active_requests_lock:
            if transcription_tier == "deferred":
                active_deferred_requests += 1
            else:
                active_realtime_requests += 1
            active_counted = True
        
        start_time = time.time()
        logger.info(
            f"Worker {WORKER_ID} received transcription request - "
            f"tier={transcription_tier}, filename: {file.filename}, content_type: {file.content_type}"
        )
        # Read audio file
        audio_bytes = await file.read()
        logger.info(f"Worker {WORKER_ID} read {len(audio_bytes)} bytes of audio data")

        _schedule_deepgram_shadow(
            audio_bytes=audio_bytes,
            content_type=file.content_type or "application/octet-stream",
            request_id=comparison_id,
            language=language,
            request_received_at=request_received_at,
        )
        
        # Convert to format suitable for faster-whisper
        # Use soundfile to properly decode audio formats (WAV, MP3, etc.)
        # Falls back to ffmpeg subprocess for formats soundfile can't handle (webm, opus, etc.)
        audio_io = io.BytesIO(audio_bytes)
        try:
            audio_array, sample_rate = sf.read(audio_io, dtype=np.float32)
            logger.info(f"Worker {WORKER_ID} decoded audio - shape: {audio_array.shape}, sample_rate: {sample_rate}")
        except Exception as e:
            logger.warning(f"Worker {WORKER_ID} soundfile failed ({e}), trying ffmpeg fallback")
            try:
                import subprocess, tempfile
                with tempfile.NamedTemporaryFile(suffix='.webm', delete=False) as tmp_in:
                    tmp_in.write(audio_bytes)
                    tmp_in_path = tmp_in.name
                tmp_out_path = tmp_in_path.replace('.webm', '.wav')
                result = subprocess.run(
                    ['ffmpeg', '-y', '-i', tmp_in_path, '-ar', '16000', '-ac', '1', '-f', 'wav', tmp_out_path],
                    capture_output=True, timeout=120
                )
                if result.returncode != 0:
                    raise RuntimeError(f"ffmpeg failed: {result.stderr.decode()[:500]}")
                audio_array, sample_rate = sf.read(tmp_out_path, dtype=np.float32)
                logger.info(f"Worker {WORKER_ID} decoded via ffmpeg - shape: {audio_array.shape}, sample_rate: {sample_rate}")
                import os
                os.unlink(tmp_in_path)
                os.unlink(tmp_out_path)
            except FileNotFoundError:
                logger.error(f"Worker {WORKER_ID} ffmpeg not installed - cannot decode non-WAV formats")
                raise HTTPException(status_code=400, detail=f"Failed to decode audio file: {e}. Install ffmpeg for webm/opus support.")
            except Exception as e2:
                logger.error(f"Worker {WORKER_ID} ffmpeg fallback also failed: {e2}")
                raise HTTPException(status_code=400, detail=f"Failed to decode audio file: {e2}")

        if sample_rate > 0 and len(audio_array):
            _update_deepgram_shadow_record(
                comparison_id,
                audio_duration_seconds=round(float(len(audio_array)) / sample_rate, 3),
            )
        
        # Ensure mono audio (convert stereo to mono if needed)
        if len(audio_array.shape) > 1:
            audio_array = np.mean(audio_array, axis=1)
            logger.info(f"Worker {WORKER_ID} converted to mono - shape: {audio_array.shape}")
        
        # Ensure audio is contiguous array
        audio_array = np.ascontiguousarray(audio_array, dtype=np.float32)
        
        # Transcribe (with optional temperature fallback)
        requested_temp = float(temperature) if temperature else 0.0
        temps = TEMPERATURE_FALLBACK_CHAIN if USE_TEMPERATURE_FALLBACK else [requested_temp]
        want_word_timestamps = "word" in timestamp_granularities

        # Per-request VAD overrides (with defaults from env)
        req_max_speech = float(max_speech_duration_s) if max_speech_duration_s else VAD_MAX_SPEECH_DURATION_S
        req_min_silence = int(min_silence_duration_ms) if min_silence_duration_ms else VAD_MIN_SILENCE_DURATION_MS

        logger.info(
            f"Worker {WORKER_ID} starting transcription - requested_temp: {requested_temp}, "
            f"temps: {temps}, language: {language}, task: {task}, vad_filter: {VAD_FILTER}, "
            f"max_speech={req_max_speech}s, min_silence={req_min_silence}ms"
        )

        best: Optional[Tuple[str, str, float, List[Dict[str, Any]]]] = None
        last_info = None
        last_segments: List[Dict[str, Any]] = []

        async def _run_temperature_attempts() -> None:
            # TRANSCRIPTION_TIMEOUT_S bounds ONE call to this coroutine (see below), i.e. the
            # whole request - every temperature-fallback attempt in `temps` together, not each
            # attempt individually. With USE_TEMPERATURE_FALLBACK on, temps has 6 entries; a
            # per-attempt bound would let a single request cost up to 6x TRANSCRIPTION_TIMEOUT_S.
            nonlocal best, last_info, last_segments
            for t in temps:
                # Run blocking transcription in thread pool to avoid blocking event loop
                def _transcribe_sync():
                    return model.transcribe(
                        audio_array,
                        language=language,
                        task=task,
                        initial_prompt=prompt,
                        temperature=t,
                        beam_size=BEAM_SIZE,
                        best_of=BEST_OF,
                        compression_ratio_threshold=COMPRESSION_RATIO_THRESHOLD,
                        log_prob_threshold=LOG_PROB_THRESHOLD,
                        no_speech_threshold=NO_SPEECH_THRESHOLD,
                        condition_on_previous_text=CONDITION_ON_PREVIOUS_TEXT,
                        prompt_reset_on_temperature=PROMPT_RESET_ON_TEMPERATURE,
                        repetition_penalty=REPETITION_PENALTY,
                        no_repeat_ngram_size=NO_REPEAT_NGRAM_SIZE,
                        vad_filter=VAD_FILTER,
                        vad_parameters={
                            "threshold": VAD_FILTER_THRESHOLD,
                            "min_silence_duration_ms": req_min_silence,
                            "max_speech_duration_s": req_max_speech,
                        },
                        word_timestamps=want_word_timestamps,
                    )

                segments_list, info = await asyncio.get_event_loop().run_in_executor(
                    transcription_executor, _transcribe_sync
                )
                last_info = info

                # Convert segments to list (faster-whisper returns generator)
                segments: List[Dict[str, Any]] = []
                for idx, segment in enumerate(segments_list):
                    seg_dict: Dict[str, Any] = {
                        "id": idx,
                        "seek": 0,
                        "start": segment.start,
                        "end": segment.end,
                        "text": segment.text,
                        "tokens": [],
                        "temperature": t,
                        "avg_logprob": segment.avg_logprob,
                        "compression_ratio": segment.compression_ratio,
                        "no_speech_prob": segment.no_speech_prob,
                        "audio_start": segment.start,
                        "audio_end": segment.end,
                    }
                    if want_word_timestamps and hasattr(segment, 'words') and segment.words:
                        seg_dict["words"] = [
                            {"word": w.word, "start": w.start, "end": w.end, "probability": w.probability}
                            for w in segment.words
                        ]
                    segments.append(seg_dict)
                last_segments = segments

                if _looks_like_silence(segments):
                    best = ("", info.language, getattr(info, 'language_probability', 0.0), 0.0, [])
                    logger.info(f"Worker {WORKER_ID} detected silence (temp={t})")
                    return

                is_hallucination = _looks_like_hallucination(segments)

                if not is_hallucination:
                    full_text = " ".join([s["text"].strip() for s in segments]).strip()
                    duration = segments[-1]["end"] if segments else 0.0
                    best = (full_text, info.language, getattr(info, 'language_probability', 0.0), duration, segments)
                    logger.info(f"Worker {WORKER_ID} accepted transcription (temp={t})")
                    return
                else:
                    logger.info(f"Worker {WORKER_ID} rejected transcription as hallucination/low-confidence (temp={t})")

        try:
            await asyncio.wait_for(_run_temperature_attempts(), timeout=TRANSCRIPTION_TIMEOUT_S)
        except asyncio.TimeoutError:
            logger.error(
                f"Worker {WORKER_ID} transcription exceeded TRANSCRIPTION_TIMEOUT_S="
                f"{TRANSCRIPTION_TIMEOUT_S}s for the whole request (temps={temps}) - "
                "aborting so the slot is freed"
            )
            raise HTTPException(status_code=504, detail="Transcription timed out")

        if best is None:
            # Fall back to last attempt (even if it looks low-quality) to preserve backward behavior.
            info = last_info
            segments = last_segments
            full_text = " ".join([s["text"].strip() for s in segments]).strip()
            duration = segments[-1]["end"] if segments else 0.0
            lang_prob = getattr(info, 'language_probability', 0.0) if info else 0.0
            best = (full_text, info.language if info else (language or "unknown"), lang_prob, duration, segments)

        full_text, detected_language, detected_language_probability, duration, segments = best
        logger.info(
            f"[SHADOW][{comparison_id}] Whisper completed - "
            f"language={detected_language}, transcript={full_text!r}"
        )
        logger.info(f"Worker {WORKER_ID} transcription completed - language: {detected_language}, language_probability: {detected_language_probability}")
        
        processing_time = time.time() - start_time
        logger.info(
            f"Worker {WORKER_ID} completed in {processing_time:.2f}s - "
            f"Duration: {duration:.2f}s, Segments: {len(segments)}, Language: {detected_language}"
        )
        
        # Return format expected by Vexa RemoteTranscriber
        response = {
            "text": full_text,
            "language": detected_language,
            "language_probability": detected_language_probability,
            "duration": duration,
            "segments": segments,
        }
        
        # CTranslate2 handles memory management automatically
        
        return response
        
    except HTTPException:
        # Re-raise HTTP exceptions (429, 503, etc.)
        raise
    except Exception as e:
        logger.error(f"Worker {WORKER_ID} transcription failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        # Keep counters and semaphore balanced even on early failures.
        if active_counted:
            async with active_requests_lock:
                if transcription_tier == "deferred":
                    active_deferred_requests = max(0, active_deferred_requests - 1)
                else:
                    active_realtime_requests = max(0, active_realtime_requests - 1)
            active_counted = False

        if waiting_counted:
            async with waiting_requests_lock:
                waiting_requests = max(0, waiting_requests - 1)
            waiting_counted = False

        if semaphore_acquired:
            transcription_semaphore.release()


SHADOW_PAGE_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Deepgram Shadow Comparison</title>
  <style>
    :root { color-scheme: light; font-family: system-ui, sans-serif; }
    body { margin: 0; padding: 1.5rem; color: #17202a; background: #f5f7fa; }
    h1 { margin: 0 0 .4rem; font-size: 1.5rem; }
    .note { max-width: 70rem; padding: .8rem 1rem; background: #fff; border-left: 4px solid #2874a6; }
    #connection { margin: 1rem 0; color: #34495e; }
    .table-wrap { overflow-x: auto; background: #fff; border: 1px solid #d5d8dc; }
    table { width: 100%; min-width: 1050px; border-collapse: collapse; }
    th, td { padding: .65rem; border-bottom: 1px solid #e5e7e9; text-align: left; vertical-align: top; }
    th { position: sticky; top: 0; background: #eaf0f6; }
    .transcript { min-width: 20rem; max-width: 36rem; white-space: pre-wrap; overflow-wrap: anywhere; }
    .error { color: #922b21; white-space: pre-wrap; overflow-wrap: anywhere; }
    .muted { color: #626567; }
    .status { font-weight: 650; }
    code { overflow-wrap: anywhere; }
  </style>
</head>
<body>
  <h1>Deepgram Nova-3 shadow comparison</h1>
  <p class="note">
    Deepgram receives completed audio through prerecorded <code>/v1/listen</code>; it does not
    produce live partial transcripts. The first visible text and the complete transcript are the
    same event. Start a stopwatch when the transcript appears in its row. Records are held in
    each worker's memory only; they disappear when that worker restarts.
  </p>
  <p id="connection" role="status">Connecting to the worker...</p>
  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th>Request ID / received</th>
          <th>Audio duration</th>
          <th>Model / status</th>
          <th>Deepgram timing</th>
          <th>First + complete result</th>
          <th>Transcript / error</th>
        </tr>
      </thead>
      <tbody id="records"></tbody>
    </table>
  </div>
  <script>
    const recordsBody = document.getElementById('records');
    const connection = document.getElementById('connection');

    function cell(row, value, className) {
      const td = document.createElement('td');
      td.textContent = value || '-';
      if (className) td.className = className;
      row.appendChild(td);
    }

    function render(records) {
      recordsBody.replaceChildren();
      for (const record of records) {
        const row = document.createElement('tr');
        const first = record.status === 'Completed'
          ? (record.transcript ? 'First + complete transcript visible' : 'Completed; no transcript text')
          : (record.status === 'Failed' ? 'No transcript (failed)' : '-');
        const received = `${record.request_id}\\n${record.request_received_at}`;
        const timing = [
          `Request started: ${record.deepgram_request_started_at || '-'}`,
          `Response received: ${record.deepgram_response_received_at || '-'}`,
          `Processing: ${record.deepgram_processing_seconds == null ? '-' : record.deepgram_processing_seconds + ' s'}`
        ].join('\\n');
        const result = record.result_published_at
          ? `${first}\\nPublished: ${record.result_published_at}`
          : 'Waiting for complete result';
        const output = record.error
          ? `Error: ${record.error}`
          : (record.transcript || (record.status === 'Completed'
            ? 'Completed; transcript was empty'
            : 'Waiting for complete transcript'));

        cell(row, received);
        cell(row, record.audio_duration_seconds == null ? '-' : `${record.audio_duration_seconds} s`);
        cell(row, `${record.model}\\n${record.status}`, 'status');
        cell(row, timing);
        cell(row, result);
        cell(row, output, record.error ? 'error' : 'transcript');
        recordsBody.appendChild(row);
      }
    }

    async function loadRecent() {
      const response = await fetch('/shadow/api/records');
      if (!response.ok) throw new Error(`Records request failed: HTTP ${response.status}`);
      const payload = await response.json();
      render(payload.records);
    }

    async function streamUpdates() {
      const response = await fetch('/shadow/events', {
        headers: { 'Accept': 'text/event-stream' }
      });
      if (!response.ok) throw new Error(`Live updates failed: HTTP ${response.status}`);
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      while (true) {
        const item = await reader.read();
        if (item.done) break;
        buffer += decoder.decode(item.value, { stream: true });
        let boundary;
        while ((boundary = buffer.indexOf('\\n\\n')) !== -1) {
          const event = buffer.slice(0, boundary);
          buffer = buffer.slice(boundary + 2);
          const data = event.split('\\n')
            .filter(line => line.startsWith('data:'))
            .map(line => line.slice(5).trimStart())
            .join('\\n');
          if (data) render(JSON.parse(data).records);
        }
      }
      throw new Error('Live update stream disconnected');
    }

    async function start() {
      try {
        await loadRecent();
        connection.textContent = 'Connected - updates arrive automatically.';
        while (true) {
          try {
            await streamUpdates();
          } catch (error) {
            connection.textContent = `${error.message}; reconnecting...`;
            await new Promise(resolve => setTimeout(resolve, 1500));
          }
        }
      } catch (error) {
        connection.textContent = `${error.message}. Check API_TOKEN and refresh the page.`;
      }
    }

    start();
  </script>
</body>
</html>
"""


async def _deepgram_shadow_event_stream(request: Request) -> AsyncIterator[str]:
    last_revision = None
    while not await request.is_disconnected():
        revision, records = _deepgram_shadow_snapshot()
        if revision != last_revision:
            payload = json.dumps(
                {"revision": revision, "records": records},
                ensure_ascii=False,
            )
            yield f"event: records\ndata: {payload}\n\n"
            last_revision = revision
        else:
            yield ": keep-alive\n\n"
        await asyncio.sleep(1)


@app.get("/shadow", response_class=HTMLResponse)
async def deepgram_shadow_page(
    _: bool = Depends(verify_deepgram_comparison_access),
):
    return HTMLResponse(content=SHADOW_PAGE_HTML)


@app.get("/shadow/api/records")
async def deepgram_shadow_records(
    _: bool = Depends(verify_deepgram_comparison_access),
):
    revision, records = _deepgram_shadow_snapshot()
    return {
        "revision": revision,
        "records": records,
        "storage": "Worker memory only; records disappear when the worker restarts.",
    }


@app.get("/shadow/events")
async def deepgram_shadow_events(
    request: Request,
    _: bool = Depends(verify_deepgram_comparison_access),
):
    return StreamingResponse(
        _deepgram_shadow_event_stream(request),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/")
async def root():
    """Root endpoint with service info"""
    return {
        "service": "Vexa Transcription Service",
        "worker_id": WORKER_ID,
        "model": MODEL_SIZE,
        "device": DEVICE,
        "status": "ready" if model is not None else "initializing",
        "endpoints": {
            "transcribe": "/v1/audio/transcriptions",
            "health": "/health"
        }
    }


if __name__ == "__main__":
    uvicorn.run(
        "transcription.main:app",
        host="0.0.0.0",
        port=8000,
        log_level="info"
    )
