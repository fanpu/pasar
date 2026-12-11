import json

from pasar import spend

PAYLOAD = {"month": "2026-01", "fetched_at": "2026-01-15T12:00:00Z", "accounts": [
    {"name": "alpha", "workspace": "ws-a", "metered": 14.0, "billed": 1.5, "credits_used": 12.5,
     "credits_spend_limit": 30.0},
    {"name": "alpha-2", "workspace": "ws-a", "metered": 14.0, "billed": 1.5, "credits_used": 12.5,
     "credits_spend_limit": 30.0},
    {"name": "beta", "workspace": "ws-b", "error": "detail"},
]}
AS_OF = 1768478400.0


def test_spend_counts_a_workspace_once_and_marks_an_old_or_broken_file_stale(tmp_path, monkeypatch):
    path = tmp_path / "usage.json"
    path.write_text(json.dumps(PAYLOAD))
    monkeypatch.setenv("PASAR_SPEND_FILE", str(path))
    now = [AS_OF + 60]
    reader = spend.Spend(clock=lambda: now[0])
    view = reader.view()
    assert view["status"] == "fresh" and view["month"] == "2026-01" and view["as_of"] == AS_OF
    assert view["accounts"] == [
        {"name": "alpha", "aliases": ["alpha-2"], "error": False, "metered": 14.0, "billed": 1.5,
         "credits_used": 12.5, "credits_spend_limit": 30.0},
        {"name": "beta", "aliases": [], "error": True, "metered": None, "billed": None,
         "credits_used": None, "credits_spend_limit": None},
    ]
    path.write_text("{broken")
    assert reader.view()["status"] == "stale"
    path.write_text(json.dumps(PAYLOAD))
    now[0] = AS_OF + spend.STALE_AFTER_S + 1
    assert reader.view()["status"] == "stale"
