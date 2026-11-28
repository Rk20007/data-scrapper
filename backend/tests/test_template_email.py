"""Fixed operator template for the first email, with a facts-checked personalised opening."""

import pytest

import app.services.ai as ai_mod
from app.config import settings
from app.models import Company, Contact, Grade, LeadStatus, OpportunityKind, Outreach, OutreachStatus, Project
from app.services import outreach

TEMPLATE = """Subject: Partner for {company} | Acme Infra (₹10 Cr+ Turnover)
{greeting}

{opening}

We are reaching out to explore vendor empanelment with {company}.

Profile: {profile_url}

Warm regards,
{sender_name}
{sender_title} | {sender_company}
📞 {sender_phone}"""


class FakeAI:
    enabled = True

    def __init__(self, opening):
        self.opening = opening

    def write_opening(self, *, facts, knowledge, contact):
        assert "Farukhnagar" in knowledge
        return self.opening


@pytest.fixture
def files(tmp_path, monkeypatch):
    tpl = tmp_path / "t.txt"
    tpl.write_text(TEMPLATE, encoding="utf-8")
    kb = tmp_path / "kb.md"
    kb.write_text("Built an industrial warehouse at Horizon Industrial Park, Farukhnagar.", encoding="utf-8")
    for k, v in {"email_template_file": str(tpl), "sender_knowledge_file": str(kb), "sender_name": "Rahis Khan",
                 "sender_title": "Managing Director", "sender_phone": "+91-7056358738",
                 "sender_profile_url": "https://acme.example/profile.pdf"}.items():
        monkeypatch.setattr(settings, k, v)


def _outreach(db):
    c = Company(name="Delta Logistics", normalized_name="delta logistics")
    db.add(c)
    db.flush()
    p = Project(company_id=c.id, kind=OpportunityKind.PRIVATE_PROJECT, title="Delta warehouse at Bawal",
                project_type="warehouse", key_facts=["Delta Logistics will build a warehouse at Bawal"],
                is_current=True, is_relevant=True, grade=Grade.HIGH, lead_status=LeadStatus.NEW)
    k = Contact(company_id=c.id, email="purchase@delta.example", role_category="purchase", is_generic=True)
    db.add_all([p, k])
    db.flush()
    o = Outreach(project=p, company_id=c.id, contact=k, status=OutreachStatus.ACTIVE)
    db.add(o)
    db.flush()
    return o


def test_template_used_with_ai_opening(db, files, monkeypatch):
    opening = "I read that Delta Logistics will build a warehouse at Bawal; we built one at Farukhnagar."
    monkeypatch.setattr(ai_mod, "_ai", FakeAI(opening))
    msg = outreach.compose(db, _outreach(db), 0)
    assert msg.subject == "Partner for Delta Logistics | Acme Infra (₹10 Cr+ Turnover)"
    assert msg.body_text.startswith(f"Dear Purchase Team,\n\n{opening}\n\nWe are reaching out")
    assert "Rahis Khan\nManaging Director | Acme Infra" in msg.body_text
    assert "https://acme.example/profile.pdf" in msg.body_text
    assert "Regards,\nRahis" not in msg.body_text  # no second, auto-appended signature
    assert msg.generated_by == "ai_template"


def test_invented_number_in_opening_falls_back(db, files, monkeypatch):
    monkeypatch.setattr(ai_mod, "_ai", FakeAI("Delta is investing ₹50 crore at Bawal."))
    msg = outreach.compose(db, _outreach(db), 0)
    assert "50 crore" not in msg.body_text
    assert "I read about Delta Logistics's plans: Delta Logistics will build a warehouse at Bawal." in msg.body_text
    assert msg.generated_by == "template"
