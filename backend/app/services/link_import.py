"""Import companies and contacts from a link the operator pastes (directory, member list, PDF, article,
company site), then optionally enrich each company's website and draft an introduction email.

Nothing is invented: emails, phones and websites are kept only if printed on the page (see
AIService.extract_listed_companies), and drafts still wait for approval like every other email.
"""

import logging
from urllib.parse import urlsplit

from sqlalchemy import select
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
from app.services.contacts import enrich_company_contacts
from app.services.entities import add_named_contact, rescore_project, upsert_company
from app.services.extraction import clean_text, detect_cluster, extract_page
from app.services.http import BlockedByRobots, FetchError, Fetcher, get_fetcher

log = logging.getLogger(__name__)

MAX_CHUNKS = 4  # bounds AI cost for very long pages / PDFs
MAX_COMPANIES = 60
INTRO_TYPE = "introduction"


class ImportError_(Exception):
    """User-facing import failure (bad link, blocked, nothing readable)."""


def _read(fetcher: Fetcher, url: str) -> tuple[str, str, str]:
    """Return (final_url, title, text) for an HTML page or a PDF."""
    from app.services.pipeline import _pdf_text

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
            text = clean_text(_pdf_text(resp.content, max_pages=40))
        except Exception as exc:  # noqa: BLE001 — malformed / scanned PDFs
            raise ImportError_(f"Could not read the PDF: {exc}") from exc
        title = final.rsplit("/", 1)[-1]
    else:
        ex = extract_page(resp.text, final)
        text, title = ex.text, ex.title or urlsplit(final).netloc
    if len(text.strip()) < 50:
        raise ImportError_("The page has no readable text (it may be an image/scanned PDF or need a login).")
    return final, title, text


def _chunks(text: str, size: int) -> list[str]:
    out, buf = [], ""
    for line in text.splitlines():
        if len(buf) + len(line) + 1 > size and buf:
            out.append(buf)
            buf = ""
        buf += line + "\n"
    if buf.strip():
        out.append(buf)
    return out[:MAX_CHUNKS]


def _intro_project(db: Session, company: Company, url: str, title: str, location: str | None,
                   description: str | None) -> Project:
    """A lead to hang the introduction email on, with the pasted link as its evidence."""
    existing = db.scalar(select(Project).where(Project.company_id == company.id, Project.project_type == INTRO_TYPE))
    if existing:
        return existing
    source = urlsplit(url).netloc.removeprefix("www.")
    facts = [f"{company.name} is listed on {title or source} ({source})"]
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
        ai_reason=f"Imported from link: {url}",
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


def import_link(db: Session, url: str) -> dict:
    """Synchronous part: read the link and store companies, contacts and introduction leads."""
    ai = get_ai()
    if not ai.enabled:
        raise ImportError_("OpenAI is not configured, so the page cannot be read for companies.")
    final, title, text = _read(get_fetcher(), url)

    found = []
    for chunk in _chunks(text, 12000):
        try:
            found += ai.extract_listed_companies(title, final, chunk)
        except AIError as exc:
            log.warning("Link import extraction failed for %s: %s", final, exc)
    if not found:
        raise ImportError_("No companies with details were found on this page.")

    rows, seen = [], set()
    for item in found[:MAX_COMPANIES]:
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
            # Attach the printed person only when there is exactly one email to attach them to.
            single = len(item.emails) == 1
            for email in item.emails:
                c = add_named_contact(db, company, item.contact_name if single else None,
                                      item.contact_title if single else None, email, final, phone=phone)
                if c:
                    added.append(email.lower())
        elif item.contact_name:
            add_named_contact(db, company, item.contact_name, item.contact_title, None, final, phone=phone)
        project = _intro_project(db, company, final, title, item.location, item.description)
        rescore_project(db, project)
        rows.append({
            "company_id": company.id, "project_id": project.id, "name": company.name,
            "website": company.website, "cluster": company.cluster, "emails": added,
            "contact": item.contact_name, "phone": phone,
        })
    log_activity(db, "link_import", None, "imported", url=final, companies=len(rows))
    db.flush()
    return {"url": final, "title": title, "companies": rows}


def enrich_and_draft(project_ids: list[int], enrich: bool, draft: bool) -> None:
    """Background part (no Celery/Redis needed): website enrichment and introduction drafts."""
    from app.services.outreach import plan_outreach

    fetcher = get_fetcher()
    for pid in project_ids:
        try:
            with session_scope() as db:
                project = db.get(Project, pid)
                if not project or not project.company:
                    continue
                company = project.company
                if enrich and company.website and not company.last_enriched_at:
                    enrich_company_contacts(db, fetcher, company)
                    company.last_enriched_at = utcnow()
                rescore_project(db, project)
                if draft:
                    plan_outreach(db, project, ignore_grade=True)
        except Exception:  # noqa: BLE001 — one bad company must not stop the rest
            log.exception("Link import follow-up failed for project %s", pid)
