"""OpenAI-powered classification, extraction and email writing (structured outputs)."""

import logging
import re
from datetime import date
from typing import Literal

from pydantic import BaseModel

from app.config import settings
from app.services.extraction import truncate

log = logging.getLogger(__name__)

ProjectType = Literal["factory", "warehouse", "peb", "civil", "construction", "expansion", "epc", "industrial_park", "other"]
Stage = Literal[
    "announced", "planning", "land_acquired", "approved", "tendering", "under_construction", "completed", "unknown"
]


class AIError(Exception):
    pass


# ---------------------------------------------------------------- schemas
# Structured-output schemas: every field is required (nullable where optional), no defaults.


class MentionedPerson(BaseModel):
    name: str
    title: str | None
    email: str | None


class ProjectClassification(BaseModel):
    is_relevant: bool
    is_current: bool
    reason: str
    opportunity_kind: Literal["private_project", "tender", "none"]
    company_name: str | None
    company_website: str | None
    project_title: str | None
    project_type: ProjectType
    stage: Stage
    location_text: str | None
    cluster: str | None
    investment_inr_crore: float | None
    area_sqft: float | None
    expected_timeline: str | None
    announcement_date: str | None
    tender_ref: str | None
    tender_authority: str | None
    tender_closing_date: str | None
    tender_value_inr: float | None
    key_facts: list[str]
    confidence: float
    people_mentioned: list[MentionedPerson]


class CompanyAssessment(BaseModel):
    industry: str | None
    size_tier: Literal["large", "mid", "small", "unknown"]
    employee_estimate: int | None
    is_quality: bool
    reason: str


class DiscoveredCompany(BaseModel):
    name: str
    website: str | None
    cluster: str | None
    industry: str | None
    evidence: str


class DiscoveredCompanies(BaseModel):
    companies: list[DiscoveredCompany]


class ExtractedPerson(BaseModel):
    name: str
    title: str
    email: str | None
    phone: str | None


class ExtractedPeople(BaseModel):
    people: list[ExtractedPerson]


class ListedCompany(BaseModel):
    name: str
    website: str | None
    industry: str | None
    location: str | None
    description: str | None
    contact_name: str | None
    contact_title: str | None
    emails: list[str]
    phones: list[str]
    is_industrial: bool


class ListedCompanies(BaseModel):
    companies: list[ListedCompany]


class RankedCompany(BaseModel):
    name: str
    tier: Literal["large", "mid", "small"]
    likely_domain: str | None
    reason: str


class RankedCompanies(BaseModel):
    companies: list[RankedCompany]


class Opening(BaseModel):
    text: str


class GeneratedEmail(BaseModel):
    subject: str
    body: str
    facts_referenced: list[str]


class ReplyClassification(BaseModel):
    classification: Literal["interested", "question", "not_interested", "unsubscribe", "out_of_office", "bounce", "other"]
    summary: str


# ---------------------------------------------------------------- prompts

CLASSIFY_SYSTEM = """You are an analyst for an industrial construction contractor (PEB, civil, factory and warehouse \
construction, EPC) operating ONLY in these Rajasthan industrial clusters: {clusters} (Khairthal-Tijara / Alwar / \
Kotputli-Behror districts, incl. Chopanki, Pathredi, Kahrani, Ghiloth, Shahjahanpur, Majrakath, Sotanala).

Decide whether the document reveals a construction opportunity there:
- New factory/plant/unit, warehouse/logistics park, PEB shed, civil works, capacity expansion, EPC package, \
industrial park infrastructure, land allotment with intent to build, or a public tender for such works.

Rules (strict):
- Use ONLY facts stated in the document. Never guess figures, names, dates or locations. Use null when not stated.
- is_relevant = true only if the opportunity is located in (or explicitly planned for) one of the clusters above \
AND involves physical construction/expansion work a contractor could bid for.
- is_current = true only if the work is still upcoming or ongoing as of {today}: not completed/inaugurated, \
not cancelled, and the source information is not stale (announcements older than ~18 months with no newer \
progress are NOT current). Tenders are current only if the closing date has not passed (or is not stated and the \
notice looks recent).
- cluster must be exactly one of {clusters} or null.
- opportunity_kind: "tender" for a public procurement notice (RIICO, PWD, NIC e-proc, CPPP etc.), \
"private_project" for a company's own project, "none" otherwise.
- key_facts: 1-6 short factual statements copied or closely paraphrased from the document (these will be shown as \
evidence and used in outreach emails, so they must be verifiable from the text).
- investment_inr_crore: convert only explicit amounts (e.g. "Rs 500 crore" -> 500; "$10 million" -> null unless INR given).
- people_mentioned: only people named in the text with their stated designation (and email only if printed).
- confidence: 0.0-1.0, how sure you are about relevance + currency given the evidence quality.
- Dates as YYYY-MM-DD when determinable, else null."""

