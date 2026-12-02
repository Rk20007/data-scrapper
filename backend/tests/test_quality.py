from app.models import Company
from app.services import quality


def test_distinctive_words_keep_short_brands_and_drop_generic():
    assert quality.distinctive_words("KEI Industries Limited") == ["kei"]
    assert quality.distinctive_words("India Industries Pvt Ltd") == []


def test_candidates_only_good_uncontacted_with_a_way_to_reach(db, monkeypatch):
    from contextlib import contextmanager

    @contextmanager
    def scope():
        yield db

    monkeypatch.setattr(quality, "session_scope", scope)
    for name, q, tier, site in [("QMid", True, "mid", "https://a.in"), ("QLarge", True, "large", "https://b.in"),
                                ("QSmall", False, "small", "https://c.in"), ("QNoSite", True, "large", None)]:
        db.add(Company(name=name, normalized_name=name.lower(), is_quality=q, size_tier=tier, website=site))
    db.flush()
    names = [db.get(Company, r["company_id"]).name for r in quality.draft_candidates(1000)]
    assert [n for n in names if n.startswith("Q")] == ["QLarge", "QMid"]
