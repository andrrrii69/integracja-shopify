"""Preview worker for the paid Render service. No fiscal or Shopify writes.

Use gunicorn -c gunicorn_preview.py app:app. The worker's separate subprocess
uses the existing queue_preview.py, leaves operational events pending, and
records a local heartbeat. A file lock excludes overlapping worker processes.
"""
import fcntl
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT=Path("/var/data")
STATE=ROOT/"preview_worker.sqlite3"
LOCK=ROOT/"preview_worker.lock"
workers=1

def configured():
    return (os.getenv("CORRECTIONS_MODE")=="preview" and
            ((os.getenv("UNIFIED_MODE","preview")=="preview" and os.getenv("INFAKT_HOST")=="api.sandbox-infakt.pl") or (os.getenv("UNIFIED_MODE")=="live" and os.getenv("INFAKT_HOST")=="api.infakt.pl")) and
            os.getenv("CORRECTIONS_DB_PATH")==str(ROOT/"corrections.sqlite3") and ROOT.is_mount())

def record(status,detail):
    if STATE.is_symlink():
        raise RuntimeError("Unexpected status symlink")
    with sqlite3.connect(STATE,timeout=10) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS worker_status (
            id INTEGER PRIMARY KEY CHECK(id=1), checked_at TEXT NOT NULL,
            status TEXT NOT NULL, detail TEXT NOT NULL)""")
        db.execute("INSERT OR REPLACE INTO worker_status VALUES(1,?,?,?)",
                   (datetime.now(timezone.utc).isoformat(),status,detail))

def run_batch(logger):
    live=os.getenv("UNIFIED_MODE")=="live"
    command=[sys.executable,"unified_worker.py","--once"] if live else [sys.executable,"queue_preview.py","--once","--limit","10"]
    proc=subprocess.run(command,
                        capture_output=True,text=True,timeout=240,check=False,
                        cwd=str(Path(__file__).resolve().parent))
    # Do not log raw API responses, traceback data, credentials or customer info.
    allowed=("QUEUE EVENTS TOTAL:","QUEUE BATCH EVENTS:",
             "QUEUE PREVIEW RESULT","QUEUE EVENTS NOT YET PREVIEWED:")
    lines=[line for line in proc.stdout.splitlines() if line.startswith(allowed)]
    if proc.returncode:
        record("error","exit="+str(proc.returncode))
        return False
    if live:
        # Only structured status codes for this repair, no API or recipient data.
        for line in proc.stdout.splitlines():
            if re.fullmatch(r"(?:SHIPPING ROUNDING|EXCHANGE REPAIR|ORDER EDIT REPAIR) (?:complete|waiting|review) [A-Za-z_][A-Za-z0-9_:.\-]{0,90}",line):
                logger.info("%s",line)
        record("ok","live batch completed; inspect unified_event_results")
        return True
    if "PREVIEW ONLY; ALL OPERATIONAL EVENTS RETAINED; NO INFAKT OR SHOPIFY WRITES" not in proc.stdout:
        record("error","missing completion marker")
        return False
    if any(line.startswith("QUEUE PREVIEW TEMPORARY FAILURE") for line in proc.stdout.splitlines()):
        record("retry",json.dumps(lines))
        return False
    record("ok",json.dumps(lines))
    return True

def loop(stop,logger):
    while not stop.is_set():
        if not configured():
            logger.warning("Preview worker disabled: configuration check failed")
            return
        try:
            fd=os.open(LOCK,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
            try:
                try:
                    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:
                    stop.wait(10)
                    continue
                try:
                    ok=run_batch(logger)
                    if not ok:
                        logger.warning("Preview batch needs retry; events retained")
                except Exception as exc:
                    logger.warning("Preview batch failed: %s",type(exc).__name__)
                    record("error",type(exc).__name__)
            finally:
                os.close(fd)
        except Exception as exc:
            logger.warning("Preview worker local error: %s",type(exc).__name__)
        stop.wait(30)

def post_worker_init(worker):
    if not configured():
        worker.log.warning("Automatic preview not started: check environment")
        return
    stop=threading.Event()
    worker._preview_stop=stop
    worker._preview_thread=threading.Thread(target=loop,args=(stop,worker.log),daemon=True,name="preview-worker")
    worker._preview_thread.start()
    worker.log.info("Automatic preview worker started; no remote fiscal writes")

def worker_exit(server,worker):
    stop=getattr(worker,"_preview_stop",None)
    if stop is not None:
        stop.set()
