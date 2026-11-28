"""Render an outreach email's plain text as a branded, email-client-safe HTML part.

The plain text stays the source of truth (dashboard edits apply to both parts). Structure is inferred:
- blank-line separated blocks; a block of "•"/"-" lines is a list ("Title: description" → bold title)
- a short single line ending in ":" or "?" is a section heading
- "Company Profile: <url>" becomes a button
- "Warm regards," (or similar) starts the signature; a line "--" starts the footer
Only tables + inline styles are used so Gmail / Outlook render it consistently.
"""

import html
import re

from app.config import settings

_SIGNOFF = re.compile(r"^(warm regards|best regards|kind regards|regards|sincerely|thanks|thank you),?$", re.I)
_BULLET = re.compile(r"^\s*[•\-\*]\s+")
_LINK_LINE = re.compile(r"^(?:our\s+)?(company\s+profile|website):\s*(https?://\S+)\s*$", re.I)
_BUTTON_LABELS = {"company profile": "View Company Profile &rarr;", "website": "Visit Website &rarr;"}
_URL = re.compile(r"https?://[^\s<]+")
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_PHONE = re.compile(r"\+?\d[\d\- ]{8,}\d")

FONT = "font-family:Segoe UI,Helvetica,Arial,sans-serif;"
TEXT = "#2b2f3a"
MUTED = "#6b7280"


def _inline(text: str, color: str | None = None) -> str:
    """Escape, then link URLs, emails and phone numbers."""
    link = f"color:{color or settings.email_accent_color};text-decoration:none;"
    out = html.escape(text)
    out = _URL.sub(lambda m: f'<a href="{m.group(0)}" style="{link}">{m.group(0)}</a>', out)
    out = _EMAIL.sub(lambda m: m.group(0) if "href=" in out[max(0, m.start() - 60):m.start()]
                     else f'<a href="mailto:{m.group(0)}" style="{link}">{m.group(0)}</a>', out)
    out = _PHONE.sub(lambda m: f'<a href="tel:{re.sub(r"[^0-9+]", "", m.group(0))}" style="{link}">{m.group(0)}</a>',
                     out)
    return out


def _para(text: str) -> str:
    body = "<br>".join(_inline(line) for line in text.splitlines())
    return f'<p style="margin:0 0 16px;{FONT}font-size:15px;line-height:1.65;color:{TEXT};">{body}</p>'


def _heading(text: str) -> str:
    return (f'<p style="margin:24px 0 12px;{FONT}font-size:13px;font-weight:700;letter-spacing:1.2px;'
            f'text-transform:uppercase;color:{settings.email_brand_color};border-left:4px solid '
            f'{settings.email_accent_color};padding-left:10px;">{html.escape(text.rstrip(":"))}</p>')


def _list(lines: list[str]) -> str:
    rows = []
    for raw in lines:
        item = _BULLET.sub("", raw).strip()
        title, sep, desc = item.partition(":")
        if sep and len(title) <= 45 and desc.strip():
            content = (f'<span style="font-weight:700;color:{settings.email_brand_color};">{html.escape(title)}</span>'
                       f'<br><span style="color:{TEXT};">{_inline(desc.strip())}</span>')
        else:
            content = f'<span style="color:{TEXT};">{_inline(item)}</span>'
        rows.append(
            f'<tr><td valign="top" style="padding:10px 12px 10px 14px;width:10px;">'
            f'<div style="width:8px;height:8px;margin-top:6px;background:{settings.email_accent_color};'
            f'border-radius:2px;"></div></td>'
            f'<td style="padding:10px 14px 10px 0;{FONT}font-size:14px;line-height:1.55;">{content}</td></tr>'
        )
    sep = '<tr><td colspan="2" style="border-top:1px solid #e8eaf3;font-size:0;line-height:0;">&nbsp;</td></tr>'
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f6f7fb;'
            f'border-radius:8px;margin:0 0 8px;">{sep.join(rows)}</table>')


def _buttons(links: list[tuple[str, str]]) -> str:
    """First link is a filled button, the rest are outlined — side by side."""
    accent = settings.email_accent_color
    cells = []
    for i, (kind, url) in enumerate(links):
        label = _BUTTON_LABELS.get(re.sub(r"\s+", " ", kind.lower()), "Open &rarr;")
        if i == 0:
            style_td, color = f"background:{accent};border:2px solid {accent};", "#ffffff"
        else:
            style_td, color = f"background:#ffffff;border:2px solid {accent};", accent
        cells.append(
            f'<td style="{style_td}border-radius:6px;"><a href="{html.escape(url)}" style="display:inline-block;'
            f'padding:11px 22px;{FONT}font-size:14px;font-weight:700;color:{color};text-decoration:none;">'
            f'{label}</a></td>'
        )
    gap = '<td style="width:12px;font-size:0;">&nbsp;</td>'
    return (f'<table role="presentation" cellpadding="0" cellspacing="0" style="margin:22px 0 18px;"><tr>'
            f'{gap.join(cells)}</tr></table>')