ASSESS_SYSTEM = """You assess whether an industrial company is a worthwhile B2B prospect for an industrial \
construction contractor. "Quality" means an established manufacturer / logistics operator / MNC / listed or \
large-group company with real facilities (typically 100+ employees or significant turnover), not a trader, \
broker, directory listing, or tiny workshop. Use only the provided text; if unclear, use size_tier "unknown" and \
is_quality false."""

DISCOVER_SYSTEM = """Extract industrial companies (manufacturers, warehouses/logistics operators, industrial \
developers) that operate or plan facilities in {clusters}. Exclude directories, news publishers, government \
bodies, real-estate brokers, job portals and construction contractors. Only include companies named in the text. \
Website only if explicitly present. cluster must be one of {clusters} or null."""

PEOPLE_SYSTEM = """Extract people named on this company web page together with their exact job title as printed. \
Include only people whose title is shown. Include an email/phone only if it is printed next to that person. \
Never infer or construct email addresses."""

LISTING_SYSTEM = """Extract the companies listed or described on this page (a directory, member list, \
exhibitor list, allotment list, article or a company's own website) together with their contact details. Rules:
- Only companies actually named on the page. Skip the page publisher itself unless the page is that company's own site.
- emails, phones, website: copy only what is printed on the page for THAT company. Never infer, guess or construct \
an email address or website.
- contact_name / contact_title: only a person printed next to that company, with the designation as printed.
- location: town / industrial area as printed (e.g. "RIICO Industrial Area, Bhiwadi").
- description: one short factual line from the page about what the company does or why it is listed.
- is_industrial: true for a factory, plant, manufacturer, processing unit, warehouse/logistics operator or industrial \
developer (a business that owns or runs industrial premises); false for shops, stores, dealers, showrooms, clinics, \
hospitals, labs, schools, hotels, restaurants, consultants, CAs, agencies, repair/service centres, individuals, \
residences and government offices. A page that is one company's own website: true if it is industrial.
- Use null or [] when something is not on the page."""

EMAIL_SYSTEM = """You write short, professional, personalised B2B cold emails for an Indian industrial \
construction company. Hard rules:
- Use ONLY the facts in PROJECT_FACTS and SENDER. Never invent numbers, dates, names, clients, certifications, \
or claims. Do not exaggerate. If a fact is not provided, do not mention it.
- Refer to the project the way the source describes it; mention the source type naturally (e.g. "I read that…").
- 90-150 words, plain text, no markdown, no emojis, no attachments mentioned, no fake urgency.
- One clear, low-friction call to action (a short call or site visit discussion).
- Greeting: use the contact's name if given, otherwise address the role/team.
- Do NOT include a signature or unsubscribe text; it is appended automatically.
- Subject: specific, under 70 characters, no clickbait, no ALL CAPS.
- If PROJECT_FACTS.project_type is "introduction", no specific construction project is known: write a brief \
general introduction that mentions where the company was found (verified_facts), offer the sender's services for \
any upcoming construction, expansion or maintenance work, and do NOT claim or imply that they have a project."""

