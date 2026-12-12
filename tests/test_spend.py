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


def test_project_daily_metered_spend_counts_workspaces_once_and_uses_utc_dates():
    account = {"name": "one", "workspace": "a", "project_daily": {
        "blue": {"2026-01-01": 1.25, "2026-01-03": 0.1},
        "red": {"2026-01-02": 0.4},
    }}
    view = spend.parse({
        "month": "2026-01", "fetched_at": "2026-01-04T01:00:00+08:00",
        "accounts": [
            account, {**account, "name": "alias"},
            {"name": "two", "project_daily": {"blue": {"2026-01-03": 0.2}}},
            {"name": "bad", "error": "private", "project_daily": account["project_daily"]},
        ],
    })
    assert view["projects"] == [
        {"name": "blue", "daily": [1.25, 0, 0.3]},
        {"name": "red", "daily": [0, 0.4, 0]},
    ]


def test_optional_project_data_does_not_break_account_spend_or_cross_months():
    assert spend.parse(PAYLOAD)["projects"] == []
    account = {**PAYLOAD["accounts"][0], "project_daily": {
        "bad": [], "empty": {"bad date": 4, "2024-02-01": True, "2024-02-02": "oops"},
        "blue": {"2024-01-31": 7, "2024-02-29": 5, "2024-03-01": 8},
    }}
    view = spend.parse({"month": "2024-02", "fetched_at": "2024-03-01T00:01:00Z",
                        "accounts": [account]})
    assert view["accounts"][0]["metered"] == 14
    assert view["projects"] == [{"name": "blue", "daily": [0] * 28 + [5]}]
