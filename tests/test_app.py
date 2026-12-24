import json
import sqlite3

import pytest
from flask import template_rendered

import app as dashboard
import scraper


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    scraper.initialize_db(bootstrap=False)
    monkeypatch.setattr(dashboard, "initialize_db", lambda: None)
    monkeypatch.setattr(dashboard, "read_data_provenance", lambda: None)
    dashboard.app.config.update(TESTING=True)
    return dashboard.app.test_client()


@pytest.mark.parametrize(
    ("raw_name", "expected"),
    [
        ("Canadian Experience Class (Version 2)", ("Canadian Experience Class", "Version 2")),
        ("STEM occupations, 2026-Version 3", ("STEM occupations", "Version 3")),
        ("French-Language proficiency 2026-Version 2", ("French-Language proficiency", "Version 2")),
        ("Provincial Nominee Program", ("Provincial Nominee Program", None)),
        (None, (None, None)),
    ],
)
def test_split_program_version(raw_name, expected):
    assert dashboard.split_program_version(raw_name) == expected


@pytest.fixture
def render_page(client):
    """Store draws, open a page, and return the data its template received."""

    def render(path, draws):
        for number, (draw_date, name, invitations, cut_off) in enumerate(draws, start=1):
            scraper.insert_draw_data({
                "drawNumber": str(number),
                "drawDate": draw_date,
                "drawName": name,
                "drawSize": str(invitations),
                "drawCRS": str(cut_off),
            })
        contexts = []

        def remember(_sender, context, **_extra):
            contexts.append(context)

        with template_rendered.connected_to(remember, dashboard.app):
            assert client.get(path).status_code == 200
        return contexts[0]

    return render


SPELLINGS = [
    ("2023-07-07", "French language proficiency (Version 1)", 2300, 439),
    ("2024-11-20", "Healthcare occupations (Version 1)", 3000, 463),
    ("2025-05-02", "Healthcare and social services occupations (Version 2)", 500, 510),
    ("2025-09-18", "Trade occupations (Version 2)", 1250, 505),
    ("2026-02-06", "French-Language proficiency 2026-Version 2", 8500, 400),
    ("2026-02-20", "Healthcare and Social Services Occupations, 2026-Version 3", 4000, 467),
    ("2026-04-02", "Trades Occupations, 2026-Version 3", 1000, 477),
]


def test_summary_counts_every_spelling_of_a_program_together(render_page):
    context = render_page("/summary", SPELLINGS)

    assert context["program_data"]["2026"] == {
        "French language proficiency": 1,
        "Healthcare and social services occupations": 1,
        "Trade occupations": 1,
    }
    assert context["program_invite_data"]["2025"] == {
        "Healthcare and social services occupations": 500,
        "Trade occupations": 1250,
    }


def test_score_changes_and_my_score_keep_a_program_on_one_line(render_page):
    programs = {
        program["name"]: [version for version in program["versions"] if version]
        for program in render_page("/score-changes", SPELLINGS)["score_data"]["programs"]
    }
    assert programs == {
        "French language proficiency": ["Version 1", "Version 2"],
        "Healthcare and social services occupations": ["Version 1", "Version 2", "Version 3"],
        "Trade occupations": ["Version 2", "Version 3"],
    }

    context = render_page("/my-score?score=470&program=Trade%20occupations", SPELLINGS)
    assert context["program_options"] == sorted(programs)
    assert context["chart_data"]["cutoffs"] == [505, 477]


def test_rolling_average_stays_within_one_program(render_page):
    draws = [
        (f"2026-01-{day:02}", name, 100, cut_off)
        for day, (name, cut_off) in enumerate(
            [("Provincial Nominee Program", 750), ("Canadian Experience Class", 510)] * 3
            + [("Canadian Experience Class", 500)] * 3,
            start=1,
        )
    ]
    context = render_page("/summary", draws)
    averages = {
        program: [point["rolling_avg"] for point in context["cutoff_series"] if point["program"] == program]
        for program in context["cutoff_programs"]
    }

    assert averages["Provincial Nominee Program"] == [750, 750, 750]
    assert averages["Canadian Experience Class"] == [510, 510, 510, 507.5, 506, 504]
    assert context["default_program"] == "Canadian Experience Class"


