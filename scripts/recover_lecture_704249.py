#!/usr/bin/env python3
"""Recover only course 38946, lecture 704249 (2026-11-11).

Run with the existing Single Run workflow on this recovery branch. Audio
and credentials stay in the normal ephemeral runner environment.
"""

import argparse
import hashlib
import os
from pathlib import Path
import sqlite3
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

COURSE_ID = "38946"
SUB_ID = "704249"
SUB_TITLE = "2026-11-11第11-12节"
EXPECTED_SECONDS = 6364


def validate_audio(actual, advertised, transcript):
    expected = max(EXPECTED_SECONDS, advertised or 0)
    if actual < expected * 0.98:
        raise RuntimeError(
            f"Incomplete recovery audio: {actual:.0f}/{expected:.0f}s "
            f"({actual / expected:.1%}); refusing to save a partial transcript."
        )
    if not transcript.strip():
        raise RuntimeError("Recovery audio produced an empty transcript.")


def read_target(conn):
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM lectures WHERE sub_id = ?", (SUB_ID,)
    ).fetchone()
    if row is None or row["course_id"] != COURSE_ID or row["sub_title"] != SUB_TITLE:
        raise RuntimeError("Target lecture identity does not match; refusing changes.")
    return dict(row)


def verify_db(path):
    with sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True) as conn:
        row = read_target(conn)
    if (not row["processed_at"] or row["error_stage"]
            or len((row["transcript"] or "").strip()) < 1000
            or len((row["summary"] or "").strip()) < 800):
        raise RuntimeError("Recovered lecture is not ready or its content is too short.")
    digest = hashlib.sha256(row["summary"].encode()).hexdigest()
    print(
        f"[Recovery verified] sub_id={SUB_ID}, "
        f"transcript={len(row['transcript'])} chars, "
        f"summary={len(row['summary'])} chars, sha256={digest}",
        flush=True,
    )
    return row


def merge_target(local_path, remote_path):
    row = verify_db(local_path)
    fields = (
        "transcript", "summary", "summary_model", "processed_at", "emailed_at",
        "error_msg", "error_count", "error_stage",
    )
    with sqlite3.connect(remote_path) as conn:
        read_target(conn)
        conn.execute(
            "UPDATE lectures SET " + ", ".join(f"{key} = ?" for key in fields)
            + " WHERE sub_id = ? AND course_id = ?",
            [*(row[key] for key in fields), SUB_ID, COURSE_ID],
        )
    verify_db(remote_path)
    print("[Recovery] Merged only the target lecture into the latest remote DB.", flush=True)


def recover():
    from main import login_with_retry
    from src.ai.summarizer import Summarizer
    from src.ai.transcriber import Transcriber
    from src.api.icourse import ICourseClient
    from src.data.database import Database
    from src.pipeline.lecture_runner import LectureRunner
    from src.runtime import config
    from src.runtime.reporter import Reporter
    from src.runtime.scheduler import Scheduler

    if config.COURSE_IDS != [COURSE_ID]:
        raise RuntimeError("This recovery requires course_ids=38946.")
    if not os.path.isfile(config.DB_PATH):
        raise RuntimeError("Existing database is required; refusing a fresh database.")
    db = Database()
    original = read_target(db.conn)
    if original["summary"] and original["processed_at"] and not original["error_stage"]:
        verify_db(config.DB_PATH)
        return

    class VerifiedTranscriber(Transcriber):
        def transcribe_tail(self, *args, **kwargs):
            transcript, segments = super().transcribe_tail(*args, **kwargs)
            validate_audio(self._last_duration, self._media_duration, transcript)
            print(f"[Recovery] Full audio verified: {self._last_duration:.0f}s", flush=True)
            return transcript, segments

    vpn = login_with_retry()
    client = ICourseClient(vpn)
    detail = client.get_course_detail(COURSE_ID)
    lecture = next(
        (lec for lec in detail["lectures"] if str(lec["sub_id"]) == SUB_ID), None,
    )
    if lecture is None or lecture.get("sub_title") != SUB_TITLE:
        raise RuntimeError("The recording is not present in the expected course.")

    reporter = Reporter()
    transcriber = VerifiedTranscriber()
    summarizer = Summarizer()
    for attempt in range(1, 4):
        print(f"[Recovery] Attempt {attempt}/3: {SUB_TITLE}", flush=True)
        with db.conn:
            db.conn.execute(
                """UPDATE lectures SET transcript = NULL, summary = NULL,
                   summary_model = NULL, processed_at = NULL, emailed_at = NULL,
                   error_stage = NULL, error_msg = NULL, error_count = 0
                   WHERE sub_id = ? AND course_id = ?""",
                (SUB_ID, COURSE_ID),
            )
        scheduler = Scheduler(reporter=reporter)
        try:
            summary = LectureRunner(
                client, db, scheduler, transcriber, summarizer, reporter,
            ).run(COURSE_ID, detail["title"], lecture)
            if not summary:
                raise RuntimeError("Recovery did not produce a summary.")
            verify_db(config.DB_PATH)
            print("[Recovery] READY; safe to publish the encrypted database.", flush=True)
            return
        except Exception as exc:
            # Do not print signed media URLs or authentication headers.
            print(f"[Recovery] Attempt failed: {type(exc).__name__}", flush=True)
            if attempt == 3:
                raise RuntimeError("Recovery failed; remote database was not changed.") from None
            time.sleep(5)
        finally:
            scheduler.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-db")
    parser.add_argument("--merge-into")
    options = parser.parse_args()
    if options.verify_db:
        verify_db(options.verify_db)
    elif options.merge_into:
        from src.runtime import config
        merge_target(config.DB_PATH, options.merge_into)
    else:
        recover()
