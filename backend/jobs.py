"""Single background worker that turns queued resumes into indexed profiles.

The queue is just resumes.status in SQLite, so the API process and the CLI can both
work on it safely (claiming is atomic) and nothing is lost on restart.
"""

import logging
import threading
from typing import Callable

from backend import database, llm
from backend.resume_service import process_resume


logger = logging.getLogger(__name__)


def process_pending(use_llm: bool = True, progress: Callable[[dict], None] | None = None,
                    stop: threading.Event | None = None) -> int:
    processed = 0
    while not (stop and stop.is_set()):
        resume = database.claim_next_queued()
        if not resume:
            # Queue empty: give resumes that were extracted without the AI one more try, if it is back.
            if use_llm and llm.is_available() and database.needs_ai_retry():
                continue
            break
        if progress:
            progress(resume)
        process_resume(resume, use_llm=use_llm)
        processed += 1
    return processed


class Worker:
    def __init__(self, poll_seconds: float = 3.0):
        self._poll_seconds = poll_seconds
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.current: str | None = None

    def start(self) -> None:
        database.requeue_interrupted()
        self._thread = threading.Thread(target=self._run, name="resume-worker", daemon=True)
        self._thread.start()

    def notify(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                process_pending(progress=self._on_start, stop=self._stop)
            except Exception:
                logger.exception("Worker loop error")
            self.current = None
            self._wake.wait(self._poll_seconds)
            self._wake.clear()

    def _on_start(self, resume: dict) -> None:
        self.current = resume["filename"]
        logger.info("Processing %s", resume["filename"])
