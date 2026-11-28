"""Local runner while Redis is unavailable: runs Celery tasks inline (eager).
usage (from backend/): python scripts/run_local.py scrape   -> one full pipeline pass
       python scripts/run_local.py loop     -> keep planning/sending approved mails + polling inbox
"""
import logging, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # make "app" importable
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
from app.workers.celery_app import celery_app
celery_app.conf.task_always_eager = True
celery_app.conf.task_eager_propagates = False
celery_app.conf.task_store_eager_result = False
from app.workers import tasks as t
from app.db import session_scope
from app.models import Source

def step(name, fn, *a):
    try:
        r = fn(*a); print(f"STEP {name}: {r}", flush=True); return r
    except Exception as e:
        print(f"STEP {name} FAILED: {e!r}", flush=True)

if sys.argv[1] == "scrape":
    with session_scope() as db:
        ids = [s.id for s in db.query(Source).filter(Source.enabled.is_(True)).order_by(Source.id)]
    for sid in ids:
        step(f"source {sid}", t.run_source, sid)
    step("process docs", t.process_pending_documents, 500)
    step("discover", t.discover)
    step("assess companies", t.assess_pending_companies, 50)
    step("enrich contacts", t.dispatch_contact_enrichment, 30)
    step("rescore", t.rescore)
    step("plan outreach", t.plan_outreach)
    print("SCRAPE DONE", flush=True)
else:
    n = 0
    while True:
        step("reap", t.reap_stuck)
        if n % 15 == 0: step("plan outreach", t.plan_outreach)
        if n % 30 == 0: step("followups", t.schedule_followups)
        step("send queue", t.send_queue_tick)
        if n % 5 == 0: step("poll inbox", t.poll_inbox)
        n += 1; time.sleep(60)
