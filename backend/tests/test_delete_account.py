"""Account deletion (Google Play policy): really deletes, in the app and on the web, and never touches other people's data."""
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import bcrypt
import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from mongomock_motor import AsyncMongoMockClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import platform_routes as pr  # noqa: E402

pytestmark = pytest.mark.asyncio
_hash = lambda p: bcrypt.hashpw(p.encode(), bcrypt.gensalt()).decode()
_verify = lambda p, h: bcrypt.checkpw(p.encode(), h.encode())
H = lambda tok: {"Authorization": f"Bearer {tok}"}
REC = {"recovery_question": "first_pet", "recovery_answer": "Rex"}
DAY = datetime.now(timezone.utc).strftime("%Y-%m-%d")


@pytest_asyncio.fixture
async def env():
    db = AsyncMongoMockClient()[f"t_{uuid.uuid4().hex[:8]}"]
    pr.init(db=db, send_email=None, hash_password=_hash, verify_password=_verify, jwt_secret="x" * 40, jwt_algorithm="HS256",
            now_utc=lambda: datetime.now(timezone.utc), today_str=lambda: DAY)
    app = FastAPI()
    app.include_router(pr.platform_router)
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
    yield db, c
    await c.aclose()


async def counts(db, **q):
    return {k: await getattr(db, k).count_documents(v) for k, v in q.items()}


async def test_individual_athlete_deletes_account_and_all_check_ins(env):
    db, c = env
    a = (await c.post("/api/v2/athlete/signup", json={"name": "Indy", "email": "i@x.com", "password": "secret1", **REC})).json()
    other = (await c.post("/api/v2/athlete/signup", json={"name": "Other", "email": "o@x.com", "password": "secret1", **REC})).json()
    for owner in (a["athlete"]["id"], other["athlete"]["id"]):
        await db.checkins_v2.insert_one({"id": str(uuid.uuid4()), "date": DAY, "context": "individual", "athlete_id": owner, "load": 100})
    r = await c.post("/api/v2/auth/delete-account", json={"role": "athlete", "email": "I@x.com", "password": "secret1"})
    assert r.status_code == 200 and r.json()["message"] == "Account deleted"
    assert await db.athletes.count_documents({"email": "i@x.com"}) == 0
    assert await db.checkins_v2.count_documents({"athlete_id": a["athlete"]["id"]}) == 0
    assert await db.checkins_v2.count_documents({"athlete_id": other["athlete"]["id"]}) == 1          # someone else's data untouched
    assert (await c.post("/api/v2/athlete/login", json={"email": "i@x.com", "password": "secret1"})).status_code == 401
    assert (await c.get("/api/v2/athlete/me", headers=H(a["token"]))).status_code == 401              # old session is dead too


async def test_wrong_password_or_wrong_role_deletes_nothing(env):
    db, c = env
    await c.post("/api/v2/athlete/signup", json={"name": "Indy", "email": "i@x.com", "password": "secret1", **REC})
    for body in ({"role": "athlete", "email": "i@x.com", "password": "nope"}, {"role": "admin", "email": "i@x.com", "password": "secret1"},
                 {"role": "athlete", "email": "ghost@x.com", "password": "secret1"}):
        assert (await c.post("/api/v2/auth/delete-account", json=body)).status_code == 401
    assert await db.athletes.count_documents({}) == 1


async def make_team(c, email="coach@x.com", name="FC"):
    return (await c.post("/api/v2/team/register", json={"team_name": name, "email": email, "password": "secret1", **REC})).json()


async def fill_team(db, c, reg, names=("Bobby", "Shaiza")):
    ids = {}
    for n in names:
        ids[n] = (await c.post("/api/v2/team/roster", json={"name": n}, headers=H(reg["token"]))).json()["id"]
        await db.checkins_v2.insert_one({"id": str(uuid.uuid4()), "date": DAY, "context": "team", "team_id": reg["team"]["id"], "team_player_id": ids[n], "load": 100})
        await db.gps_sessions.insert_one({"id": str(uuid.uuid4()), "team_id": reg["team"]["id"], "team_player_id": ids[n], "date": DAY, "distance_m": 8000})
        await db.player_notes.insert_one({"id": str(uuid.uuid4()), "team_id": reg["team"]["id"], "team_player_id": ids[n], "date": DAY, "note": "hamstring tight", "author": "coach@x.com"})
    return ids


async def test_coach_deleting_account_deletes_their_teams_and_every_trace_of_the_players(env):
    db, c = env
    mine, rival = await make_team(c), await make_team(c, "rival@x.com", "Rivals")
    await fill_team(db, c, mine)
    await fill_team(db, c, rival, ("Zed",))
    r = await c.post("/api/v2/auth/delete-account", json={"role": "admin", "email": "coach@x.com", "password": "secret1"})
    assert r.status_code == 200 and r.json()["teams_deleted"] == 1 and r.json()["teams_kept"] == 0
    tid = mine["team"]["id"]
    left = await counts(db, teams={"id": tid}, team_players={"team_id": tid}, checkins_v2={"team_id": tid}, gps_sessions={"team_id": tid}, player_notes={"team_id": tid}, admins={"email": "coach@x.com"})
    assert all(v == 0 for v in left.values()), left
    rid = rival["team"]["id"]
    kept = await counts(db, teams={"id": rid}, team_players={"team_id": rid}, checkins_v2={"team_id": rid}, gps_sessions={"team_id": rid}, player_notes={"team_id": rid})
    assert all(v >= 1 for v in kept.values()), kept                                                    # the other club is untouched


async def test_a_team_other_coaches_still_use_is_kept(env):
    db, c = env
    owner = await make_team(c)
    ids = await fill_team(db, c, owner)
    second = (await c.post("/api/v2/admin/signup", json={"email": "physio@x.com", "password": "secret1", **REC})).json()
    assert (await c.post("/api/v2/admin/link-team", json={"code": owner["team"]["admin_code"]}, headers=H(second["token"]))).status_code == 200
    r = await c.post("/api/v2/auth/delete-account", json={"role": "admin", "email": "coach@x.com", "password": "secret1"})
    assert r.json()["teams_deleted"] == 0 and r.json()["teams_kept"] == 1
    tid = owner["team"]["id"]
    team = await db.teams.find_one({"id": tid})
    physio = await db.admins.find_one({"email": "physio@x.com"})
    assert team["owner_admin_id"] == physio["id"]                                                      # ownership passed on
    assert await db.team_players.count_documents({"team_id": tid}) == 2                                # players' data stays for the remaining coach
    notes = await db.player_notes.find({"team_id": tid}).to_list(10)
    assert notes and all(n["author"] == "Former staff member" for n in notes)                           # the leaving coach's email is gone


async def test_removing_a_player_from_the_roster_now_removes_their_data(env):
    db, c = env
    reg = await make_team(c)
    ids = await fill_team(db, c, reg)
    tid = reg["team"]["id"]
    assert (await c.delete(f"/api/v2/team/roster/{ids['Bobby']}", headers=H(reg["token"]))).status_code == 200
    gone = await counts(db, team_players={"id": ids["Bobby"]}, checkins_v2={"team_player_id": ids["Bobby"]}, gps_sessions={"team_player_id": ids["Bobby"]}, player_notes={"team_player_id": ids["Bobby"]})
    assert all(v == 0 for v in gone.values()), gone
    assert await db.checkins_v2.count_documents({"team_player_id": ids["Shaiza"]}) == 1                # teammates untouched
