import os
import subprocess
import logging
import time
from collections import defaultdict
from fastapi import FastAPI, Depends, Request, Form, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from openai import OpenAI
import threading

logger = logging.getLogger(__name__)

from . import crud, models, schemas
from .database import SessionLocal, engine
from sqlalchemy import inspect, text
from .watcher import start_watcher, compute_sha256


class RateLimiter:
    """Simple sliding window rate limiter for webhook requests."""
    def __init__(self, max_requests: int = 30, window_seconds: int = 60):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.requests = defaultdict(list)
        self.lock = threading.Lock()

    def is_allowed(self, key: str) -> bool:
        now = time.time()
        with self.lock:
            # Clean old entries
            self.requests[key] = [
                t for t in self.requests[key] if now - t < self.window_seconds
            ]
            if len(self.requests[key]) >= self.max_requests:
                return False
            self.requests[key].append(now)
            return True


webhook_rate_limiter = RateLimiter(max_requests=30, window_seconds=60)

models.Base.metadata.create_all(bind=engine)

# Basic SQLite migration for schema updates
inspector = inspect(engine)
if "jobs" in inspector.get_table_names():
    columns = [col["name"] for col in inspector.get_columns("jobs")]
    if "replace_original" not in columns:
        with engine.connect() as conn:
            conn.execute(text("ALTER TABLE jobs ADD COLUMN replace_original BOOLEAN DEFAULT 0"))
            conn.commit()
    if "output_file" not in columns:
        with engine.connect() as conn:
            conn.execute(text("ALTER TABLE jobs ADD COLUMN output_file TEXT DEFAULT NULL"))
            conn.commit()
    if "progress" not in columns:
        with engine.connect() as conn:
            conn.execute(text("ALTER TABLE jobs ADD COLUMN progress REAL DEFAULT 0.0"))
            conn.commit()

# APScheduler job stores - use SQLite for persistence
jobstores = {
    'default': SQLAlchemyJobStore(url="sqlite:///./translatarr.db")
}

app = FastAPI(title="Translatarr")

# Configurable max concurrent jobs (from settings, default 3)
def get_max_workers():
    return int(os.environ.get("TRANSLATARR_MAX_WORKERS", "3"))

executors = {
    'default': ThreadPoolExecutor(max_workers=get_max_workers())
}
scheduler = BackgroundScheduler(jobstores=jobstores, executors=executors)

os.makedirs("templates", exist_ok=True)
templates = Jinja2Templates(directory="templates")
templates.env.filters["basename"] = lambda p: os.path.basename(p or "")

# Dependency
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def process_job_sync(job_id: int):
    # This runs in a background thread by APScheduler
    db = SessionLocal()
    job = crud.get_job(db, job_id)
    if not job:
        db.close()
        return

    crud.update_job_status(db, job_id, "Processing", progress=5.0)
    try:
        # Retrieve settings for API key and models
        api_key = crud.get_setting(db, "openai_api_key", os.environ.get("OPENAI_API_KEY", ""))
        llm_model = crud.get_setting(db, "llm_model", "gpt-3.5-turbo")
        base_url = crud.get_setting(db, "base_url", "")
        tts_voice = crud.get_setting(db, "tts_voice", "")
        llm_temperature = crud.get_setting(db, "llm_temperature", "0.3")
        llm_system_prompt = crud.get_setting(db, "llm_system_prompt", "")

        cli_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "main.py")

        cmd = [
            "python3", cli_path, job.file_path,
            "--lang", job.target_lang,
            "--lang-code", job.lang_code,
            "--llm-model", llm_model
        ]
        if api_key:
            cmd.extend(["--api-key", api_key])
        if base_url:
            cmd.extend(["--base-url", base_url])
        if llm_temperature:
            cmd.extend(["--temperature", llm_temperature])
        if llm_system_prompt:
            cmd.extend(["--system-prompt", llm_system_prompt])
        if job.generate_audio:
            if tts_voice:
                cmd.extend(["--generate-audio", "--voice", tts_voice])
            else:
                cmd.append("--generate-audio")
        if job.replace_original:
            cmd.append("--replace-original")

        crud.update_job_status(db, job_id, "Processing", progress=10.0)

        # Stream CLI output with real-time progress updates
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            
            # Stream output line-by-line to support progress updates
            stdout_buffer = ""
            for line in proc.stdout:
                stdout_buffer += line
                # Parse for stage transitions to update progress
                line_lower = line.lower().strip()
                if "transcribing" in line_lower:
                    crud.update_job_progress(db, job_id, 30.0)
                elif "translating" in line_lower:
                    crud.update_job_progress(db, job_id, 60.0)
                elif "generating" in line_lower:
                    crud.update_job_progress(db, job_id, 80.0)
                elif "remuxing" in line_lower:
                    crud.update_job_progress(db, job_id, 90.0)
            
            proc.wait(timeout=7200)
            if proc.returncode != 0:
                raise subprocess.CalledProcessError(proc.returncode, " ".join(cmd))
        except Exception as e:
            crud.update_job_status(db, job_id, "Failed", error_message=str(e))
            return
        finally:
            db.close()

        # Calculate expected output filename
        base, ext = os.path.splitext(job.file_path)
        expected_output = f"{base}_{job.lang_code}{ext}"
        if job.replace_original and os.path.exists(job.file_path):
            expected_output = job.file_path

        # Update job with output file path
        db = SessionLocal()
        job = crud.get_job(db, job_id)
        if job:
            job.output_file = expected_output if os.path.exists(expected_output) else None
            db.commit()

        crud.update_job_status(db, job_id, "Completed", progress=100.0)
    except subprocess.CalledProcessError as e:
        crud.update_job_status(db, job_id, "Failed", error_message=f"Command failed with exit code {e.returncode}")
    except Exception as e:
        crud.update_job_status(db, job_id, "Failed", error_message=str(e))
    finally:
        db.close()

