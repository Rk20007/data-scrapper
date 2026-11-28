from app.services.email_html import render_html

TEXT = """Dear Purchase Team,

I read that Delta will build a warehouse at Bawal.

Our Core Capabilities:

• Turnkey Warehouses: End-to-end development.
• Heavy-Duty Roads: B.T. and C.C. roads.

Our Company Profile: https://acme.example/profile.pdf
Our Website: https://acme.example

Warm regards,
Rahis Khan
Managing Director | Acme Infra
📞 +91-7056358738 | ✉️ info@acme.example

--
Acme Infra, Plot 1, Bhiwadi <script>"""


def test_render_html_structure_and_escaping():
    out = render_html(TEXT)
    assert "Turnkey Warehouses</span>" in out and "End-to-end development." in out  # list item → bold title
    assert ">Our Core Capabilities</p>" in out  # heading, trailing colon removed
    assert 'href="https://acme.example/profile.pdf"' in out and "View Company Profile" in out  # button
    assert 'href="https://acme.example"' in out and "Visit Website" in out  # second button
    assert 'href="mailto:info@acme.example"' in out and 'href="tel:+917056358738"' in out
    assert ">Rahis Khan</p>" in out  # signature name
    assert "<script>" not in out and "&lt;script&gt;" in out  # footer text is escaped


def test_build_mime_embeds_logo_inline(db, monkeypatch, tmp_path):
    from app.config import settings
    from app.models import EmailMessage
    from app.services.outreach import build_mime

    logo = tmp_path / "logo.png"
    logo.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    monkeypatch.setattr(settings, "email_logo_file", str(logo))
    m = build_mime(EmailMessage(to_email="a@b.example", subject="Hi", body_text=TEXT, message_id="<x@y>"))
    plain, related = m.get_payload()
    assert plain.get_content_type() == "text/plain" and related.get_content_type() == "multipart/related"
    html_part, img = related.get_payload()
    cid = img["Content-ID"].strip("<>")
    assert f'src="cid:{cid}"' in html_part.get_content()
    assert img.get_content_type() == "image/png" and img.get_payload(decode=True).startswith(b"\x89PNG")
