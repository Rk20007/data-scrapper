"""Run the daily good-company job now (see app/services/quality.py).

usage (from backend/): python scripts/rank_companies.py [--limit N] [--no-draft]
"""
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # make "app" importable
logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("app.services.quality").setLevel(logging.INFO)

from app.services.quality import daily_run  # noqa: E402

limit = int(sys.argv[sys.argv.index("--limit") + 1]) if "--limit" in sys.argv else 100000
print("DONE", daily_run(rank_limit=limit, company_limit=limit, draft="--no-draft" not in sys.argv), flush=True)
