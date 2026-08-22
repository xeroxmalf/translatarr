# Translatarr — Project Context

## Overview

Translatarr is an automated AI-powered movie translation and dubbing pipeline designed to integrate with the "Arr" ecosystem (Radarr, Sonarr, Lidarr). It ingests MKV files, extracts or transcribes audio/subtitles, translates them via LLMs (OpenAI-compatible), optionally generates AI-dubbed audio tracks via Edge TTS, and remuxes everything back into a single MKV container.

- **Repository:** `ghcr.io/xeroxmalf/translatarr`
- **License:** MIT
- **Python version:** 3.10+

## Architecture

- **Web backend:** FastAPI (uvicorn)
- **Persistence:** SQLite via SQLAlchemy (`translatarr.db`)
- **Job scheduling:** APScheduler (BackgroundScheduler + ThreadPoolExecutor, 1 worker thread)
- **File watching:** watchdog (`app/watcher.py`)
- **Transcription:** `openai-whisper` (CUDA-accelerated when NVIDIA GPU is available)
- **Translation:** OpenAI Python SDK (any compatible API: GPT-4, Claude, Ollama, etc.)
- **TTS:** Microsoft Edge TTS (`edge-tts`)
- **Media processing:** FFmpeg via subprocess (`media.py`)
- **Web UI:** Jinja2 templates + Bootstrap 5 (`templates/index.html`, `templates/settings.html`)

## Key Components

### Core Pipeline (`main.py` CLI entrypoint)

The translation pipeline is encapsulated as a CLI tool invoked by both the Web UI and background scheduler:

1. Extract existing subtitles (if any) or transcribe audio with Whisper
2. Translate SRT content in batches using an LLM
3. Optionally generate a dubbed audio track via TTS
4. Remux original video + original audio + translated subtitles + (optional) dubbed audio into a new MKV

CLI usage:
```bash
python3 main.py /movies/movie.mkv \
  --lang "Spanish" \
  --lang-code "spa" \
  --llm-model "gpt-3.5-turbo" \
  --api-key "$OPENAI_API_KEY" \
  --generate-audio \
  --voice "en-US-JennyNeural"
```

### Web Application (`app/`)

- **`app/main.py`**: FastAPI application, routes (`/`, `/add`, `/settings`, `/api/webhook`, `/health`), scheduler lifecycle, job orchestration.
- **`app/database.py`**: SQLAlchemy engine/session setup (`sqlite:///./translatarr.db`).
- **`app/models.py`**: ORM models (`Job`, `Setting`).
- **`app/schemas.py`**: Pydantic schemas for job creation/validation.
- **`app/crud.py`**: Database operations for jobs and settings.
- **`app/watcher.py`**: Watchdog-based handler that auto-queues MKV files dropped into `/movies`.

### Processing Modules

- **`media.py`**: FFmpeg wrappers for audio extraction, subtitle extraction, and video remuxing.
- **`transcribe.py`**: Whisper model loading and transcription → SRT output.
- **`translate.py`**: Batch LLM translation with rolling context (last ~200 chars) for pronoun/tone consistency.
- **`tts_gen.py`**: Generates a full-duration dubbed audio track by generating per-subtitle segments and overlaying them onto a silent base. Includes simple speaker diarization heuristic (`-` prefix → alternate voice).

## Conventions

- **Python style:** flake8, max line length 127, max complexity 10
- **Logging:** Use `logging.getLogger(__name__)` in all modules
- **FFmpeg:** All media processing through `subprocess.run` with `check=True`
- **Database:** Use SQLAlchemy session factory pattern (`SessionLocal`) with explicit cleanup
- **CLI args:** Use `argparse` for `main.py` entrypoint; Web UI delegates to CLI via `subprocess.run`
- **Error handling:** All API calls use exponential backoff retry (max 4 attempts)
- **Job status:** Queued → Processing (5%) → Processing (10%) → Completed/Failed (100%)

## Building and Running

### Docker Compose (recommended)

```bash
docker compose up -d
```

This builds the image with CUDA support and runs the Web UI on port 8000.

### Local Development

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cu118

uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### Direct CLI

```bash
python3 main.py /path/to/video.mkv --lang "Spanish" --lang-code "spa"
```

## Integration

### Radarr/Sonarr Webhook

POST to `/api/webhook` with standard Radarr/Sonarr JSON payloads. Translatarr extracts the MKV path and auto-queues a job using configured default settings (`auto_lang`, `auto_lang_code`, `auto_generate_audio`).

### Watched Directory

By default, `/movies` (inside container) is watched via watchdog. New `.mkv` files are auto-queued once the file size stabilizes (transfer complete).

## Known Limitations

- Job queue is SQLite-persistent, but APScheduler is in-memory: running jobs are lost on restart (requeued on startup if stuck in Queued/Processing).
- LLM translation uses batch prompts with rolling context; nuanced long-range consistency is not guaranteed.
- TTS speaker diarization is a simple heuristic (`-` prefix), not true speaker detection.
- No OCR/hardcoded subtitle support.
- No media library metadata view (TMDB integration, etc.).
