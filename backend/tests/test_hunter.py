"""Hunter.io enrichment: verified emails only, credit guards, and grade gating (no real API calls)."""

import pytest

import app.services.hunter as hunter
from app.config import settings
from app.models import Company, Contact, Grade, OpportunityKind, Project


class Resp:
    def __init__(self, data, status=200):
        self.status_code, self._data, self.content = status, data, b"x"

    def json(self):
        return self._data


def _fake_api(credits=40, finder=None):
    calls = []

    def get(url, params=None, headers=None, timeout=None):
        assert headers == {"X-API-KEY": "test-key"} and "api_key" not in (params or {})  # key never in the URL
        path = url.rsplit("/", 1)[-1]
        calls.append(path)
        if path == "account":
            return Resp({"data": {"requests": {"credits": {"remaining": credits}}}})
        if path == "domain-search":
            return Resp({"data": {"emails": [
                {"value": "r.sharma@acme.in", "first_name": "Rakesh", "last_name": "Sharma",
                 "position": "Head - Projects", "confidence": 94, "verification": {"status": "valid"}},
                {"value": "old.guy@acme.in", "first_name": "Old", "last_name": "Guy", "position": "Plant Head",
                 "confidence": 60, "verification": {"status": "invalid"}},
                {"value": "careers@acme.in", "first_name": None, "last_name": None, "position": None,
                 "confidence": 90, "verification": {"status": "valid"}},
            ]}})
        if path == "email-finder":
            return Resp({"data": finder or {}})
        raise AssertionError(path)

    return get, calls


@pytest.fixture
def company(db, monkeypatch):
    monkeypatch.setattr(settings, "hunter_api_key", "test-key")
    c = Company(name="Acme", normalized_name="acme", domain="acme.in", website="https://acme.in")
    db.add(c)
    db.flush()
    db.add(Project(company_id=c.id, kind=OpportunityKind.PRIVATE_PROJECT, title="Acme plant", is_current=True,
                   is_relevant=True, grade=Grade.HOT))
    db.add(Contact(company_id=c.id, name="Sunita Rao", title="Purchase Head", role_category="purchase"))
    db.flush()
    db.refresh(c)
    return c


def test_adds_verified_emails_and_finds_known_person(db, company, monkeypatch):
    get, calls = _fake_api(finder={"email": "sunita.rao@acme.in", "score": 91, "verification": {"status": "valid"}})
    monkeypatch.setattr(hunter.httpx, "get", get)
    assert hunter.enrich_with_hunter(db, None, company) == 2
    emails = {c.email for c in company.contacts if c.email}
    assert emails == {"r.sharma@acme.in", "sunita.rao@acme.in"}  # invalid + careers@ skipped
    assert "email-finder" in calls


def test_skips_when_credits_low(db, company, monkeypatch):
    get, calls = _fake_api(credits=3)
    monkeypatch.setattr(hunter.httpx, "get", get)
    assert hunter.enrich_with_hunter(db, None, company) == 0
    assert calls == ["account"]  # only the free account check


def test_skips_low_grade_companies(db, company, monkeypatch):
    company.projects[0].grade = Grade.WARM
    get, calls = _fake_api()
    monkeypatch.setattr(hunter.httpx, "get", get)
    assert hunter.enrich_with_hunter(db, None, company) == 0
    assert calls == []
