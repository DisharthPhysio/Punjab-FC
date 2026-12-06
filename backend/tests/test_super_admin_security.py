"""The hidden super admin must never be reachable with a password that is published in the (public) repo."""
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
OLD_EMAIL, OLD_PW = "disharthjain98@gmail.com", "Disharth10@"


@pytest_asyncio.fixture
async def env(monkeypatch):
    for k in ("SUPER_ADMIN_EMAIL", "SUPER_ADMIN_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    db = AsyncMongoMockClient()[f"t_{uuid.uuid4().hex[:8]}"]
    pr.init(db=db, send_email=None, hash_password=_hash, verify_password=_verify, jwt_secret="x" * 40, jwt_algorithm="HS256",
            now_utc=lambda: datetime.now(timezone.utc), today_str=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    app = FastAPI()
    app.include_router(pr.platform_router)
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
    yield db, c, monkeypatch
    await c.aclose()


async def login(c, email, pw):
    return await c.post("/api/v2/superadmin/login", json={"email": email, "password": pw})


async def test_production_scenario_old_account_with_published_password_is_removed_and_its_session_dies(env):
    db, c, _ = env
    # exactly what is in the live database today: seeded at first start with the then-default password
    await db.superadmins.insert_one({"id": "sa1", "email": OLD_EMAIL, "password_hash": _hash(OLD_PW), "created_at": "2026-09-20"})
    stolen = pr.make_token("sa1", "superadmin", days=7)                                      # a session someone already obtained
    assert (await c.get("/api/v2/superadmin/athletes", headers={"Authorization": f"Bearer {stolen}"})).status_code == 200   # the hole, before the fix

    await pr.ensure_indexes()                                                                # what every server start now does

    assert await db.superadmins.count_documents({}) == 0
    assert (await login(c, OLD_EMAIL, OLD_PW)).status_code == 401                            # the published password no longer works
    assert (await c.get("/api/v2/superadmin/athletes", headers={"Authorization": f"Bearer {stolen}"})).status_code == 401  # nor does the old session


async def test_with_no_env_vars_the_super_admin_is_disabled_not_defaulted(env):
    db, c, _ = env
    await pr.ensure_indexes()
    assert await db.superadmins.count_documents({}) == 0
    assert (await login(c, OLD_EMAIL, OLD_PW)).status_code == 401


async def test_env_vars_enable_it_with_the_password_you_choose(env):
    db, c, mp = env
    mp.setenv("SUPER_ADMIN_EMAIL", "Owner@Example.com"); mp.setenv("SUPER_ADMIN_PASSWORD", "a-long-private-passphrase")
    await pr.ensure_indexes()
    assert (await login(c, "owner@example.com", "a-long-private-passphrase")).status_code == 200
    assert (await login(c, OLD_EMAIL, OLD_PW)).status_code == 401
    # changing the env var later changes the password (env is the source of truth) without creating duplicates
    mp.setenv("SUPER_ADMIN_PASSWORD", "another-long-passphrase-2")
    await pr.ensure_indexes()
    assert (await login(c, "owner@example.com", "a-long-private-passphrase")).status_code == 401
    assert (await login(c, "owner@example.com", "another-long-passphrase-2")).status_code == 200
    assert await db.superadmins.count_documents({}) == 1


async def test_weak_or_published_passwords_are_refused_even_from_env(env):
    db, c, mp = env
    for bad in ("short", OLD_PW):
        mp.setenv("SUPER_ADMIN_EMAIL", "owner@example.com"); mp.setenv("SUPER_ADMIN_PASSWORD", bad)
        await pr.ensure_indexes()
        assert await db.superadmins.count_documents({}) == 0
        assert (await login(c, "owner@example.com", bad)).status_code == 401
