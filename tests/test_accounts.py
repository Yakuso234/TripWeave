from fastapi.testclient import TestClient

import tripweave.app as application
from tripweave.app import create_app
from tripweave.storage import Store

REQUIREMENTS = {"date": "2026-12-02", "city": "苏州"}
PASSWORD = "fixture-password-only"


def test_trip_owner_isolation_and_session_survives_restart(tmp_path):
    path = str(tmp_path / "owners.sqlite3")
    app = create_app(path, require_accounts=True)
    with TestClient(app) as alice, TestClient(app) as bob:
        assert alice.get("/api/trips").status_code == 401
        assert (
            alice.post(
                "/api/account/register", json={"username": "Alice", "password": PASSWORD}
            ).status_code
            == 200
        )
        created = alice.post("/api/trips", json=REQUIREMENTS)
        assert created.status_code == 200, created.json()
        trip = created.json()
        base = f"/api/trips/{trip['id']}"
        assert alice.get(base + "/history").status_code == 200
        cookie = alice.cookies.get("tripweave_session")
        assert (
            bob.post(
                "/api/account/register", json={"username": "bob", "password": PASSWORD}
            ).status_code
            == 200
        )
        assert bob.get("/api/trips").json() == []
        for url in (base, base + "/history", base + "/planning-runs", base + "/attractions/1"):
            assert bob.get(url).status_code == 404
        assert bob.post(base + "/plan", json={}).status_code == 404
        assert bob.put(base + "/requirements", json={}).status_code == 404

    with TestClient(create_app(path, require_accounts=True)) as alice:
        alice.cookies.set("tripweave_session", cookie)
        assert alice.get("/api/trips").json()[0]["id"] == trip["id"]
        assert alice.post("/api/account/logout").status_code == 200
        alice.cookies.set("tripweave_session", cookie)
        assert alice.get(base).status_code == 401
        assert (
            alice.post(
                "/api/account/login", json={"username": "ALICE", "password": PASSWORD}
            ).status_code
            == 200
        )
        assert alice.get(base).json()["id"] == trip["id"]


def test_legacy_ownership_migration_keeps_plan_archives_and_resumes(tmp_path, monkeypatch):
    path = str(tmp_path / "legacy.sqlite3")
    archive = [
        {
            "kind": "search",
            "place_id": "p0",
            "day": 1,
            "date": "2026-12-02",
            "sources": [
                {
                    "id": 1,
                    "title": "测试来源",
                    "url": "https://museum.example/holiday",
                    "paragraphs": [],
                }
            ],
        }
    ]
    store = Store(path)
    store.initialize()
    trip = store.create_trip(REQUIREMENTS)
    draft = {
        "summary": "fixture",
        "hotel_id": None,
        "stops": [
            {
                "day": 1,
                "place_id": "p0",
                "kind": "activity",
                "start_time": "09:00",
                "end_time": "10:00",
                "reason": "fixture",
            }
        ],
    }
    saved = {
        "id": "fixture-candidate",
        "trip_id": trip["id"],
        "created_at": "2026-12-01",
        "base_version": 0,
        "requirements_revision": 1,
        "status": "incomplete",
        "outcome": "needs_information",
        "draft": draft,
        "research_sources": archive,
    }
    store.add_candidate(saved)
    store.dispose()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture-deepseek")
    monkeypatch.setenv("AMAP_API_KEY", "fixture-amap")
    resumed = []

    async def run_plan(*args, **kwargs):
        resumed.append(kwargs["continuation"])
        return {
            "status": "incomplete",
            "outcome": "needs_information",
            "draft": draft,
            "research_sources": kwargs["continuation"].research_sources,
        }

    monkeypatch.setattr(application, "run_plan", run_plan)
    app = create_app(path, require_accounts=True)
    with TestClient(app) as client:
        account = client.post(
            "/api/account/register", json={"username": "owner", "password": PASSWORD}
        ).json()["account"]
        base = f"/api/trips/{trip['id']}"
        assert client.get(base).status_code == 404
        assert app.state.store.adopt_local_trips(account["id"]) == 1
    with TestClient(create_app(path, require_accounts=True)) as client:
        assert (
            client.post(
                "/api/account/login", json={"username": "owner", "password": PASSWORD}
            ).status_code
            == 200
        )
        assert client.get(base + "/history").json()["candidates"][0]["research_sources"] == archive
        result = client.post(
            base + "/plan",
            json={
                "source_plan_id": saved["id"],
                "expected_requirements_revision": 1,
                "resume_sources": True,
            },
        )
        assert result.status_code == 200, result.json()
        assert len(resumed) == 1 and resumed[0].research_sources == archive
        assert client.get(base + "/planning-runs").json()["runs"][0]["research_sources"] == archive
