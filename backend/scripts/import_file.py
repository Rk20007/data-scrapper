"""Import a directory file (PDF/TXT/CSV) from the command line — same pipeline as Dashboard → Import file.

usage (from backend/): python scripts/import_file.py path/to/list.pdf [--no-enrich] [--no-draft]
Extraction is cached per file, so a re-run after an interruption does not pay for the AI pass again.
"""
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # make "app" importable
logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

from app.services import link_import as li  # noqa: E402

path = sys.argv[1]
enrich, draft = "--no-enrich" not in sys.argv, "--no-draft" not in sys.argv
title, text = li.read_upload(os.path.basename(path), open(path, "rb").read())

_orig_set = li._set


def _set(job_id, **kw):
    _orig_set(job_id, **kw)
    print({k: v for k, v in li.JOBS[job_id].items() if k != "id"}, flush=True)


li._set = _set
li.JOBS["cli"] = {"id": "cli", "file": title, "status": "reading", "progress": "starting", "companies": 0,
                  "skipped_non_industrial": 0, "with_email": 0, "drafts": 0, "error": None}
li._run_file_job("cli", title, text, enrich, draft)
print("IMPORT FINISHED", li.JOBS["cli"], flush=True)
