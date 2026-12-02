"""Keep only good (large / established) companies, verify their websites and draft introductions.

Small units get is_quality False and are never drafted. Drafts follow the normal approval mode.
A suggested website is accepted only if its homepage mentions the company's distinctive name word.
"""

import logging
import re
from urllib.parse import urlsplit

from sqlalchemy import case, or_, select
from sqlalchemy.exc import OperationalError

from app.db import session_scope
from app.models import Company, Contact, Outreach
from app.services.ai import AIError, get_ai
from app.services.extraction import extract_page, registered_domain
from app.services.http import FetchError, get_fetcher
from app.services.link_import import enrich_and_draft

log = logging.getLogger(__name__)

GENERIC = {"india", "private", "limited", "pvt", "ltd", "the", "and", "industries", "industry", "company", "co",
           "group", "unit", "plant", "bhiwadi", "neemrana", "enterprises", "international", "products", "llp"}


def distinctive_words(name: str) -> list[str]:
    words = [w for w in re.findall(r"[a-z0-9]+", name.lower()) if len(w) >= 3 and w not in GENERIC]
    return words[:2]


def verify_site(fetcher, name: str, domain: str) -> str | None:
    words = distinctive_words(name)
    if not words:
        return None
    for url in (f"https://www.{domain}", f"https://{domain}"):
        try:
            resp = fetcher.get(url, retries=0)
        except FetchError:
            continue
        page = extract_page(resp.text, str(resp.url))
        blob = f"{page.title or ''} {page.text[:5000]}".lower()
        if any(w in blob for w in words):
            return _origin(str(resp.url))
    return None


def _origin(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"


def rank_unranked(limit: int, source: str = "link_import") -> dict:
    """Tier imported directory companies that have not been ranked yet."""
    with session_scope() as db:
        todo = db.execute(select(Company.id, Company.name, Company.industry, Company.cluster)
                          .where(Company.source == source, Company.size_tier == "unknown")
                          .order_by(Company.id).limit(limit)).all()
    if not todo:
        return {"large": 0, "mid": 0, "small": 0, "sites": 0}
    ai, fetcher = get_ai(), get_fetcher()
    counts = {"large": 0, "mid": 0, "small": 0, "sites": 0}
    for start in range(0, len(todo), 60):
        batch = todo[start:start + 60]
        lines = [f"{n} | {ind or ''} | {cl or ''}" for _, n, ind, cl in batch]
        try:
            # the model often echoes the whole "name | industry | cluster" line as the name
            ranked = {r.name.split(" | ")[0].strip().lower(): r for r in ai.rank_companies(lines)}
        except AIError as exc:
            log.warning("rank batch failed: %s", exc)
            continue
        # website checks are slow: do them with no DB transaction open (hosted Postgres drops idle ones)
        sites = {}
        for cid, name, _, _ in batch:
            r = ranked.get(name.strip().lower())
            if r and r.tier != "small" and r.likely_domain:
                dom = registered_domain(r.likely_domain)
                site = verify_site(fetcher, name, dom) if dom else None
                if site:
                    sites[cid] = (site, dom)
        matched = 0
        try:
            with session_scope() as db:
                for cid, name, _, _ in batch:
                    r = ranked.get(name.strip().lower())
                    c = db.get(Company, cid)
                    if not r or not c:
                        continue
                    matched += 1
                    c.size_tier, c.is_quality = r.tier, r.tier in ("large", "mid")
                    counts[r.tier] += 1
                    if cid in sites and not c.website:
                        site, dom = sites[cid]
                        if not db.scalar(select(Company.id).where(Company.domain == dom, Company.id != c.id)):
                            c.website, c.domain = site, dom
                            counts["sites"] += 1
                            db.flush()
        except OperationalError as exc:
            log.warning("save failed, batch stays unranked: %s", str(exc)[:100])
            continue
        if matched < len(batch):
            log.warning("only %s/%s names matched", matched, len(batch))
        log.info("ranked %s/%s %s", min(start + 60, len(todo)), len(todo), counts)
    return counts


def draft_candidates(limit: int) -> list[dict]:
    """Good companies (large first) never contacted, with a website still to read or an email already found."""
    has_email = select(Contact.id).where(Contact.company_id == Company.id, Contact.email.is_not(None)).exists()
    contacted = select(Outreach.id).where(Outreach.company_id == Company.id).exists()
    with session_scope() as db:
        rows = db.execute(
            select(Company.id, Company.cluster, Company.industry)
            .where(Company.is_quality.is_(True), ~contacted,
                   or_(has_email, Company.website.is_not(None) & Company.last_enriched_at.is_(None)))
            .order_by(case((Company.size_tier == "large", 0), else_=1), Company.id).limit(limit)
        ).all()
    return [{"company_id": i, "location": cl, "description": ind} for i, cl, ind in rows]


def daily_run(rank_limit: int = 300, company_limit: int = 30, draft: bool = True) -> dict:
    counts = rank_unranked(rank_limit)
    stats = enrich_and_draft(draft_candidates(company_limit), enrich=True, draft=draft,
                             source_url="daily:good-companies", title="Industrial directory")
    return {**counts, **stats}
