"""Hunter.io lookups: verified B2B emails for a company domain, and email-by-name for people we already
know (e.g. a project head found on the company site or in public LinkedIn search results).

Credits are scarce (free plan: 50/month), so every call is guarded:
- only companies with a current HOT/HIGH lead (configurable) and no good decision-maker email yet
- at most one domain search + HUNTER_FINDER_PER_COMPANY name lookups per company
- stop when the account has HUNTER_MIN_REMAINING credits or fewer
Nothing is guessed here: only emails Hunter returns, and never ones it marks invalid.
"""

import logging

import httpx
from sqlalchemy.orm import Session

from app.config import settings
from app.models import GRADE_RANK, Company, Grade, RoleCategory
from app.services.http import FetchError, Fetcher

log = logging.getLogger(__name__)

API = "https://api.hunter.io/v2"
DECISION_ROLES = (RoleCategory.PROJECT_HEAD, RoleCategory.PURCHASE, RoleCategory.CIVIL_ENGINEERING,
                  RoleCategory.PLANT_HEAD)
FINDER_ORDER = list(DECISION_ROLES) + [RoleCategory.MANAGEMENT]


def enabled() -> bool:
    return bool(settings.hunter_api_key)


def _get(fetcher: Fetcher, path: str, **params) -> dict:
    # Key goes in a header, not the URL, so it never lands in request logs. `fetcher` is unused but kept so
    # callers/tests can pass the shared one.
    try:
        resp = httpx.get(f"{API}/{path}", params=params, headers={"X-API-KEY": settings.hunter_api_key},
                         timeout=30)
    except httpx.HTTPError as exc:
        raise FetchError(f"Hunter request failed: {exc}") from exc
    if resp.status_code >= 400:
        detail = (resp.json().get("errors") or [{}])[0].get("details", "") if resp.content else ""
        raise FetchError(f"Hunter HTTP {resp.status_code}: {detail}")
    return resp.json().get("data") or {}


def credits_remaining(fetcher: Fetcher) -> float | None:
    try:
        req = _get(fetcher, "account").get("requests", {})
        return float(req.get("credits", req.get("searches", {})).get("remaining"))
    except (FetchError, ValueError, TypeError, AttributeError) as exc:
        log.warning("Hunter account check failed: %s", exc)
        return None


def _worth_it(company: Company) -> bool:
    min_rank = GRADE_RANK.get(Grade(settings.hunter_min_grade), 2)
    has_lead = any(p.is_current and p.is_relevant and GRADE_RANK.get(Grade(p.grade), 0) >= min_rank
                   for p in company.projects)
    has_decision_email = any(c.email and not c.do_not_contact and c.role_category in DECISION_ROLES
                             for c in company.contacts)
    return bool(company.domain) and has_lead and not has_decision_email


def _budget_ok(fetcher: Fetcher) -> bool:
    left = credits_remaining(fetcher)
    if left is None or left <= settings.hunter_min_remaining:
        log.info("Hunter skipped: %s credits remaining (reserve %s)", left, settings.hunter_min_remaining)
        return False
    return True


def enrich_with_hunter(db: Session, fetcher: Fetcher, company: Company, *, force: bool = False) -> int:
    """Add Hunter-found contacts to the company. Returns how many contacts were added or updated."""
    from app.services.contacts import is_outreach_mailbox
    from app.services.entities import add_named_contact

    if not enabled() or not company.domain or not (force or _worth_it(company)) or not _budget_ok(fetcher):
        return 0
    touched = 0
    source = f"https://hunter.io/search/{company.domain}"

    # 1) Domain search: senior people with verified emails at the company's domain.
    try:
        data = _get(fetcher, "domain-search", domain=company.domain, type="personal", limit=10,
                    seniority="senior,executive")
    except FetchError as exc:
        log.warning("Hunter domain search failed for %s: %s", company.domain, exc)
        data = {}
    for e in data.get("emails") or []:
        email = (e.get("value") or "").lower()
        status = (e.get("verification") or {}).get("status")
        if not email or status == "invalid" or not is_outreach_mailbox(email):
            continue
        name = " ".join(x for x in (e.get("first_name"), e.get("last_name")) if x) or None
        c = add_named_contact(db, company, name, e.get("position"), email, source,
                              phone=e.get("phone_number"), profile_url=e.get("linkedin"))
        if c:
            c.confidence = max(c.confidence or 0, (e.get("confidence") or 50) / 100)
            touched += 1

    # 2) Email finder for already-known decision makers who still have no email.
    named = sorted(
        (c for c in company.contacts if c.name and not c.email and not c.do_not_contact
         and c.role_category in FINDER_ORDER),
        key=lambda c: FINDER_ORDER.index(c.role_category),
    )
    for contact in named[: settings.hunter_finder_per_company]:
        if not _budget_ok(fetcher):
            break
        parts = contact.name.replace("Mr. ", "").replace("Ms. ", "").replace("Shri ", "").split()
        if len(parts) < 2:
            continue
        try:
            found = _get(fetcher, "email-finder", domain=company.domain, first_name=parts[0], last_name=parts[-1])
        except FetchError as exc:
            log.info("Hunter finder found nothing for %s: %s", contact.name, exc)
            continue
        email = (found.get("email") or "").lower()
        status = (found.get("verification") or {}).get("status")
        if email and status != "invalid" and (found.get("score") or 0) >= settings.hunter_min_score:
            add_named_contact(db, company, contact.name, contact.title, email, source)
            contact.confidence = max(contact.confidence or 0, (found.get("score") or 0) / 100)
            touched += 1
    db.flush()
    return touched
