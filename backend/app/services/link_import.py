"""Import companies and contacts from a pasted link or an uploaded file (directory, member list, PDF, article,
company site), then optionally enrich each company's website and draft an introduction email.

Nothing is invented: emails, phones and websites are kept only if printed on the source (see
AIService.extract_listed_companies), non-industrial entries (shops, clinics, consultants…) are skipped, and an
introduction lead is created only once a company has a usable email — so a 3,000-row directory does not flood the
leads list. Drafts still wait for approval like every other email.
"""

import logging
import threading
import time
import uuid
from io import BytesIO
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.db import session_scope
from app.models import (
    Company,
    Evidence,
    Grade,
    LeadStatus,
    OpportunityKind,
    Project,
    log_activity,
    utcnow,
)
from app.services.ai import AIError, get_ai
from app.services.contacts import enrich_company_contacts, is_outreach_mailbox
from app.services.entities import add_named_contact, rescore_project, upsert_company
from app.services.extraction import clean_text, detect_cluster, extract_page
from app.services.http import BlockedByRobots, FetchError, Fetcher, get_fetcher

log = logging.getLogger(__name__)

INTRO_TYPE = "introduction"
LINK_LIMITS = {"max_chunks": 4, "max_companies": 60, "chunk_size": 12000}
FILE_LIMITS = {"max_chunks": 80, "max_companies": 5000, "chunk_size": 8000}
MAX_UPLOAD_BYTES = 15_000_000

# In-process job registry for long file imports (the API runs them in a background thread).
JOBS: dict[str, dict] = {}
_JOBS_LOCK = threading.Lock()


class ImportError_(Exception):
    """User-facing import failure (bad link/file, blocked, nothing readable)."""


# ---------------------------------------------------------------- reading


def _pdf_to_text(data: bytes, max_pages: int) -> str:
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(data))
    return clean_text("\n".join((p.extract_text() or "") for p in reader.pages[:max_pages]))


def _read(fetcher: Fetcher, url: str) -> tuple[str, str, str]:
    """Return (final_url, title, text) for an HTML page or a PDF."""
    try:
        resp = fetcher.get(url)
    except BlockedByRobots as exc:
        raise ImportError_("This website does not allow automated reading (robots.txt).") from exc
    except FetchError as exc:
        raise ImportError_(f"Could not open the link: {exc}") from exc
    final = str(resp.url)
    ctype = resp.headers.get("content-type", "")
    if "pdf" in ctype or final.lower().endswith(".pdf"):
        try:
            text = _pdf_to_text(resp.content, max_pages=40)
        except Exception as exc:  # noqa: BLE001 — malformed / scanned PDFs
            raise ImportError_(f"Could not read the PDF: {exc}") from exc
        title = final.rsplit("/", 1)[-1]
    else:
        ex = extract_page(resp.text, final)
        text, title = ex.text, ex.title or urlsplit(final).netloc
    if len(text.strip()) < 50:
        raise ImportError_("The page has no readable text (it may be an image/scanned PDF or need a login).")
    return final, title, text