RANK_SYSTEM = """You rank Indian industrial companies (from a Bhiwadi/Neemrana/Alwar industrial directory) by how \
established they are, using only your general knowledge plus the name/type given. For each input line return:
- tier "large": MNC, listed company, well-known national brand or large business group unit (e.g. Hero MotoCorp, \
Saint-Gobain, KEI Industries, Jaquar, Kajaria, Havells, Bosch, Daikin, L&T, Tata Steel).
- tier "mid": an established manufacturing/industrial company you have reasonable knowledge of, or a Pvt Ltd/Ltd \
manufacturer that clearly runs a factory (not a trader).
- tier "small": proprietorships, traders, shops, workshops, crushers, individuals, generic or unknown names.
- likely_domain: the company's official website domain ONLY if you are confident it is correct (e.g. "kei-ind.com"); \
otherwise null. Never guess.
Return one entry per input line, with the name exactly as given. Be strict: when unsure, choose the lower tier."""

OPENING_SYSTEM = """Write the personalised opening (1-2 sentences, max 55 words) of a B2B email from an Indian \
civil contractor to a company. It goes right after the greeting and before a fixed company introduction. Rules:
- Use ONLY PROJECT_FACTS and SENDER_KNOWLEDGE. Never invent numbers, names, clients or claims.
- If project_type is "introduction": say where the company was found (from verified_facts); do not imply a project.
- Otherwise: mention what you read about the recipient's project (naturally, e.g. "I read that…").
- You may add ONE short clause linking a directly relevant executed work from SENDER_KNOWLEDGE (e.g. a warehouse \
for a warehouse/factory project, a pipeline for a pipeline project). Skip it if nothing is clearly relevant.
- No greeting, no sign-off, no company boilerplate (that follows), no markdown, plain sentences."""

FOLLOWUP_SYSTEM = EMAIL_SYSTEM + """
This is follow-up #{step}. Keep it to 40-80 words, polite, reference the earlier email briefly, add no new claims. \
For the final follow-up, say you will not follow up further. The subject must be "Re: " + the original subject."""

REPLY_SYSTEM = """Classify a reply to a B2B outreach email.
- interested: wants to talk/meet/receive a quote or details.
- question: asks something without clear interest/decline.
- not_interested: declines, already has a vendor, no requirement.
- unsubscribe: asks to stop emailing / remove from list.
- out_of_office: auto-reply / away notice.
- bounce: delivery failure notification.
- other: anything else.
Summarise in one sentence."""


# ---------------------------------------------------------------- service