def run_job_in_scheduler(job_id: int):
    scheduler.add_job(process_job_sync, args=[job_id], id=f"job_{job_id}", replace_existing=True)

@app.on_event("startup")
def start_scheduler():
    scheduler.start()
    # Start directory watcher
    app.state.watcher = start_watcher("/movies")
    
    # On startup, requeue any jobs that were stuck in "Queued" or "Processing"
    db = SessionLocal()
    stuck_jobs = db.query(models.Job).filter(models.Job.status.in_(["Queued", "Processing"])).all()
    for job in stuck_jobs:
        crud.update_job_status(db, job.id, "Queued")
        run_job_in_scheduler(job.id)
    db.close()

@app.on_event("shutdown")
def shutdown_scheduler():
    scheduler.shutdown()
    if hasattr(app.state, "watcher"):
        app.state.watcher.stop()
        app.state.watcher.join()

@app.get("/health")
async def health_check():
    return {"status": "healthy"}

@app.get("/", response_class=HTMLResponse)
async def read_root(request: Request, db: Session = Depends(get_db)):
    jobs = crud.get_jobs(db)
    return templates.TemplateResponse("index.html", {"request": request, "jobs": jobs})

@app.post("/add")
async def add_job(
    file_path: str = Form(...),
    lang: str = Form(...),
    lang_code: str = Form(...),
    generate_audio: str = Form(None),
    replace_original: str = Form(None),
    db: Session = Depends(get_db)
):
    filename = os.path.basename(file_path)
    file_hash = compute_sha256(file_path)
    job_create = schemas.JobCreate(
        file_path=file_path,
        filename=filename,
        file_hash=file_hash,
        target_lang=lang,
        lang_code=lang_code,
        generate_audio=(generate_audio == "true"),
        replace_original=(replace_original == "true")
    )
    job = crud.create_job(db, job_create)
    run_job_in_scheduler(job.id)
    return HTMLResponse(content=f"<script>window.location.href='/';</script>")

@app.post("/delete/{job_id}")
async def delete_job(
    job_id: int,
    db: Session = Depends(get_db)
):
    crud.delete_job(db, job_id)
    return HTMLResponse(content=f"<script>window.location.href='/';</script>")

@app.get("/settings", response_class=HTMLResponse)
async def read_settings(request: Request, db: Session = Depends(get_db)):
    settings = crud.get_all_settings(db)
    return templates.TemplateResponse("settings.html", {"request": request, "settings": settings})

@app.post("/settings")
async def save_settings(
    request: Request,
    db: Session = Depends(get_db)
):
    form_data = await request.form()
    for key, value in form_data.items():
        crud.set_setting(db, key, str(value))
    return HTMLResponse(content=f"<script>window.location.href='/settings';</script>")

@app.post("/api/webhook")
async def sonarr_radarr_webhook(
    request: Request,
    payload: dict,
    db: Session = Depends(get_db)
):
    # Optional webhook authentication header
    webhook_auth_key = crud.get_setting(db, "webhook_auth_key", "").strip()
    if webhook_auth_key and request.headers.get("X-Webhook-Key") != webhook_auth_key:
        raise HTTPException(
            status_code=401,
            detail="Unauthorized webhook access"
        )

    # Rate limiting per client IP
    client_ip = request.client.host if request.client else "unknown"
    if not webhook_rate_limiter.is_allowed(client_ip):
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded. 30 requests per minute maximum."
        )

    # Extracts file path from standard Radarr/Sonarr JSON webhook payloads
    file_path = ""
    if "movie" in payload and "folderPath" in payload.get("movie", {}):
        file_path = os.path.join(payload["movie"]["folderPath"], payload.get("movieFile", {}).get("relativePath", ""))
    elif "series" in payload and "path" in payload.get("series", {}):
        file_path = os.path.join(payload["series"]["path"], payload.get("episodeFile", {}).get("relativePath", ""))

    if not file_path or not file_path.endswith(".mkv"):
        return {"status": "ignored", "reason": "No valid MKV file path found in payload"}

    filename = os.path.basename(file_path)
    file_hash = compute_sha256(file_path)
    
    target_lang = crud.get_setting(db, "auto_lang", "Spanish")
    lang_code = crud.get_setting(db, "auto_lang_code", "spa")
    generate_audio = crud.get_setting(db, "auto_generate_audio", "false").lower() == "true"

    job_create = schemas.JobCreate(
        file_path=file_path,
        filename=filename,
        file_hash=file_hash,
        target_lang=target_lang,
        lang_code=lang_code,
        generate_audio=generate_audio
    )
    job = crud.create_job(db, job_create)
    run_job_in_scheduler(job.id)
    return {"status": "queued", "job_id": job.id, "file": file_path}