def read_upload(filename: str, data: bytes) -> tuple[str, str]:
    """Return (title, text) for an uploaded PDF / text / CSV file."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise ImportError_("File is larger than 15 MB.")
    name = (filename or "upload").lower()
    if name.endswith(".pdf") or data[:4] == b"%PDF":
        try:
            text = _pdf_to_text(data, max_pages=200)
        except Exception as exc:  # noqa: BLE001
            raise ImportError_(f"Could not read the PDF: {exc}") from exc
    elif name.endswith((".txt", ".csv", ".tsv", ".md")):
        text = clean_text(data.decode("utf-8-sig", "ignore"))
    else:
        raise ImportError_("Upload a PDF, TXT or CSV file.")
    if len(text.strip()) < 50:
        raise ImportError_("The file has no readable text (it may be a scanned PDF).")
    return filename or "upload", text


def _chunks(text: str, size: int, limit: int) -> list[str]:
    out, buf = [], ""
    for line in text.splitlines():
        if len(buf) + len(line) + 1 > size and buf:
            out.append(buf)
            buf = ""
        buf += line + "\n"
    if buf.strip():
        out.append(buf)
    return out[:limit]


# ---------------------------------------------------------------- leads


def _intro_project(db: Session, company: Company, url: str, title: str, location: str | None,
                   description: str | None) -> Project:
    """A lead to hang the introduction email on, with the source as its evidence."""
    existing = db.scalar(select(Project).where(Project.company_id == company.id, Project.project_type == INTRO_TYPE))
    if existing:
        return existing
    source = urlsplit(url).netloc.removeprefix("www.") or title
    facts = [f"{company.name} is listed on {title or source}" + (f" ({source})" if source != title else "")]
    if description:
        facts.append(description.strip()[:300])
    p = Project(
        company_id=company.id,
        kind=OpportunityKind.PRIVATE_PROJECT,
        title=f"Introduction: {company.name}",
        project_type=INTRO_TYPE,
        stage="unknown",
        location_text=location,
        cluster=company.cluster,
        summary=description,
        key_facts=facts,
        is_current=True,
        is_relevant=True,
        ai_confidence=0.5,
        ai_reason=f"Imported from: {url}",
        grade=Grade.LOW,
        lead_status=LeadStatus.NEW,
        first_seen_at=utcnow(),
        last_evidence_at=utcnow(),
    )
    db.add(p)
    db.flush()
    db.add(Evidence(project_id=p.id, url=url, source_kind="link_import", title=title,
                    quote=(description or "")[:500] or None, published_at=None))
    return p


def _has_outreach_email(company: Company) -> bool:
    return any(c.email and not c.do_not_contact and is_outreach_mailbox(c.email) for c in company.contacts)


# ---------------------------------------------------------------- import


def extract_companies(source_url: str, title: str, text: str, *, max_chunks: int, chunk_size: int,
                      progress=None) -> tuple[list, int]:
    """AI pass only — touches no database, so a long file never holds a DB connection open."""
    ai = get_ai()
    if not ai.enabled:
        raise ImportError_("OpenAI is not configured, so the source cannot be read for companies.")
    chunks = _chunks(text, chunk_size, max_chunks)
    found, skipped = [], 0
    for i, chunk in enumerate(chunks, 1):
        try:
            items = ai.extract_listed_companies(title, source_url, chunk)
        except AIError as exc:
            log.warning("Import extraction failed for %s chunk %d: %s", source_url, i, exc)
            items = []
        for it in items:
            if it.is_industrial:
                found.append(it)
            else:
                skipped += 1
        if progress:
            progress(i, len(chunks), len(found))
    if not found:
        raise ImportError_("No industrial companies with details were found in this source.")
    return found, skipped


def import_text(db: Session, source_url: str, title: str, text: str, *, max_chunks: int, max_companies: int,
                chunk_size: int, progress=None) -> dict:
    """Extract companies from text and store companies + printed contacts. Intro leads only for usable emails."""
    found, skipped = extract_companies(source_url, title, text, max_chunks=max_chunks, chunk_size=chunk_size,
                                       progress=progress)
    rows = store_companies(db, source_url, title, found[:max_companies * 2], max_companies=max_companies)
    log_activity(db, "link_import", None, "imported", url=source_url, companies=len(rows), skipped=skipped)
    db.flush()
    return {"url": source_url, "title": title, "companies": rows, "skipped_non_industrial": skipped}


def store_companies(db: Session, source_url: str, title: str, found: list, *, max_companies: int,
                    seen: set | None = None) -> list[dict]:
    """Write extracted companies and their printed contacts; returns one row per stored company."""
    rows, seen = [], (seen if seen is not None else set())
    for item in found:
        if len(rows) >= max_companies:
            break
        name = (item.name or "").strip()
        if len(name) < 2 or name.lower() in seen:
            continue
        seen.add(name.lower())
        cluster = detect_cluster(" ".join(x for x in (item.location, item.description, name) if x))
        website = item.website if (item.website or "").startswith("http") else (
            f"https://{item.website.strip()}" if item.website else None)
        company = upsert_company(db, name, website=website, cluster=cluster, industry=item.industry,
                                 source="link_import")
        phone = item.phones[0] if item.phones else None
        added = []
        if item.emails:
            single = len(item.emails) == 1  # attach the printed person only when unambiguous
            for email in item.emails:
                if add_named_contact(db, company, item.contact_name if single else None,
                                     item.contact_title if single else None, email, source_url, phone=phone):
                    added.append(email.lower())
        elif item.contact_name:
            add_named_contact(db, company, item.contact_name, item.contact_title, None, source_url, phone=phone)
        project_id = None
        if _has_outreach_email(company):
            project = _intro_project(db, company, source_url, title, item.location, item.description)
            rescore_project(db, project)
            project_id = project.id
        rows.append({
            "company_id": company.id, "project_id": project_id, "name": company.name,
            "website": company.website, "cluster": company.cluster, "emails": added,
            "contact": item.contact_name, "phone": phone,
            "location": item.location, "description": item.description,
        })
    db.flush()
    return rows


def import_link(db: Session, url: str) -> dict:
    final, title, text = _read(get_fetcher(), url)
    return import_text(db, final, title, text, **LINK_LIMITS)


def enrich_and_draft(rows: list[dict], enrich: bool, draft: bool, source_url: str, title: str,
                     progress=None) -> dict:
    """Follow-up (no Celery/Redis needed): website enrichment, then intro lead + draft once an email exists."""
    from app.services.outreach import plan_outreach

    fetcher = get_fetcher()
    stats = {"enriched": 0, "leads": 0, "drafts": 0}
    for i, row in enumerate(rows, 1):
        try:
            with session_scope() as db:
                company = db.get(Company, row["company_id"])
                if not company or company.is_quality is False:  # ranked as a small/normal unit: no outreach
                    continue
                if enrich and company.website and not company.last_enriched_at:
                    enrich_company_contacts(db, fetcher, company)
                    company.last_enriched_at = utcnow()
                    stats["enriched"] += 1
                    db.flush()
                    db.refresh(company)
                if not _has_outreach_email(company):
                    continue
                project = _intro_project(db, company, source_url, title, row.get("location"), row.get("description"))
                rescore_project(db, project)
                stats["leads"] += 1
                if draft and plan_outreach(db, project, ignore_grade=True):
                    stats["drafts"] += 1
        except Exception:  # noqa: BLE001 — one bad company must not stop the rest
            log.exception("Import follow-up failed for company %s", row.get("company_id"))
        if progress:
            progress(i, len(rows))
    return stats


# ---------------------------------------------------------------- background file jobs


def _set(job_id: str, **kw) -> None:
    with _JOBS_LOCK:
        JOBS[job_id].update(kw)


def start_file_job(filename: str, data: bytes, enrich: bool, draft: bool) -> str:
    title, text = read_upload(filename, data)  # validate synchronously so bad files fail fast
    job_id = uuid.uuid4().hex[:12]
    with _JOBS_LOCK:
        JOBS[job_id] = {"id": job_id, "file": filename, "status": "reading", "progress": "starting",
                        "companies": 0, "skipped_non_industrial": 0, "with_email": 0, "drafts": 0, "error": None}
    threading.Thread(target=_run_file_job, args=(job_id, title, text, enrich, draft), daemon=True).start()
    return job_id


def _cache_path(text: str):
    import hashlib
    import tempfile
    from pathlib import Path

    return Path(tempfile.gettempdir()) / f"lead-import-{hashlib.sha256(text.encode()).hexdigest()[:16]}.json"


def _extract_cached(job_id: str, source: str, title: str, text: str) -> tuple[list, int]:
    """AI extraction is the slow, paid part: cache it per file so a later DB failure can resume for free."""
    import json

    from app.services.ai import ListedCompany

    path = _cache_path(text)
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        _set(job_id, progress="reused earlier extraction of this file")
        return [ListedCompany(**c) for c in data["found"]], data["skipped"]
    found, skipped = extract_companies(
        source, title, text, max_chunks=FILE_LIMITS["max_chunks"], chunk_size=FILE_LIMITS["chunk_size"],
        progress=lambda i, n, f: _set(job_id, progress=f"reading part {i}/{n}", companies=f),
    )
    path.write_text(json.dumps({"found": [c.model_dump() for c in found], "skipped": skipped}), encoding="utf-8")
    return found, skipped


def _run_file_job(job_id: str, title: str, text: str, enrich: bool, draft: bool) -> None:
    source = f"file:{title}"
    try:
        found, skipped = _extract_cached(job_id, source, title, text)
        _set(job_id, status="saving", skipped_non_industrial=skipped)
        rows, seen, batch = [], set(), 25
        for start in range(0, len(found), batch):  # short transactions: hosted Postgres drops long idle ones
            for attempt in range(4):
                tried = set(seen)  # a failed attempt must not mark its names as already saved
                try:
                    with session_scope() as db:
                        saved = store_companies(db, source, title, found[start:start + batch],
                                                max_companies=FILE_LIMITS["max_companies"] - len(rows), seen=tried)
                    break
                except OperationalError:
                    if attempt == 3:
                        raise
                    log.warning("Database dropped the connection; retrying batch at %s", start)
                    time.sleep(10 * (attempt + 1))
            seen = tried
            rows += saved
            _set(job_id, progress=f"saved {len(rows)} companies", companies=len(rows))
        with session_scope() as db:
            log_activity(db, "link_import", None, "imported", url=source, companies=len(rows), skipped=skipped)
        _set(job_id, status="enriching" if (enrich or draft) else "done", companies=len(rows),
             with_email=sum(1 for r in rows if r["emails"]))
        if enrich or draft:
            stats = enrich_and_draft(rows, enrich, draft, source, title,
                                     progress=lambda i, n: _set(job_id, progress=f"websites {i}/{n}"))
            _set(job_id, status="done", progress="finished", drafts=stats["drafts"], leads=stats["leads"],
                 enriched=stats["enriched"])
        else:
            _set(job_id, progress="finished")
    except ImportError_ as exc:
        _set(job_id, status="failed", error=str(exc))
    except Exception as exc:  # noqa: BLE001
        log.exception("File import job %s failed", job_id)
        _set(job_id, status="failed", error=str(exc)[:300])