class AIService:
    def __init__(self):
        self._client = None
        if settings.openai_api_key:
            from openai import OpenAI

            self._client = OpenAI(api_key=settings.openai_api_key, timeout=90, max_retries=3)

    @property
    def enabled(self) -> bool:
        return self._client is not None

    def _parse(self, system: str, user: str, schema: type[BaseModel], temperature: float = 0.1):
        if not self._client:
            raise AIError("OpenAI is not configured")
        try:
            resp = self._client.chat.completions.parse(
                model=settings.openai_model,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                response_format=schema,
                temperature=temperature,
            )
        except Exception as exc:  # network / API errors
            raise AIError(str(exc)) from exc
        record_usage(schema.__name__, resp.usage)
        msg = resp.choices[0].message
        if msg.refusal or msg.parsed is None:
            raise AIError(f"Model refused or returned no parse: {msg.refusal}")
        return msg.parsed

    @staticmethod
    def _clusters() -> str:
        return ", ".join(settings.target_clusters)

    def classify_document(
        self, *, title: str, url: str, text: str, published_at: str | None, source_kind: str, company_hint: str | None
    ) -> ProjectClassification:
        system = CLASSIFY_SYSTEM.format(clusters=self._clusters(), today=date.today().isoformat())
        user = (
            f"SOURCE_KIND: {source_kind}\nURL: {url}\nPUBLISHED: {published_at or 'unknown'}\n"
            f"COMPANY_HINT: {company_hint or 'none'}\nTITLE: {title}\n\nDOCUMENT:\n"
            f"{truncate(text, settings.openai_max_input_chars)}"
        )
        result = self._parse(system, user, ProjectClassification)
        if result.cluster not in settings.target_clusters:
            result.cluster = None
        result.confidence = max(0.0, min(1.0, result.confidence))
        return result

    def assess_company(self, name: str, text: str) -> CompanyAssessment:
        user = f"COMPANY: {name}\n\nPUBLIC INFORMATION:\n{truncate(text, 8000)}"
        return self._parse(ASSESS_SYSTEM, user, CompanyAssessment)

    def discover_companies(self, text: str) -> list[DiscoveredCompany]:
        system = DISCOVER_SYSTEM.format(clusters=self._clusters())
        result = self._parse(system, truncate(text, settings.openai_max_input_chars), DiscoveredCompanies)
        for c in result.companies:
            if c.cluster not in settings.target_clusters:
                c.cluster = None
        return result.companies

    def extract_people(self, company: str, text: str) -> list[ExtractedPerson]:
        user = f"COMPANY: {company}\n\nPAGE TEXT:\n{truncate(text, 10000)}"
        people = self._parse(PEOPLE_SYSTEM, user, ExtractedPeople).people
        low = text.lower()
        for p in people:  # enforce: email must be printed verbatim on the page
            if p.email and p.email.lower() not in low:
                p.email = None
        return people

    def extract_listed_companies(self, page_title: str, url: str, text: str) -> list[ListedCompany]:
        user = f"URL: {url}\nTITLE: {page_title}\n\nPAGE TEXT:\n{truncate(text, settings.openai_max_input_chars)}"
        companies = self._parse(LISTING_SYSTEM, user, ListedCompanies).companies
        low = text.lower()
        for c in companies:  # enforce: contact details must be printed verbatim on the page
            c.emails = [e.strip() for e in c.emails if e and e.strip().lower() in low]
            digits = re.sub(r"\D", "", text)
            c.phones = [p.strip() for p in c.phones
                        if len(re.sub(r"\D", "", p or "")) >= 6 and re.sub(r"\D", "", p)[-8:] in digits]
            if c.website:
                host = re.sub(r"^https?://(www\.)?", "", c.website.strip().lower()).split("/")[0]
                if not host or host not in low:
                    c.website = None
        return companies

    def rank_companies(self, lines: list[str]) -> list[RankedCompany]:
        return self._parse(RANK_SYSTEM, "\n".join(lines), RankedCompanies).companies

    def write_opening(self, *, facts: dict, knowledge: str, contact: dict) -> str:
        user = (f"PROJECT_FACTS:\n{_fmt(facts)}\n\nCONTACT:\n{_fmt(contact)}\n\n"
                f"SENDER_KNOWLEDGE:\n{truncate(knowledge, 6000)}")
        return self._parse(OPENING_SYSTEM, user, Opening, temperature=0.3).text.strip()

    def write_email(self, *, facts: dict, sender: dict, contact: dict, followup_step: int = 0,
                    original_subject: str | None = None) -> GeneratedEmail:
        system = FOLLOWUP_SYSTEM.format(step=followup_step) if followup_step else EMAIL_SYSTEM
        user = (
            f"PROJECT_FACTS:\n{_fmt(facts)}\n\nCONTACT:\n{_fmt(contact)}\n\nSENDER:\n{_fmt(sender)}"
            + (f"\n\nORIGINAL_SUBJECT: {original_subject}" if original_subject else "")
        )
        return self._parse(system, user, GeneratedEmail, temperature=0.4)

    def classify_reply(self, subject: str, body: str) -> ReplyClassification:
        return self._parse(REPLY_SYSTEM, f"SUBJECT: {subject}\n\nBODY:\n{truncate(body, 4000)}", ReplyClassification)