def _signature(lines: list[str]) -> str:
    lines = [ln for ln in lines if ln.strip()]
    if not lines:
        return ""
    closing, rest = lines[0], lines[1:]
    parts = [f'<p style="margin:0 0 6px;{FONT}font-size:15px;color:{TEXT};">{html.escape(closing)}</p>']
    if rest:
        parts.append(f'<p style="margin:0 0 2px;{FONT}font-size:16px;font-weight:700;'
                     f'color:{settings.email_brand_color};">{html.escape(rest[0])}</p>')
        for ln in rest[1:]:
            parts.append(f'<p style="margin:0 0 2px;{FONT}font-size:13px;line-height:1.6;color:{MUTED};">'
                         f'{_inline(ln)}</p>')
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-top:22px;'
            f'border-top:2px solid {settings.email_accent_color};"><tr><td style="padding-top:16px;">'
            f'{"".join(parts)}</td></tr></table>')


def _header(logo_src: str | None) -> str:
    name = settings.sender_company or settings.sender_name or ""
    bg = settings.email_header_bg or settings.email_brand_color
    tagline = (f'<div style="{FONT}font-size:12px;letter-spacing:0.6px;color:#b8c4d6;margin-top:8px;">'
               f'{html.escape(settings.email_tagline)}</div>' if settings.email_tagline else "")
    title = (f'<div style="{FONT}font-size:22px;font-weight:800;letter-spacing:2px;color:#ffffff;">'
             f'{html.escape(name.upper())}</div>'
             f'<div style="width:48px;height:3px;background:{settings.email_accent_color};margin-top:8px;"></div>'
             f'{tagline}')
    if logo_src:
        logo = (f'<img src="{html.escape(logo_src)}" alt="{html.escape(name)} logo" width="62" height="80" '
                'style="display:block;border:0;outline:none;">')
        inner = (f'<table role="presentation" cellpadding="0" cellspacing="0"><tr>'
                 f'<td valign="middle" style="padding-right:18px;">{logo}</td>'
                 f'<td valign="middle">{title}</td></tr></table>')
    else:
        inner = title
    return f'<tr><td style="background:{bg};padding:22px 32px;">{inner}</td></tr>'


def render_html(text: str, logo_src: str | None = None) -> str:
    """logo_src: "cid:…" for an embedded logo, else falls back to EMAIL_LOGO_URL (or no logo)."""
    logo_src = logo_src or settings.email_logo_url or None
    main, _, footer = text.partition("\n--\n")
    lines = main.strip().splitlines()
    sig_at = next((i for i, ln in enumerate(lines) if _SIGNOFF.match(ln.strip())), len(lines))
    body_lines, sig_lines = lines[:sig_at], lines[sig_at:]

    blocks, buf = [], []
    for ln in body_lines + [""]:
        if ln.strip():
            buf.append(ln.rstrip())
        elif buf:
            blocks.append(buf)
            buf = []

    parts = []
    for block in blocks:
        if all(_BULLET.match(ln) for ln in block):
            parts.append(_list(block))
        elif all(_LINK_LINE.match(ln.strip()) for ln in block):
            parts.append(_buttons([_LINK_LINE.match(ln.strip()).groups() for ln in block]))
        elif len(block) == 1 and len(block[0]) <= 60 and block[0].rstrip().endswith((":", "?")) \
                and not block[0].lower().startswith(("dear", "hi", "hello")):
            parts.append(_heading(block[0].strip()))
        else:
            parts.append(_para("\n".join(block)))

    footer_html = ""
    if footer.strip():
        footer_html = (f'<tr><td style="padding:18px 32px;background:#f6f7fb;{FONT}font-size:11px;line-height:1.6;'
                       f'color:{MUTED};text-align:center;">{"<br>".join(_inline(ln, MUTED) for ln in footer.strip().splitlines())}'
                       '</td></tr>')

    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        '<body style="margin:0;padding:0;background:#eef0f7;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#eef0f7;">'
        '<tr><td align="center" style="padding:24px 12px;">'
        '<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%;'
        'background:#ffffff;border-radius:10px;overflow:hidden;box-shadow:0 2px 10px rgba(31,43,123,0.08);">'
        f'{_header(logo_src)}'
        f'<tr><td style="padding:28px 32px 26px;">{"".join(parts)}{_signature(sig_lines)}</td></tr>'
        f'{footer_html}'
        '</table></td></tr></table></body></html>'
    )
