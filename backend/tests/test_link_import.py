"""Link import: pasted page → companies + printed contacts → introduction lead → draft awaiting approval."""

import pytest
from sqlalchemy import select

import app.services.ai as ai_mod
import app.services.link_import as link_import
from app.models import Company, Contact, EmailMessage, EmailStatus, Project
from app.services.ai import AIService, GeneratedEmail, ListedCompanies, ListedCompany
from app.services.runtime_settings import update_runtime

PAGE = """<html><head><title>Bhiwadi Manufacturers Association - Members</title></head><body>
<h1>Members</h1>
<p>Acme Forgings Pvt Ltd, RIICO Industrial Area, Bhiwadi. Forged auto parts.
Contact: Rakesh Sharma, GM Projects. projects@acmeforge.in, +91 98290 11111. www.acmeforge.in</p>
<p>Beta Plastics, Chopanki. Injection moulding. careers@betaplastics.in</p>
</body></html>"""


class FakeResp:
    def __init__(self, url, text):
        self.url, self.text, self.content = url, text, text.encode()
        self.headers = {"content-type": "text/html"}


class FakeFetcher:
    def get(self, url, **kw):
        if "members" in url:
            return FakeResp(url, PAGE)
        from app.services.http import FetchError

        raise FetchError("network disabled in tests")


class FakeAI:
    enabled = True

    def extract_listed_companies(self, title, url, text):
        return [
            ListedCompany(name="Acme Forgings Pvt Ltd", website="www.acmeforge.in", industry="Forging",
                          location="RIICO Industrial Area, Bhiwadi", description="Forged auto parts",
                          contact_name="Rakesh Sharma", contact_title="GM Projects",
                          emails=["projects@acmeforge.in"], phones=["+91 98290 11111"], is_industrial=True),
            ListedCompany(name="Beta Plastics", website=None, industry="Plastics", location="Chopanki",
                          description="Injection moulding", contact_name=None, contact_title=None,
                          emails=["careers@betaplastics.in"], phones=[], is_industrial=True),
            ListedCompany(name="City Dental Clinic", website=None, industry=None, location="Bhiwadi",
                          description="Dentist", contact_name=None, contact_title=None,
                          emails=["clinic@dental.example"], phones=[], is_industrial=False),
        ]

    def write_email(self, *, facts, sender, contact, followup_step=0, original_subject=None):
        assert facts["project_type"] == "introduction"
        return GeneratedEmail(subject="Introduction from a civil contractor",
                              body="Dear Rakesh Sharma,\n\nWe found Acme Forgings on the BMA member list.",
                              facts_referenced=facts["verified_facts"])


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setattr(ai_mod, "_ai", FakeAI())
    monkeypatch.setattr(link_import, "get_fetcher", lambda: FakeFetcher())


def _client():
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app)
    token = client.post("/api/auth/login", json={"email": "admin@test.local", "password": "pw"}).json()["access_token"]
    return client, {"Authorization": f"Bearer {token}"}


def test_import_link_creates_companies_contacts_and_approval_draft(db, setup):
    update_runtime(db, {"email_send_mode": "approval"})
    db.commit()
    client, h = _client()
    r = client.post("/api/companies/import-url", json={"url": "https://bma.example.org/members", "enrich": False},
                    headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [c["name"] for c in body["companies"]] == ["Acme Forgings Pvt Ltd", "Beta Plastics"]
    assert body["skipped_non_industrial"] == 1  # the clinic is not a prospect
    assert body["companies"][0]["cluster"] == "Bhiwadi"

    db.expire_all()
    acme = db.scalar(select(Company).where(Company.name == "Acme Forgings Pvt Ltd"))
    assert acme.website == "https://www.acmeforge.in"
    contact = db.scalar(select(Contact).where(Contact.email == "projects@acmeforge.in"))
    assert contact.name == "Rakesh Sharma" and contact.email_source_url == "https://bma.example.org/members"
    intro = db.scalar(select(Project).where(Project.company_id == acme.id))
    assert intro.project_type == "introduction" and intro.evidence[0].url == "https://bma.example.org/members"

    beta = db.scalar(select(Company).where(Company.name == "Beta Plastics"))
    assert db.scalar(select(Project).where(Project.company_id == beta.id)) is None  # no usable email → no lead

    # Background task ran: Acme gets a draft awaiting approval; Beta only has a careers@ mailbox → no draft.
    msgs = db.scalars(select(EmailMessage)).all()
    assert [m.to_email for m in msgs] == ["projects@acmeforge.in"]
    assert msgs[0].status == EmailStatus.DRAFT


def test_import_link_reports_unreadable_link(db, setup):
    client, h = _client()
    r = client.post("/api/companies/import-url", json={"url": "https://bad.example.org/x"}, headers=h)
    assert r.status_code == 400 and "Could not open" in r.json()["detail"]


def test_extraction_drops_details_not_printed_on_page(monkeypatch):
    svc = AIService()
    invented = ListedCompanies(companies=[ListedCompany(
        name="Acme", website="www.acme-invented.com", industry=None, location=None, description=None,
        contact_name=None, contact_title=None, emails=["real@acme.in", "guess@acme.in"],
        phones=["+91 98290 11111", "+91 90000 22222"], is_industrial=True)])
    monkeypatch.setattr(svc, "_parse", lambda *a, **k: invented)
    [c] = svc.extract_listed_companies("t", "u", "Acme real@acme.in phone 98290 11111")
    assert c.emails == ["real@acme.in"]
    assert c.phones == ["+91 98290 11111"]
    assert c.website is None


def test_file_job_imports_uploaded_text(db, setup, monkeypatch):
    update_runtime(db, {"email_send_mode": "approval"})
    db.commit()
    started = []
    monkeypatch.setattr(link_import.threading, "Thread",
                        lambda target, args, daemon: type("T", (), {"start": lambda self: started.append((target, args))})())
    job_id = link_import.start_file_job("members.txt", PAGE.encode(), enrich=False, draft=True)
    target, args = started[0]
    target(*args)  # run the background job inline
    job = link_import.JOBS[job_id]
    assert job["status"] == "done", job
    assert job["companies"] == 2 and job["skipped_non_industrial"] == 1 and job["drafts"] == 1
    db.expire_all()
    assert [m.to_email for m in db.scalars(select(EmailMessage))] == ["projects@acmeforge.in"]


def test_file_upload_rejects_unsupported_type(db, setup):
    with pytest.raises(link_import.ImportError_):
        link_import.read_upload("photo.png", b"PNG image bytes, not a document")