def _fmt(d: dict) -> str:
    lines = []
    for k, v in d.items():
        if v in (None, "", []):
            continue
        if isinstance(v, list):
            v = "; ".join(str(x) for x in v)
        lines.append(f"- {k}: {v}")
    return "\n".join(lines) or "- (none)"


def record_usage(kind: str, usage) -> None:
    """Log tokens + cost of one call and add it to per-day totals in Redis (ai:usage:YYYY-MM-DD)."""
    if usage is None:
        return
    prompt = usage.prompt_tokens or 0
    completion = usage.completion_tokens or 0
    details = getattr(usage, "prompt_tokens_details", None)
    cached = (getattr(details, "cached_tokens", 0) or 0) if details else 0
    usd = (
        (prompt - cached) * settings.openai_input_usd_per_m
        + cached * settings.openai_cached_input_usd_per_m
        + completion * settings.openai_output_usd_per_m
    ) / 1_000_000
    log.info("AI usage %s: in=%d (cached %d) out=%d cost=$%.6f", kind, prompt, cached, completion, usd)
    try:
        from app.services.redis_client import get_redis

        key = f"ai:usage:{date.today().isoformat()}"
        pipe = get_redis().pipeline()
        pipe.hincrby(key, "calls", 1)
        pipe.hincrby(key, f"calls:{kind}", 1)
        pipe.hincrby(key, "input_tokens", prompt)
        pipe.hincrby(key, "output_tokens", completion)
        pipe.hincrbyfloat(key, "usd", usd)
        pipe.hincrbyfloat(key, f"usd:{kind}", usd)
        pipe.expire(key, 60 * 60 * 24 * 120)
        pipe.execute()
    except Exception:  # noqa: BLE001 — usage accounting must never break the pipeline
        log.debug("Could not record AI usage in Redis", exc_info=True)


def usage_summary(days: int = 30) -> dict:
    """Per-day AI usage for the last `days` days, newest first, plus totals."""
    from datetime import timedelta

    from app.services.redis_client import get_redis

    rows, total_usd, total_calls = [], 0.0, 0
    try:
        r = get_redis()
        for i in range(days):
            d = (date.today() - timedelta(days=i)).isoformat()
            h = r.hgetall(f"ai:usage:{d}")
            if not h:
                continue
            usd = float(h.get("usd", 0))
            calls = int(h.get("calls", 0))
            by_kind = {k.split(":", 1)[1]: round(float(v), 6) for k, v in h.items() if k.startswith("usd:")}
            rows.append({"date": d, "calls": calls, "input_tokens": int(h.get("input_tokens", 0)),
                         "output_tokens": int(h.get("output_tokens", 0)), "usd": round(usd, 6),
                         "inr": round(usd * settings.usd_to_inr, 2), "usd_by_kind": by_kind})
            total_usd += usd
            total_calls += calls
    except Exception:  # noqa: BLE001
        pass
    return {"days": rows, "total_calls": total_calls, "total_usd": round(total_usd, 4),
            "total_inr": round(total_usd * settings.usd_to_inr, 2), "model": settings.openai_model}


_NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")


def unsupported_numbers(text: str, *allowed_sources: str) -> list[str]:
    """Numbers in `text` that do not appear in any allowed source — a hallucination guard for emails."""
    pool = " ".join(allowed_sources).replace(",", "")
    bad = []
    for n in _NUM_RE.findall(text):
        plain = n.replace(",", "").rstrip(".")
        if len(plain) == 1:  # tiny numbers ("2 minutes", "1 call") are harmless
            continue
        if plain not in pool:
            bad.append(n)
    return bad


_ai: AIService | None = None


def get_ai() -> AIService:
    global _ai
    if _ai is None:
        _ai = AIService()
    return _ai