def test_every_program_in_the_official_snapshot_has_one_name():
    rounds = json.loads(scraper.BUNDLED_SNAPSHOT_PATH.read_text(encoding="utf-8"))["rounds"]
    with sqlite3.connect(":memory:") as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("CREATE TABLE express_entry (draw_name TEXT, draw_date DATE)")
        connection.executemany(
            "INSERT INTO express_entry VALUES (?, ?)",
            [(draw["drawName"], draw["drawDate"]) for draw in rounds],
        )
        names = {name for name, _version in dashboard.load_programs(connection).values()}

    assert not [name for name in names if "Version" in name]
    assert len({dashboard.program_key(name) for name in names}) == len(names) == 15


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-07-09", "2026-07-09"),
        ("2026-07-09T15:30:00Z", "2026-07-09"),
        ("not-a-date", None),
        (None, None),
    ],
)
def test_parse_iso_date(value, expected):
    parsed = dashboard.parse_iso_date(value)
    assert (parsed.isoformat() if parsed else None) == expected


@pytest.mark.parametrize("path", ["/", "/summary", "/score-changes", "/my-score"])
def test_dashboard_routes_render_with_an_empty_database(client, path):
    response = client.get(path)
    assert response.status_code == 200
    assert b"Informational data only" in response.data


def test_home_initializes_schema_on_clean_checkout(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    dashboard.app.config.update(TESTING=True)

    response = dashboard.app.test_client().get("/")

    assert response.status_code == 200
    assert (tmp_path / "data" / "express_entry.db").is_file()
    assert b"Historical data through 2026-07-09" in response.data
    assert b"426 official IRCC draw records" in response.data
    assert b"Express Entry: Rounds of invitations" in response.data
    assert b"ee_rounds_123_en.json" in response.data
    assert b"not affiliated with or endorsed by the Government of Canada" in response.data
    with sqlite3.connect(tmp_path / "data" / "express_entry.db") as connection:
        assert connection.execute("SELECT COUNT(*) FROM express_entry").fetchone()[0] == 426
        assert connection.execute(
            "SELECT origin, as_of_date, row_count FROM data_provenance"
        ).fetchone() == ("bundled_ircc_snapshot", "2026-07-09", 426)


def test_admin_update_requires_configured_token(client, monkeypatch):
    monkeypatch.delenv("ADMIN_UPDATE_TOKEN", raising=False)
    response = client.post("/admin/update")
    assert response.status_code == 503
    assert response.get_json() == {"error": "Update token not configured"}


def test_admin_update_rejects_wrong_token(client, monkeypatch):
    monkeypatch.setenv("ADMIN_UPDATE_TOKEN", "expected")
    response = client.post("/admin/update", headers={"X-Admin-Token": "wrong"})
    assert response.status_code == 403
    assert response.get_json() == {"error": "Unauthorized"}


@pytest.mark.parametrize(
    ("path", "form"),
    [
        ("/admin/update?token=expected", None),
        ("/admin/update", {"token": "expected"}),
    ],
)
def test_admin_update_does_not_accept_token_in_url_or_form(client, monkeypatch, path, form):
    monkeypatch.setenv("ADMIN_UPDATE_TOKEN", "expected")

    response = client.post(path, data=form)

    assert response.status_code == 403
    assert response.get_json() == {"error": "Unauthorized"}


def test_admin_update_returns_fetch_summary(client, monkeypatch):
    monkeypatch.setenv("ADMIN_UPDATE_TOKEN", "expected")
    monkeypatch.setattr(
        dashboard,
        "fetch_and_store_rounds",
        lambda: {"json_url": "https://example.test/rounds.json", "total_rounds": 2, "stored": 2},
    )

    response = client.post("/admin/update", headers={"X-Admin-Token": "expected"})

    assert response.status_code == 200
    assert response.get_json() == {
        "status": "ok",
        "json_url": "https://example.test/rounds.json",
        "total_rounds": 2,
        "stored": 2,
    }


def test_admin_update_returns_generic_error_when_atomic_refresh_fails(client, monkeypatch):
    monkeypatch.setenv("ADMIN_UPDATE_TOKEN", "expected")

    def fail_refresh():
        raise RuntimeError("sensitive persistence detail")

    monkeypatch.setattr(dashboard, "fetch_and_store_rounds", fail_refresh)

    response = client.post("/admin/update", headers={"X-Admin-Token": "expected"})

    assert response.status_code == 500
    assert response.get_json() == {"error": "Data refresh failed"}
    assert b"sensitive persistence detail" not in response.data