@app.post("/retry/{job_id}")
async def retry_job(
    job_id: int,
    db: Session = Depends(get_db)
):
    job = crud.get_job(db, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status not in ["Failed", "Completed"]:
        raise HTTPException(status_code=400, detail="Can only retry failed or completed jobs")
    job.status = "Queued"
    job.error_message = None
    job.progress = 0.0
    job.completed_at = None
    db.commit()
    run_job_in_scheduler(job.id)
    return HTMLResponse(content=f"<script>window.location.href='/';</script>")


@app.post("/cancel/{job_id}")
async def cancel_job(
    job_id: int,
    db: Session = Depends(get_db)
):
    job = crud.get_job(db, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status not in ["Queued", "Processing"]:
        raise HTTPException(status_code=400, detail="Can only cancel queued or processing jobs")

    # Try to remove from APScheduler
    try:
        scheduler.remove_job(f"job_{job_id}")
    except Exception:
        pass

    # Kill the subprocess if it exists and is still running
    if job.status == "Processing" and job.subprocess_pid:
        logger.info(f"Terminating subprocess PID {job.subprocess_pid} for job {job_id}")
        try:
            os.kill(job.subprocess_pid, os.SIGTERM)
            # Give it a moment to exit gracefully
            time.sleep(0.5)
            # Force kill if still alive
            try:
                os.kill(job.subprocess_pid, os.SIGKILL)
            except Exception:
                pass
        except Exception as e:
            logger.warning(f"Failed to kill subprocess {job.subprocess_pid}: {e}")

    job.status = "Cancelled"
    db.commit()
    return HTMLResponse(content=f"<script>window.location.href='/';</script>")


@app.get("/library", response_class=HTMLResponse)
async def read_library(request: Request, db: Session = Depends(get_db)):
    # Get completed jobs grouped by input file, with output info
    completed_jobs = crud.get_completed_jobs(db)

    # Build library entries with ffprobe info
    library = []
    for job in completed_jobs:
        media_info = None
        if job.output_file and os.path.exists(job.output_file):
            try:
                media_info = crud.get_media_info(job.output_file)
            except Exception as e:
                logger.warning(f"Failed to get media info for {job.output_file}: {e}")
        library.append({
            "job": job,
            "media_info": media_info,
            "exists": job.output_file and os.path.exists(job.output_file)
        })

    return templates.TemplateResponse("library.html", {
        "request": request,
        "library": library
    })


@app.post("/scan")
async def scan_directory(
    directory: str = Form("/movies"),
    lang: str = Form("Spanish"),
    lang_code: str = Form("spa"),
    generate_audio: str = Form("false"),
    replace_original: str = Form("false"),
    db: Session = Depends(get_db)
):
    if not os.path.isdir(directory):
        raise HTTPException(status_code=400, detail=f"Directory not found: {directory}")

    queued = 0
    skipped = 0
    for f in os.listdir(directory):
        if f.lower().endswith(".mkv"):
            file_path = os.path.join(directory, f)
            # Check if already processed
            existing = db.query(models.Job).filter(
                models.Job.file_path == file_path,
                models.Job.status != "Failed"
            ).first()
            if existing:
                skipped += 1
                continue

            filename = os.path.basename(file_path)
            file_hash = compute_sha256(file_path)
            job_create = schemas.JobCreate(
                file_path=file_path,
                filename=filename,
                file_hash=file_hash,
                target_lang=lang,
                lang_code=lang_code,
                generate_audio=(generate_audio == "true"),
                replace_original=(replace_original == "true")
            )
            job = crud.create_job(db, job_create)
            run_job_in_scheduler(job.id)
            queued += 1

    return HTMLResponse(content=f"<script>alert('Queued: {queued}, Skipped: {skipped}'); window.location.href='/';</script>")


@app.post("/api/test-connection")
async def test_llm_connection(db: Session = Depends(get_db)):
    api_key = crud.get_setting(db, "openai_api_key", os.environ.get("OPENAI_API_KEY", ""))
    base_url = crud.get_setting(db, "base_url", "")
    model = crud.get_setting(db, "llm_model", "gpt-3.5-turbo")

    if not api_key:
        return {"status": "error", "message": "No API key configured"}

    try:
        client = OpenAI(
            api_key=api_key,
            base_url=base_url if base_url else None
        )
        response = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "Say OK"}],
            max_tokens=5,
            timeout=30
        )
        reply = response.choices[0].message.content.strip()
        return {"status": "ok", "model": model, "reply": reply}
    except Exception as e:
        return {"status": "error", "message": str(e)}

