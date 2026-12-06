"""
Multi-tenant platform routes (Athlete / Team / Admin / Super Admin).

Kept separate from server.py's original single-team coach routes so that
code path is left untouched. server.py calls init(...) once at import time
to hand over its already-built db handle, email sender, password helpers,
JWT secret, and day/time helpers, then mounts `platform_router`.

Auth model (v2, simplified — no email verification step anywhere):
  - An individual Athlete has their own email/password account (JWT type="athlete").
    Signup logs them in immediately — no confirmation code.
  - A Team athlete needs NO account at all: enter the team's 6-digit athlete
    code, pick your name off the roster once, and a long-lived token
    (JWT type="team_athlete", carrying team_id + a per-claim secret) is issued
    and stored on that device. No email, no password.
  - A Team is created by an Admin (email/password, JWT type="admin"), also
    logged in immediately on signup. A *different* person who needs access to
    an existing team (e.g. a physio) creates their own admin account (also no
    verification) and links it to that team with the team's 6-digit admin code.
  - A hidden Super Admin (fixed, seeded credentials) can list and remove any
    athlete/admin account, or reset a team athlete's claim on their roster
    slot — the moderation safety net now that signup has no verification gate.

Password reset works WITHOUT email: every athlete/admin account picks a personal
recovery question + answer at signup (existing accounts are asked once after their
next login). Forgot-password = email + the question you chose + your answer.
Only a salted hash of the (normalised) answer is stored.
"""
import hashlib
import logging
import os
import re
import secrets
import statistics
import unicodedata
import uuid
from urllib.parse import quote as urlquote
from datetime import datetime, timedelta, timezone
from typing import List, Literal, Optional

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from pymongo.errors import DuplicateKeyError

import export_utils
import insights as insights_engine
import metrics as metrics_engine
import reports
import gps_import

logger = logging.getLogger(__name__)

platform_router = APIRouter(prefix="/api/v2")

# ---- wired in by server.py via init(), before the app starts serving ----
_db = None
_send_email = None
_hash_password = None
_verify_password = None
_JWT_SECRET = None
_JWT_ALGORITHM = "HS256"
_now_utc = None
_today_str = None

CODE_TTL_MINUTES = 15
# Individual athletes stay logged in (a fresh token is issued on every visit), so check-in is one tap.
ATHLETE_TOKEN_DAYS = 365
# Max team-athlete logins (code + pick-your-name) per team per day. Individual athletes are NOT limited.
TEAM_DAILY_LOGIN_LIMIT = int(os.environ.get("TEAM_DAILY_LOGIN_LIMIT", "150"))
# One account may own several teams; this just keeps the lists the app loads (to_list(50)) complete.
MAX_TEAMS_PER_ADMIN = 50
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# SECURITY: this repository is public, so the super admin's credentials must NEVER live in code. They come only from the
# SUPER_ADMIN_EMAIL / SUPER_ADMIN_PASSWORD environment variables. This old default was published in earlier versions;
# it is kept ONLY so startup can find and delete any account still using it (see _sync_super_admin).
_PUBLISHED_OLD_SUPER_ADMIN_PASSWORD = "Disharth10@"
SUPER_ADMIN_MIN_PASSWORD_LEN = 10


def init(db, send_email, hash_password, verify_password, jwt_secret, jwt_algorithm, now_utc, today_str):
    global _db, _send_email, _hash_password, _verify_password, _JWT_SECRET, _JWT_ALGORITHM, _now_utc, _today_str
    _db = db
    _send_email = send_email
    _hash_password = hash_password
    _verify_password = verify_password
    _JWT_SECRET = jwt_secret
    _JWT_ALGORITHM = jwt_algorithm
    _now_utc = now_utc
    _today_str = today_str


CHECKIN_UNIQUE_KEYS = ("athlete_id", "team_player_id", "context", "date")


async def _drop_stale_checkin_indexes():
    """Self-heal old databases. create_index() never removes an index that an earlier version of
    the app created, so a leftover UNIQUE index such as (athlete_id, context, date) survives every
    deploy. Team check-ins have no athlete_id (it is null), so with that old index the SECOND
    player of a team to check in on a given day collides with the first and gets rejected.
    The only unique index this collection should have is the one created below."""
    try:
        info = await _db.checkins_v2.index_information()
    except Exception as e:  # collection does not exist yet
        logger.info("checkins_v2 index check skipped: %s", e)
        return
    for name, spec in info.items():
        if name == "_id_" or not spec.get("unique"):
            continue
        keys = tuple(k for k, _ in spec.get("key", []))
        if keys != CHECKIN_UNIQUE_KEYS:
            logger.warning("Dropping stale unique index %r %s on checkins_v2", name, list(keys))
            await _db.checkins_v2.drop_index(name)


async def ensure_indexes():
    """Called once from server.py's startup event."""
    await _drop_stale_checkin_indexes()
    await _db.athletes.create_index("email", unique=True)
    await _db.admins.create_index("email", unique=True)
    await _db.superadmins.create_index("email", unique=True)
    await _db.teams.create_index("athlete_code", unique=True)
    await _db.teams.create_index("admin_code", unique=True)
    await _db.team_players.create_index([("team_id", 1)])
    await _db.checkins_v2.create_index(
        [("athlete_id", 1), ("team_player_id", 1), ("context", 1), ("date", 1)], unique=True
    )
    await _db.team_logins.create_index("expire_at", expireAfterSeconds=0)   # daily login counters clean themselves up
    await _db.gps_sessions.create_index([("team_id", 1), ("team_player_id", 1), ("date", 1)])
    await _db.player_notes.create_index([("team_id", 1), ("team_player_id", 1), ("created_at", -1)])
    await _sync_super_admin()


async def _sync_super_admin():
    """The hidden super admin exists ONLY if SUPER_ADMIN_EMAIL + a strong SUPER_ADMIN_PASSWORD are set in the environment.
    With them unset the super admin is simply disabled (fail closed). Any account still using the password that used to be
    published in this repo is deleted, which also ends every session it had (sessions are checked against this collection)."""
    async for sa in _db.superadmins.find({}):
        if _verify_password(_PUBLISHED_OLD_SUPER_ADMIN_PASSWORD, sa["password_hash"]):
            await _db.superadmins.delete_one({"id": sa["id"]})
            logger.warning("Deleted a super admin account that still used the publicly known default password")
    email = os.environ.get("SUPER_ADMIN_EMAIL", "").strip().lower()
    password = os.environ.get("SUPER_ADMIN_PASSWORD", "")
    if not email and not password:
        logger.warning("Super admin disabled: set SUPER_ADMIN_EMAIL and SUPER_ADMIN_PASSWORD to enable it")
        return
    if not valid_email(email) or len(password) < SUPER_ADMIN_MIN_PASSWORD_LEN or password == _PUBLISHED_OLD_SUPER_ADMIN_PASSWORD:
        logger.error("Super admin NOT enabled: needs a valid SUPER_ADMIN_EMAIL and a password of at least %d characters that is not the old default", SUPER_ADMIN_MIN_PASSWORD_LEN)
        return
    existing = await _db.superadmins.find_one({"email": email})
    if not existing:
        await _db.superadmins.insert_one({"id": str(uuid.uuid4()), "email": email, "password_hash": _hash_password(password), "created_at": _now_utc().isoformat()})
    elif not _verify_password(password, existing["password_hash"]):
        await _db.superadmins.update_one({"id": existing["id"]}, {"$set": {"password_hash": _hash_password(password)}})  # the env var is the source of truth


# ---------- small helpers ----------
def norm_email(e: str) -> str:
    return (e or "").strip().lower()


def valid_email(e: str) -> bool:
    return bool(EMAIL_RE.match(e or ""))


def gen_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


async def unique_team_code(field: str) -> str:
    for _ in range(20):
        code = gen_code()
        if not await _db.teams.find_one({field: code}):
            return code
    raise HTTPException(500, "Could not generate a unique code, please try again.")


def code_expiry():
    return _now_utc() + timedelta(minutes=CODE_TTL_MINUTES)


ALLOWED_EXPORT_WINDOWS = (7, 14, 30)


def _since_filter(days: Optional[int]) -> dict:
    """days=None exports full history (unchanged default); 7/14/30 narrow it."""
    if not days:
        return {}
    if days not in ALLOWED_EXPORT_WINDOWS:
        raise HTTPException(400, f"days must be one of {ALLOWED_EXPORT_WINDOWS}")
    since = (datetime.strptime(_today_str(), "%Y-%m-%d") - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    return {"date": {"$gte": since}}


def parse_day(date_str: str) -> str:
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date. Use YYYY-MM-DD.")
    return date_str


def _parse_iso(s: Optional[str]) -> datetime:
    if not s:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return datetime.min.replace(tzinfo=timezone.utc)


def code_is_valid(stored_code: Optional[str], stored_expiry: Optional[str], submitted: str) -> bool:
    """Still used for forgot/reset-password, which keeps its emailed-code check
    even though signup verification was removed — different security purpose."""
    if not stored_code or stored_code != (submitted or "").strip():
        return False
    return _parse_iso(stored_expiry) >= _now_utc()


# Same Foster (1998) formula as the legacy single-team dashboard (server.py's week_stats),
# duplicated here (rather than imported) to keep this module import-cycle-free.
# One source of truth for the load / readiness maths (also used by the reports). See metrics.py.
from metrics import MONOTONY_HIGH, MONOTONY_WATCH, change_pct, pearson_r, readiness_score, week_stats  # noqa: E402,F401


def make_token(sub: str, ttype: str, days: int = 30, **extra) -> str:
    payload = {"sub": sub, "type": ttype, "exp": _now_utc() + timedelta(days=days)}
    payload.update(extra)
    return jwt.encode(payload, _JWT_SECRET, algorithm=_JWT_ALGORITHM)


def decode_token(token: str) -> dict:
    try:
        return jwt.decode(token, _JWT_SECRET, algorithms=[_JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Session expired, please log in again")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid session, please log in again")


def bearer_token(request: Request) -> str:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Not authenticated")
    return auth[7:]


_PRIVATE_FIELDS = {"_id": 0, "password_hash": 0, "verify_code": 0, "verify_code_expires": 0, "reset_code": 0, "reset_code_expires": 0,
                  "recovery_question": 0, "recovery_answer_hash": 0, "recovery_fail_count": 0, "recovery_locked_until": 0, "recovery_set_at": 0}


async def get_current_athlete(request: Request) -> dict:
    payload = decode_token(bearer_token(request))
    if payload.get("type") != "athlete":
        raise HTTPException(status_code=401, detail="Not authenticated as an athlete")
    athlete = await _db.athletes.find_one({"id": payload["sub"]}, _PRIVATE_FIELDS)
    if not athlete:
        raise HTTPException(status_code=401, detail="Account not found")
    return athlete


async def get_current_admin(request: Request) -> dict:
    payload = decode_token(bearer_token(request))
    if payload.get("type") != "admin":
        raise HTTPException(status_code=401, detail="Not authenticated as an admin")
    admin = await _db.admins.find_one({"id": payload["sub"]}, _PRIVATE_FIELDS)
    if not admin:
        raise HTTPException(status_code=401, detail="Account not found")
    return admin


async def get_current_team_athlete(request: Request) -> dict:
    """No email/password behind this at all — the code + picking a name IS the
    credential, and a long-lived token then works from any device, indefinitely
    (by design: the person can log in on a new phone anytime without a reset
    step). Only removing the player from the roster entirely revokes access."""
    payload = decode_token(bearer_token(request))
    if payload.get("type") != "team_athlete":
        raise HTTPException(status_code=401, detail="Not authenticated")
    player = await _db.team_players.find_one({"id": payload["sub"], "team_id": payload.get("team_id")}, {"_id": 0})
    if not player:
        raise HTTPException(status_code=401, detail="Your team no longer has this player on its roster.")
    return player


async def get_current_superadmin(request: Request) -> dict:
    payload = decode_token(bearer_token(request))
    if payload.get("type") != "superadmin":
        raise HTTPException(status_code=401, detail="Not authenticated")
    sa = await _db.superadmins.find_one({"id": payload["sub"]}, {"_id": 0, "password_hash": 0})
    if not sa:
        raise HTTPException(status_code=401, detail="Account not found")
    return sa


async def _admins_team(admin: dict, team_id: Optional[str] = None) -> dict:
    ids = admin.get("team_ids") or []
    if not ids:
        raise HTTPException(400, "No team linked to this account yet. Enter a team access code first.")
    tid = team_id or ids[0]
    if tid not in ids:
        raise HTTPException(403, "You don't have access to that team.")
    team = await _db.teams.find_one({"id": tid}, {"_id": 0})
    if not team:
        raise HTTPException(404, "Team not found")
    return team


def _password_ok(pw: str):
    if len(pw or "") < 6:
        raise HTTPException(400, "Password must be at least 6 characters")


# ================= payload models =================
class AthleteSignup(BaseModel):
    name: str
    email: str
    password: str
    recovery_question: Optional[str] = None
    recovery_answer: Optional[str] = None


class TeamRegisterPayload(BaseModel):
    team_name: str
    email: str
    password: str
    recovery_question: Optional[str] = None   # required for a NEW account, ignored when adding a team to an existing one
    recovery_answer: Optional[str] = None


class AdminSignup(BaseModel):
    email: str
    password: str
    recovery_question: Optional[str] = None
    recovery_answer: Optional[str] = None


class RecoverySetPayload(BaseModel):
    question_id: str
    answer: str
    current_password: Optional[str] = None    # only needed to CHANGE an already-set question


class RecoveryResetPayload(BaseModel):
    role: Literal["athlete", "admin"]
    email: str
    question_id: str
    answer: str
    new_password: str


class LoginPayload(BaseModel):
    email: str
    password: str


class RosterPlayerPayload(BaseModel):
    name: str
    contact: Optional[str] = ""


class TeamCodePayload(BaseModel):
    code: str


class SelectPlayerPayload(BaseModel):
    code: str
    player_id: str


class CheckInPayload(BaseModel):
    sleepHours: Optional[float] = None
    sleepQuality: int
    sleepNotes: Optional[str] = ""
    hydration: int
    motivation: int
    feelingIll: bool = False
    symptoms: List[str] = Field(default_factory=list)
    illnessSeverity: Optional[str] = ""
    temperature: Optional[str] = ""
    illnessNotes: Optional[str] = ""
    sorenessAreas: List[str] = Field(default_factory=list)
    sorenessSide: Optional[str] = ""
    sorenessSeverity: Optional[int] = 0
    sorenessNotes: Optional[str] = ""
    # Training log is mandatory (not an optional toggle): every check-in logs a session.
    sessionType: str
    rpe: int
    duration: int
    notes: Optional[str] = ""


def _validate_checkin(payload: "CheckInPayload"):
    if not payload.sessionType.strip():
        raise HTTPException(400, "Select today's session type")
    if not (1 <= payload.rpe <= 10):
        raise HTTPException(400, "Select today's session RPE (1-10)")
    if payload.duration < 1:
        raise HTTPException(400, "Enter today's session duration in minutes")


class SuperAdminLoginPayload(BaseModel):
    email: str
    password: str


class GpsSessionPayload(BaseModel):
    player_id: str
    date: str  # YYYY-MM-DD, the training/match day this GPS data is for
    distance_m: Optional[float] = None
    hsr_distance_m: Optional[float] = None  # high-speed running distance
    sprints: Optional[int] = None
    max_speed_kmh: Optional[float] = None
    accel_decel: Optional[float] = None       # accel + decel effort count
    hml_distance_m: Optional[float] = None    # high metabolic load distance
    duration_min: Optional[float] = None
    m_per_min: Optional[float] = None         # metres per minute (relative distance)
    position: Optional[str] = ""
    source: Optional[str] = "manual"          # "manual" | "import"
    session_label: Optional[str] = ""         # e.g. "Training 24-09-2026 (MD-3)"
    notes: Optional[str] = ""


def _load_from_payload(payload: CheckInPayload) -> int:
    return payload.rpe * payload.duration


# ================= Account recovery (security question — no email needed) =================
RECOVERY_QUESTIONS = ("birth_date", "fav_teacher", "first_school", "birth_place", "childhood_friend", "first_pet", "first_coach", "fav_sportsperson")
RECOVERY_MAX_FAILS = 5
RECOVERY_LOCK_MINUTES = 30
RECOVERY_MISMATCH_MSG = "The email, question or answer doesn't match our records."
RECOVERY_LOCKED_MSG = "Too many wrong attempts. Please try again in 30 minutes."


def _norm_answer(answer: str) -> str:
    """Case, spacing, punctuation and accents-as-typed don't matter: '12/05/2000', '12-05-2000' and
    '12 05 2000' are the same answer. Letters/digits/combining marks of ANY script are kept (Hindi, Greek...)."""
    a = unicodedata.normalize("NFKC", answer or "").casefold().strip()
    # dates: '1-2-1980', '01/02/1980' and '1 2 1980' are one answer (leading zeros on day/month don't matter)
    d = re.fullmatch(r"(\d{1,2})\s*[/\-. ]\s*(\d{1,2})\s*[/\-. ]\s*(\d{2}|\d{4})", a)
    if d:
        return f"{int(d.group(1)):02d}{int(d.group(2)):02d}{d.group(3)}"
    return "".join(ch for ch in a if unicodedata.category(ch)[0] in "LNM")


def _answer_secret(answer: str) -> str:
    # SHA-256 first so bcrypt's 72-byte limit can't silently truncate long (or non-Latin) answers
    return hashlib.sha256(_norm_answer(answer).encode("utf-8")).hexdigest()


def _validate_recovery(question_id: Optional[str], answer: Optional[str]):
    if not question_id or not (answer or "").strip():
        raise HTTPException(400, "Choose a recovery question and give an answer.")
    if question_id not in RECOVERY_QUESTIONS:
        raise HTTPException(400, "Choose one of the listed questions.")
    if len(_norm_answer(answer)) < 2:
        raise HTTPException(400, "Your answer is too short.")


def _recovery_fields(question_id: str, answer: str) -> dict:
    return {"recovery_question": question_id, "recovery_answer_hash": _hash_password(_answer_secret(answer)),
            "recovery_fail_count": 0, "recovery_locked_until": None, "recovery_set_at": _now_utc().isoformat()}


async def _has_recovery(collection, account_id: str) -> bool:
    return bool(await collection.count_documents({"id": account_id, "recovery_answer_hash": {"$exists": True, "$ne": None}}))


async def get_current_account(request: Request):
    """Athlete OR admin (the two account types that have a password)."""
    payload = decode_token(bearer_token(request))
    kind = payload.get("type")
    if kind not in ("athlete", "admin"):
        raise HTTPException(401, "Not authenticated")
    coll = _db.athletes if kind == "athlete" else _db.admins
    account = await coll.find_one({"id": payload["sub"]}, _PRIVATE_FIELDS)
    if not account:
        raise HTTPException(401, "Account not found")
    return kind, account, coll


@platform_router.post("/account/recovery")
async def set_recovery(payload: RecoverySetPayload, ctx=Depends(get_current_account)):
    """First time (existing accounts are asked once after login): no extra proof needed.
    Changing an already-set question requires the current password."""
    kind, account, coll = ctx
    _validate_recovery(payload.question_id, payload.answer)
    full = await coll.find_one({"id": account["id"]}, {"password_hash": 1, "recovery_answer_hash": 1})
    if full.get("recovery_answer_hash") and not (payload.current_password and _verify_password(payload.current_password, full["password_hash"])):
        raise HTTPException(401, "Your current password is incorrect.")
    await coll.update_one({"id": account["id"]}, {"$set": _recovery_fields(payload.question_id, payload.answer)})
    return {"has_recovery": True}


@platform_router.post("/auth/recovery/reset")
async def recovery_reset(payload: RecoveryResetPayload):
    """Forgot password: email + the question the person picked at signup + their answer.
    The question is NOT revealed to whoever types an email, so this can't be used to probe accounts."""
    _password_ok(payload.new_password)
    coll = _db.athletes if payload.role == "athlete" else _db.admins
    account = await coll.find_one({"email": norm_email(payload.email)})
    if account:
        locked = account.get("recovery_locked_until")
        if locked and _parse_iso(locked) > _now_utc():
            raise HTTPException(429, RECOVERY_LOCKED_MSG)
    good = bool(account and account.get("recovery_answer_hash") and account.get("recovery_question") == payload.question_id
                and _verify_password(_answer_secret(payload.answer), account["recovery_answer_hash"]))
    if not good:
        if account and account.get("recovery_answer_hash"):
            fails = (account.get("recovery_fail_count") or 0) + 1
            upd = {"recovery_fail_count": fails}
            if fails >= RECOVERY_MAX_FAILS:
                upd = {"recovery_fail_count": 0, "recovery_locked_until": (_now_utc() + timedelta(minutes=RECOVERY_LOCK_MINUTES)).isoformat()}
            await coll.update_one({"id": account["id"]}, {"$set": upd})
        raise HTTPException(400, RECOVERY_MISMATCH_MSG)
    await coll.update_one({"id": account["id"]}, {"$set": {
        "password_hash": _hash_password(payload.new_password), "recovery_fail_count": 0, "recovery_locked_until": None}})
    return {"message": "Password updated. You can now log in."}


# ================= Athlete auth (individual only — no verification step) =================
@platform_router.post("/athlete/signup")
async def athlete_signup(payload: AthleteSignup):
    email = norm_email(payload.email)
    if not valid_email(email):
        raise HTTPException(400, "Enter a valid email address")
    if not payload.name.strip():
        raise HTTPException(400, "Enter your name")
    _password_ok(payload.password)
    if await _db.athletes.find_one({"email": email}):
        raise HTTPException(409, "An account with this email already exists. Try logging in.")
    _validate_recovery(payload.recovery_question, payload.recovery_answer)
    athlete_id = str(uuid.uuid4())
    await _db.athletes.insert_one({
        "id": athlete_id, "name": payload.name.strip(), "email": email,
        "password_hash": _hash_password(payload.password),
        **_recovery_fields(payload.recovery_question, payload.recovery_answer),
        "created_at": _now_utc().isoformat(),
    })
    token = make_token(athlete_id, "athlete", days=ATHLETE_TOKEN_DAYS)
    return {"token": token, "athlete": {"id": athlete_id, "name": payload.name.strip(), "email": email}}


@platform_router.post("/athlete/login")
async def athlete_login(payload: LoginPayload):
    email = norm_email(payload.email)
    athlete = await _db.athletes.find_one({"email": email})
    if not athlete or not _verify_password(payload.password, athlete["password_hash"]):
        raise HTTPException(401, "Incorrect email or password")
    token = make_token(athlete["id"], "athlete", days=ATHLETE_TOKEN_DAYS)
    return {"token": token, "athlete": {"id": athlete["id"], "name": athlete["name"], "email": email}}


@platform_router.get("/athlete/me")
async def athlete_me(athlete: dict = Depends(get_current_athlete)):
    # a fresh long-lived token on every visit: a person who keeps using the app is never logged out
    return {"athlete": athlete, "has_recovery": await _has_recovery(_db.athletes, athlete["id"]),
            "token": make_token(athlete["id"], "athlete", days=ATHLETE_TOKEN_DAYS)}


# ================= Team athlete: code + pick your name, no account at all =================
@platform_router.post("/team/join")
async def team_join(payload: TeamCodePayload):
    team = await _db.teams.find_one({"athlete_code": payload.code.strip()}, {"_id": 0})
    if not team:
        raise HTTPException(404, "No team found for that code")
    players = await _db.team_players.find(
        {"team_id": team["id"]}, {"_id": 0}
    ).sort("name", 1).to_list(500)
    for p in players:
        p["joined"] = bool(p.get("claimed_at"))
    return {"team": {"id": team["id"], "team_name": team["team_name"]}, "available_players": players}


TEAM_LOGIN_LIMIT_MSG = "This team has reached today's login limit. Please try again tomorrow."


async def _claim_team_login_slot(team_id: str):
    """Counts one team-athlete login against the team's daily cap, atomically (safe when many
    players log in at the same moment). The first login of the day creates the counter; once it
    reaches the cap the filter stops matching, the upsert tries to insert the same _id, and the
    resulting DuplicateKeyError is our 'limit reached' signal. Resets daily (server TIMEZONE)."""
    day = _today_str()
    try:
        await _db.team_logins.find_one_and_update(
            {"_id": f"{team_id}:{day}", "count": {"$lt": TEAM_DAILY_LOGIN_LIMIT}},
            {"$inc": {"count": 1},
             "$setOnInsert": {"team_id": team_id, "date": day, "expire_at": _now_utc() + timedelta(days=3)}},
            upsert=True,
        )
    except DuplicateKeyError:
        raise HTTPException(429, TEAM_LOGIN_LIMIT_MSG)


@platform_router.post("/team/select")
async def team_select(payload: SelectPlayerPayload):
    """Always succeeds for a valid roster name -- whether this is the first
    device to pick it or the fifth. There's no password behind a team-athlete
    identity, so a fresh device just needs the code + the right name; there is
    deliberately no separate "is this really you" gate beyond that, by request,
    so nobody ever gets stuck needing an admin to reset anything."""
    team = await _db.teams.find_one({"athlete_code": payload.code.strip()})
    if not team:
        raise HTTPException(404, "No team found for that code")
    player = await _db.team_players.find_one({"id": payload.player_id, "team_id": team["id"]})
    if not player:
        raise HTTPException(404, "Player not found on this team's roster")
    await _claim_team_login_slot(team["id"])
    if not player.get("claimed_at"):
        await _db.team_players.update_one({"id": player["id"]}, {"$set": {"claimed_at": _now_utc().isoformat()}})
    token = make_token(player["id"], "team_athlete", days=365, team_id=team["id"])
    return {"token": token, "team": {"id": team["id"], "team_name": team["team_name"]}, "player": {"id": player["id"], "name": player["name"]}}


@platform_router.get("/team/mine")
async def team_mine(player: dict = Depends(get_current_team_athlete)):
    team = await _db.teams.find_one({"id": player["team_id"]}, {"_id": 0, "id": 1, "team_name": 1})
    return {"team": team, "player": {"id": player["id"], "name": player["name"]},
            "token": make_token(player["id"], "team_athlete", days=365, team_id=player["team_id"])}


# ================= Team registration & Admin auth (no verification step) =================
async def _create_team_for_admin(admin_id: str, team_name: str) -> dict:
    """Creates a team (with its own athlete + admin codes) and links it to the admin."""
    team_id = str(uuid.uuid4())
    athlete_code = await unique_team_code("athlete_code")
    admin_code = await unique_team_code("admin_code")
    await _db.teams.insert_one({
        "id": team_id, "team_name": team_name.strip(), "owner_admin_id": admin_id,
        "athlete_code": athlete_code, "admin_code": admin_code, "created_at": _now_utc().isoformat(),
    })
    await _db.admins.update_one({"id": admin_id}, {"$addToSet": {"team_ids": team_id}})
    return await _db.teams.find_one({"id": team_id}, {"_id": 0})


async def _check_can_add_team(admin: dict, team_name: str):
    if not team_name.strip():
        raise HTTPException(400, "Enter a team name")
    ids = admin.get("team_ids") or []
    if len(ids) >= MAX_TEAMS_PER_ADMIN:
        raise HTTPException(400, f"One account can have up to {MAX_TEAMS_PER_ADMIN} teams.")
    mine = await _db.teams.find({"id": {"$in": ids}}, {"_id": 0, "team_name": 1}).to_list(MAX_TEAMS_PER_ADMIN)
    if any(norm_name(t["team_name"]) == norm_name(team_name) for t in mine):
        raise HTTPException(409, "You already have a team with that name.")


def norm_name(n: str) -> str:
    return " ".join((n or "").split()).casefold()


@platform_router.post("/team/register")
async def team_register(payload: TeamRegisterPayload):
    """First-time registration creates the admin account + its first team. If this email already
    has an account and the password is right, the same call simply adds ANOTHER team to it."""
    email = norm_email(payload.email)
    if not valid_email(email):
        raise HTTPException(400, "Enter a valid email address")
    if not payload.team_name.strip():
        raise HTTPException(400, "Enter a team name")
    _password_ok(payload.password)

    existing = await _db.admins.find_one({"email": email})
    if existing:
        if not _verify_password(payload.password, existing["password_hash"]):
            raise HTTPException(409, "An account with this email already exists. Try Admin Access instead.")
        await _check_can_add_team(existing, payload.team_name)
        team = await _create_team_for_admin(existing["id"], payload.team_name)
        token = make_token(existing["id"], "admin")
        return {"token": token, "admin": {"id": existing["id"], "email": email}, "team": team}

    _validate_recovery(payload.recovery_question, payload.recovery_answer)
    admin_id = str(uuid.uuid4())
    await _db.admins.insert_one({
        "id": admin_id, "email": email, "password_hash": _hash_password(payload.password),
        **_recovery_fields(payload.recovery_question, payload.recovery_answer),
        "team_ids": [], "created_at": _now_utc().isoformat(),
    })
    team = await _create_team_for_admin(admin_id, payload.team_name)
    token = make_token(admin_id, "admin")
    return {"token": token, "admin": {"id": admin_id, "email": email}, "team": team}


class NewTeamPayload(BaseModel):
    team_name: str


@platform_router.post("/admin/teams")
async def admin_create_team(payload: NewTeamPayload, admin: dict = Depends(get_current_admin)):
    """A logged-in admin adds another team to their account (each team gets its own codes + roster)."""
    await _check_can_add_team(admin, payload.team_name)
    team = await _create_team_for_admin(admin["id"], payload.team_name)
    return {"team": team}


@platform_router.post("/admin/signup")
async def admin_signup(payload: AdminSignup):
    """For someone who needs access to an EXISTING team (e.g. a physio) rather than
    creating a new one. Creates an admin account with no team attached; they link to
    a team afterwards via /admin/link-team using that team's admin code."""
    email = norm_email(payload.email)
    if not valid_email(email):
        raise HTTPException(400, "Enter a valid email address")
    _password_ok(payload.password)
    if await _db.admins.find_one({"email": email}):
        raise HTTPException(409, "An account with this email already exists. Try logging in.")
    _validate_recovery(payload.recovery_question, payload.recovery_answer)
    admin_id = str(uuid.uuid4())
    await _db.admins.insert_one({
        "id": admin_id, "email": email, "password_hash": _hash_password(payload.password),
        **_recovery_fields(payload.recovery_question, payload.recovery_answer),
        "team_ids": [], "created_at": _now_utc().isoformat(),
    })
    token = make_token(admin_id, "admin")
    return {"token": token, "admin": {"id": admin_id, "email": email}, "needs_code": True, "teams": []}


@platform_router.post("/admin/login")
async def admin_login(payload: LoginPayload):
    email = norm_email(payload.email)
    admin = await _db.admins.find_one({"email": email})
    if not admin or not _verify_password(payload.password, admin["password_hash"]):
        raise HTTPException(401, "Incorrect email or password")
    token = make_token(admin["id"], "admin")
    teams = await _db.teams.find({"id": {"$in": admin.get("team_ids") or []}}, {"_id": 0}).to_list(50)
    return {"token": token, "admin": {"id": admin["id"], "email": email}, "needs_code": len(teams) == 0, "teams": teams}


@platform_router.post("/admin/link-team")
async def admin_link_team(payload: TeamCodePayload, admin: dict = Depends(get_current_admin)):
    team = await _db.teams.find_one({"admin_code": payload.code.strip()})
    if not team:
        raise HTTPException(404, "No team found for that access code")
    await _db.admins.update_one({"id": admin["id"]}, {"$addToSet": {"team_ids": team["id"]}})
    team.pop("_id", None)
    return {"team": team}


@platform_router.get("/admin/me")
async def admin_me(admin: dict = Depends(get_current_admin)):
    teams = await _db.teams.find({"id": {"$in": admin.get("team_ids") or []}}, {"_id": 0}).to_list(50)
    return {"admin": admin, "teams": teams, "has_recovery": await _has_recovery(_db.admins, admin["id"])}


# ================= Roster & codes (admin) =================
@platform_router.get("/team/codes")
async def team_codes(team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    team = await _admins_team(admin, team_id)
    roster_count = await _db.team_players.count_documents({"team_id": team["id"]})
    return {"team_id": team["id"], "team_name": team["team_name"], "athlete_code": team["athlete_code"],
            "admin_code": team["admin_code"], "roster_count": roster_count}


@platform_router.get("/team/roster")
async def team_roster(team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    team = await _admins_team(admin, team_id)
    players = await _db.team_players.find({"team_id": team["id"]}, {"_id": 0}).sort("name", 1).to_list(500)
    for p in players:
        p["joined"] = bool(p.get("claimed_at"))
    return {"team_id": team["id"], "team_name": team["team_name"], "players": players}


@platform_router.post("/team/roster")
async def team_roster_add(payload: RosterPlayerPayload, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    team = await _admins_team(admin, team_id)
    if not payload.name.strip():
        raise HTTPException(400, "Enter a player name")
    player = {"id": str(uuid.uuid4()), "team_id": team["id"], "name": payload.name.strip(),
              "contact": (payload.contact or "").strip(), "claimed_at": None,
              "created_at": _now_utc().isoformat()}
    await _db.team_players.insert_one(player)
    player.pop("_id", None)
    player["joined"] = False
    return player


# ================= Deleting data (used by account deletion, roster removal and the super admin) =================
async def _purge_team_players(team_id: str, player_ids: List[str]):
    """Removes players AND everything recorded about them: check-ins, GPS sessions and coach notes.
    (Removing only the roster row used to leave their health data behind.)"""
    if not player_ids:
        return
    await _db.checkins_v2.delete_many({"team_id": team_id, "context": "team", "team_player_id": {"$in": player_ids}})
    await _db.gps_sessions.delete_many({"team_id": team_id, "team_player_id": {"$in": player_ids}})
    await _db.player_notes.delete_many({"team_id": team_id, "team_player_id": {"$in": player_ids}})
    await _db.team_players.delete_many({"team_id": team_id, "id": {"$in": player_ids}})


async def _purge_team(team_id: str):
    """Deletes a whole team and all of its data, and unlinks it from every coach."""
    ids = [p["id"] async for p in _db.team_players.find({"team_id": team_id}, {"_id": 0, "id": 1})]
    await _purge_team_players(team_id, ids)
    # belt and braces: anything still tagged with the team (e.g. rows whose player was removed by older code)
    await _db.checkins_v2.delete_many({"team_id": team_id})
    await _db.gps_sessions.delete_many({"team_id": team_id})
    await _db.player_notes.delete_many({"team_id": team_id})
    await _db.team_logins.delete_many({"team_id": team_id})
    await _db.admins.update_many({"team_ids": team_id}, {"$pull": {"team_ids": team_id}})
    await _db.teams.delete_one({"id": team_id})


async def _delete_admin_account(admin: dict) -> dict:
    """A coach's account goes. Teams only this coach could reach are deleted with all their data; teams other
    coaches still use are kept (ownership passes to one of them) and the leaving coach's name is removed from the notes."""
    deleted_teams, kept_teams = [], []
    for tid in admin.get("team_ids") or []:
        others = await _db.admins.find({"team_ids": tid, "id": {"$ne": admin["id"]}}, {"_id": 0, "id": 1}).to_list(1)
        if not others:
            await _purge_team(tid)
            deleted_teams.append(tid)
        else:
            await _db.teams.update_one({"id": tid, "owner_admin_id": admin["id"]}, {"$set": {"owner_admin_id": others[0]["id"]}})
            kept_teams.append(tid)
    await _db.player_notes.update_many({"author": admin["email"]}, {"$set": {"author": "Former staff member"}})
    await _db.admins.delete_one({"id": admin["id"]})
    return {"teams_deleted": len(deleted_teams), "teams_kept": len(kept_teams)}


async def _delete_athlete_account(athlete: dict):
    await _db.checkins_v2.delete_many({"athlete_id": athlete["id"], "context": "individual"})
    await _db.athletes.delete_one({"id": athlete["id"]})


class DeleteAccountPayload(BaseModel):
    role: Literal["athlete", "admin"]
    email: str
    password: str


@platform_router.post("/auth/delete-account")
async def delete_account(payload: DeleteAccountPayload):
    """Permanent self-service deletion (Google Play requires this, in the app AND on the web). The person proves it is
    their account with email + password, so the same endpoint serves the in-app button and the public web page.
    Deactivating is not enough for Google: the data is really deleted."""
    coll = _db.athletes if payload.role == "athlete" else _db.admins
    account = await coll.find_one({"email": norm_email(payload.email)})
    if not account or not _verify_password(payload.password, account["password_hash"]):
        raise HTTPException(401, "Incorrect email or password")
    if payload.role == "athlete":
        await _delete_athlete_account(account)
        return {"message": "Account deleted", "teams_deleted": 0, "teams_kept": 0}
    result = await _delete_admin_account(account)
    return {"message": "Account deleted", **result}


@platform_router.delete("/team/roster/{player_id}")
async def team_roster_remove(player_id: str, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    team = await _admins_team(admin, team_id)
    if not await _db.team_players.find_one({"id": player_id, "team_id": team["id"]}, {"_id": 1}):
        raise HTTPException(404, "Player not found")
    await _purge_team_players(team["id"], [player_id])   # the name AND their check-ins, GPS sessions and notes
    return {"message": "Removed"}


# ================= GPS data (optional feature) =================
# Research basis: session-RPE (our existing rpe x duration "load") is the standard
# internal-load measure in the sports-science literature, and correlates well with
# GPS total distance in particular; high-speed-running distance and accelerations
# track a meaningfully different dimension and often correlate weakly with RPE --
# that gap is informative (e.g. high output but low perceived effort, or the
# reverse), not a data-quality problem. So rather than compress GPS data into a
# single opaque "external load" number, this keeps distance/HSR/sprints/max speed
# as separate fields and lets the coach see how they move against internal load.
@platform_router.post("/team/gps")
async def add_gps_session(payload: GpsSessionPayload, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    team = await _admins_team(admin, team_id)
    player = await _db.team_players.find_one({"id": payload.player_id, "team_id": team["id"]})
    if not player:
        raise HTTPException(404, "Player not found on this team's roster")
    doc = payload.model_dump()
    doc.update({"id": str(uuid.uuid4()), "team_id": team["id"], "team_player_id": payload.player_id,
                "player_name": player["name"], "created_at": _now_utc().isoformat()})
    await _db.gps_sessions.insert_one(dict(doc))
    doc.pop("_id", None)
    return doc


@platform_router.get("/team/gps")
async def list_gps_sessions(player_id: str, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    team = await _admins_team(admin, team_id)
    rows = await _db.gps_sessions.find(
        {"team_id": team["id"], "team_player_id": player_id}, {"_id": 0}
    ).sort("date", -1).to_list(200)
    return {"sessions": rows}


@platform_router.delete("/team/gps/{session_id}")
async def delete_gps_session(session_id: str, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    team = await _admins_team(admin, team_id)
    result = await _db.gps_sessions.delete_one({"id": session_id, "team_id": team["id"]})
    if result.deleted_count == 0:
        raise HTTPException(404, "Session not found")
    return {"message": "Deleted"}


# ---- file upload: parse -> preview -> commit (items 2 & 4) ----
@platform_router.post("/team/gps/upload")
async def upload_gps_report(request: Request, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    """Parses a GPS report (PDF/CSV/XLSX) and matches each athlete row against
    the roster by name. Nothing is saved here — this is a preview the coach
    reviews and adjusts (confirm a match, or create a new roster player for a
    name that isn't on it yet) before POSTing the result to /team/gps/commit.
    A match is only proposed automatically when it's unambiguous; anything
    uncertain is left for a human decision rather than silently guessed."""
    team = await _admins_team(admin, team_id)
    form = await request.form()
    upload = form.get("file")
    if upload is None:
        raise HTTPException(400, "Attach a file")
    data = await upload.read()
    try:
        parsed = gps_import.parse_file(upload.filename, data)
    except gps_import.ParseError as e:
        raise HTTPException(400, str(e))

    roster = await _db.team_players.find({"team_id": team["id"]}, {"_id": 0, "id": 1, "name": 1}).to_list(500)
    results = gps_import.match_athletes(parsed["athletes"], roster)

    rows = []
    for row, res in zip(parsed["athletes"], results):
        rows.append({"parsed": row, "match": res["match"], "suggestions": res["suggestions"]})
    return {"session": parsed["session"], "format": parsed["format"], "unmapped_columns": parsed.get("unmapped_columns", []), "rows": rows}


class GpsCommitRow(BaseModel):
    parsed: dict
    action: Literal["match", "create", "skip"]
    player_id: Optional[str] = None  # required when action == "match"


class GpsCommitPayload(BaseModel):
    date: str
    session_label: Optional[str] = ""
    rows: List[GpsCommitRow]


@platform_router.post("/team/gps/commit")
async def commit_gps_report(payload: GpsCommitPayload, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    team = await _admins_team(admin, team_id)
    parse_day(payload.date)
    roster = await _db.team_players.find({"team_id": team["id"]}, {"_id": 0, "id": 1, "name": 1}).to_list(500)
    by_key = {gps_import.match_key(p["name"]): p for p in roster}

    created, saved, skipped = [], 0, 0
    for row in payload.rows:
        if row.action == "skip":
            skipped += 1
            continue
        player_id, player_name = row.player_id, None
        if row.action == "create":
            key = gps_import.match_key(row.parsed.get("raw_name") or row.parsed.get("name", ""))
            existing = by_key.get(key)  # safety net: don't duplicate a player the matcher missed
            if existing:
                player_id, player_name = existing["id"], existing["name"]
            else:
                name = row.parsed.get("name") or row.parsed.get("raw_name") or "Unnamed"
                new_player = {"id": str(uuid.uuid4()), "team_id": team["id"], "name": name,
                              "contact": "", "claimed_at": None, "created_at": _now_utc().isoformat()}
                await _db.team_players.insert_one(dict(new_player))
                by_key[gps_import.match_key(name)] = new_player
                player_id, player_name = new_player["id"], name
                created.append({"id": player_id, "name": name})
        if not player_id:
            raise HTTPException(400, "Each matched row needs a player_id")
        if not player_name:
            player = await _db.team_players.find_one({"id": player_id, "team_id": team["id"]})
            if not player:
                raise HTTPException(404, f"Player not found for row '{row.parsed.get('name')}'")
            player_name = player["name"]

        p = row.parsed
        doc = {
            "id": str(uuid.uuid4()), "team_id": team["id"], "team_player_id": player_id, "player_name": player_name,
            "date": p.get("date") or payload.date,
            "distance_m": p.get("distance_m"), "hsr_distance_m": p.get("hsr_distance_m"), "sprints": p.get("sprints"),
            "max_speed_kmh": p.get("max_speed_kmh"), "accel_decel": p.get("accel_decel"),
            "hml_distance_m": p.get("hml_distance_m"), "duration_min": p.get("duration_min"), "m_per_min": p.get("m_per_min"),
            "position": p.get("position") or "", "source": "import",
            "session_label": p.get("session") or payload.session_label or "", "notes": "",
            "created_at": _now_utc().isoformat(),
        }
        await _db.gps_sessions.insert_one(dict(doc))
        saved += 1

    return {"createdPlayers": created, "savedSessions": saved, "skipped": skipped}


# ---- analysis: correlate GPS (external load) against internal load & readiness (item 3) ----
EXTERNAL_METRICS = [("distance_m", "Total distance"), ("hsr_distance_m", "High-speed distance"), ("accel_decel", "Accel + decel efforts")]


@platform_router.get("/team/gps/analysis")
async def gps_analysis(player_id: str, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    team = await _admins_team(admin, team_id)
    player = await _db.team_players.find_one({"id": player_id, "team_id": team["id"]})
    if not player:
        raise HTTPException(404, "Player not found")
    gps_rows = await _db.gps_sessions.find({"team_id": team["id"], "team_player_id": player_id}, {"_id": 0}).to_list(200)
    checkin_rows = await _db.checkins_v2.find(
        {"team_player_id": player_id, "context": "team"}, {"_id": 0}
    ).to_list(500)
    by_date = {c["date"]: c for c in checkin_rows}

    def next_day(d: str) -> str:
        return (datetime.strptime(d, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")

    paired = []
    for g in sorted(gps_rows, key=lambda x: x["date"]):
        same_day = by_date.get(g["date"])
        tomorrow = by_date.get(next_day(g["date"]))
        paired.append({
            **g, "internal_load": same_day.get("load") if same_day else None,
            "readiness_next_day": readiness_score(tomorrow) if tomorrow else None,
        })

    correlations = []
    for field, label in EXTERNAL_METRICS:
        vs_load = [(p[field], p["internal_load"]) for p in paired if p.get(field) is not None and p.get("internal_load") is not None]
        vs_readiness = [(p[field], p["readiness_next_day"]) for p in paired if p.get(field) is not None and p.get("readiness_next_day") is not None]
        correlations.append({
            "metric": field, "label": label,
            "vsInternalLoad": pearson_r([x for x, _ in vs_load], [y for _, y in vs_load]), "vsInternalLoadN": len(vs_load),
            "vsNextDayReadiness": pearson_r([x for x, _ in vs_readiness], [y for _, y in vs_readiness]), "vsNextDayReadinessN": len(vs_readiness),
        })

    matched = [p for p in paired if p.get("distance_m") is not None and p.get("internal_load") is not None]
    return {
        "player_name": player["name"], "sessions": paired, "correlations": correlations,
        "correlation": correlations[0]["vsInternalLoad"], "matchedSamples": len(matched),  # kept for older callers
    }


# ================= Reports: data packs + PDF / Excel downloads =================
PERIOD_LABELS = {None: "All time", 7: "Last 7 days", 14: "Last 14 days", 30: "Last 30 days"}
LOOKBACK_DAYS = 60            # history the metrics engine looks at (it needs 35 days; 60 leaves headroom)
MAX_HISTORY_ROWS = 20000


def _period(days: Optional[int]):
    """-> (days|None, label, since|None). Same 7/14/30/all choices as the app's download selector."""
    if days and days not in ALLOWED_EXPORT_WINDOWS:
        raise HTTPException(400, f"days must be one of {ALLOWED_EXPORT_WINDOWS}")
    days = days or None
    since = (datetime.strptime(_today_str(), "%Y-%m-%d") - timedelta(days=days - 1)).strftime("%Y-%m-%d") if days else None
    return days, PERIOD_LABELS[days], since


def _lookback_start() -> str:
    return (datetime.strptime(_today_str(), "%Y-%m-%d") - timedelta(days=LOOKBACK_DAYS - 1)).strftime("%Y-%m-%d")


def _make_pack(name: str, joined: bool, rows_all: List[dict], gps_all: List[dict], notes: List[dict], since: Optional[str], audience: str) -> dict:
    """Everything one person's report needs: period rows for the tables/charts, full lookback for the live metrics."""
    today = _today_str()
    in_period = lambda r: (not since) or r["date"] >= since
    pack = {"name": name, "joined": joined, "checkins": [r for r in rows_all if in_period(r)], "gps": [g for g in gps_all if in_period(g)],
            "notes": [n for n in notes if in_period(n)], "metrics": None, "insights": [], "riskLabel": "Not joined"}
    if joined:
        m = metrics_engine.build_metrics(rows_all, gps_all, today)
        ins = insights_engine.build_insights(m, rows_all, gps_all, today, audience)
        sev = {i["severity"] for i in ins}
        pack.update({"metrics": m, "insights": ins, "riskLabel": "Needs attention" if "red" in sev else ("Watch" if "amber" in sev else "Good")})
    return pack


async def _team_packs(team: dict, days: Optional[int], only_player_id: Optional[str] = None, audience: str = "coach") -> List[dict]:
    """Batch-loads a whole squad in a handful of queries (not 3 per player), then groups in memory."""
    _, _, since = _period(days)
    fetch_since = None if not since else min(since, _lookback_start())
    pq = {"team_id": team["id"]}
    if only_player_id:
        pq["id"] = only_player_id
    players = await _db.team_players.find(pq, {"_id": 0}).sort("name", 1).to_list(500)
    if only_player_id and not players:
        raise HTTPException(404, "Player not found")
    ids = [p["id"] for p in players]
    cq = {"team_id": team["id"], "context": "team", "team_player_id": {"$in": ids}}
    if fetch_since:
        cq["date"] = {"$gte": fetch_since}
    checkins = await _db.checkins_v2.find(cq, {"_id": 0}).sort("date", 1).to_list(MAX_HISTORY_ROWS)
    gps = await _db.gps_sessions.find({"team_id": team["id"], "team_player_id": {"$in": ids}}, {"_id": 0}).sort("date", 1).to_list(MAX_HISTORY_ROWS)
    notes = await _db.player_notes.find({"team_id": team["id"], "team_player_id": {"$in": ids}}, {"_id": 0}).sort("date", -1).to_list(5000)
    by = lambda rows: {pid: [r for r in rows if r.get("team_player_id") == pid] for pid in ids}
    c_by, g_by, n_by = by(checkins), by(gps), by(notes)
    return [_make_pack(p["name"], bool(p.get("claimed_at")), c_by[p["id"]], g_by[p["id"]], n_by[p["id"]], since, audience) for p in players]


async def _individual_pack(athlete: dict, days: Optional[int], audience: str = "athlete") -> dict:
    _, _, since = _period(days)
    q = {"athlete_id": athlete["id"], "context": "individual"}
    fetch_since = None if not since else min(since, _lookback_start())
    if fetch_since:
        q["date"] = {"$gte": fetch_since}
    rows = await _db.checkins_v2.find(q, {"_id": 0}).sort("date", 1).to_list(MAX_HISTORY_ROWS)
    return _make_pack(athlete["name"], True, rows, [], [], since, audience)


def _attachment(name: str, ext: str) -> dict:
    clean = re.sub(r"[^\w\- ]+", "", name or "", flags=re.UNICODE).strip().replace(" ", "-") or "report"
    ascii_name = clean.encode("ascii", "ignore").decode() or "report"      # header values must be latin-1; keep a UTF-8 copy too
    return {"Content-Disposition": f"attachment; filename=\"{ascii_name}.{ext}\"; filename*=UTF-8''{urlquote(clean)}.{ext}"}


PDF, XLSX = "application/pdf", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@platform_router.get("/checkin/export/pdf")
async def export_individual_pdf(days: Optional[int] = None, athlete: dict = Depends(get_current_athlete)):
    d, label, _ = _period(days)
    pack = await _individual_pack(athlete, d, "athlete")
    return Response(content=reports.build_player_pdf(None, pack, label, d, "athlete"), media_type=PDF, headers=_attachment(f"{athlete['name']}-report", "pdf"))


@platform_router.get("/checkin/team/export/pdf")
async def export_team_athlete_pdf(days: Optional[int] = None, player: dict = Depends(get_current_team_athlete)):
    d, label, _ = _period(days)
    team = await _db.teams.find_one({"id": player["team_id"]}, {"_id": 0})
    pack = (await _team_packs(team, d, only_player_id=player["id"], audience="athlete"))[0]
    return Response(content=reports.build_player_pdf(team["team_name"], pack, label, d, "athlete"), media_type=PDF, headers=_attachment(f"{player['name']}-report", "pdf"))


@platform_router.get("/team/export/pdf")
async def export_team_pdf(days: Optional[int] = None, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    """The complete squad report: summary + a full section (metrics, insights, charts, every check-in, every GPS session) per player."""
    team = await _admins_team(admin, team_id)
    d, label, _ = _period(days)
    packs = await _team_packs(team, d)
    return Response(content=reports.build_team_pdf(team["team_name"], label, d, packs), media_type=PDF, headers=_attachment(f"{team['team_name']}-team-report", "pdf"))


@platform_router.get("/team/export/excel")
async def export_team_excel(days: Optional[int] = None, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    team = await _admins_team(admin, team_id)
    d, label, _ = _period(days)
    packs = await _team_packs(team, d)
    return Response(content=reports.build_excel(team["team_name"], label, packs), media_type=XLSX, headers=_attachment(f"{team['team_name']}-team-data", "xlsx"))


@platform_router.get("/team/player/{player_id}/export/pdf")
async def export_player_pdf(player_id: str, days: Optional[int] = None, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    team = await _admins_team(admin, team_id)
    d, label, _ = _period(days)
    pack = (await _team_packs(team, d, only_player_id=player_id))[0]
    return Response(content=reports.build_player_pdf(team["team_name"], pack, label, d, "coach"), media_type=PDF, headers=_attachment(f"{pack['name']}-report", "pdf"))


@platform_router.get("/team/player/{player_id}/export/excel")
async def export_player_excel(player_id: str, days: Optional[int] = None, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    team = await _admins_team(admin, team_id)
    d, label, _ = _period(days)
    pack = (await _team_packs(team, d, only_player_id=player_id))[0]
    return Response(content=reports.build_excel(pack["name"], label, [pack]), media_type=XLSX, headers=_attachment(f"{pack['name']}-data", "xlsx"))


@platform_router.get("/team/gps/export/pdf")
async def export_gps_pdf(player_id: str, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    team = await _admins_team(admin, team_id)
    analysis = await gps_analysis(player_id=player_id, team_id=team["id"], admin=admin)
    pdf = export_utils.generate_gps_pdf(team["team_name"], analysis["player_name"], analysis["sessions"], analysis["correlations"])
    return Response(content=pdf, media_type="application/pdf",
                     headers={"Content-Disposition": f'attachment; filename="{analysis["player_name"]}-gps.pdf"'})


# ================= Check-ins: individual (Athlete) =================
async def _insert_checkin(doc: dict):
    """Only a genuine duplicate means 'already submitted'. Anything else used to be reported with
    the same message, which hid the real problem (a stale unique index rejecting other players)."""
    try:
        await _db.checkins_v2.insert_one(dict(doc))
    except DuplicateKeyError as e:
        logger.warning("Check-in insert rejected as duplicate (%s): %s", doc.get("context"), e.details or e)
        raise HTTPException(409, "You've already submitted a check-in for today.")
    except Exception:
        logger.exception("Check-in insert failed")
        raise HTTPException(500, "Could not save your check-in. Please try again.")


@platform_router.post("/checkin")
async def submit_individual_checkin(payload: CheckInPayload, athlete: dict = Depends(get_current_athlete)):
    _validate_checkin(payload)
    today = _today_str()
    if await _db.checkins_v2.find_one({"athlete_id": athlete["id"], "context": "individual", "date": today}):
        raise HTTPException(409, "You've already submitted a check-in for today.")
    doc = payload.model_dump()
    doc.update({"id": str(uuid.uuid4()), "context": "individual", "athlete_id": athlete["id"],
                "athlete_name": athlete["name"], "date": today, "load": _load_from_payload(payload),
                "created_at": _now_utc().isoformat()})
    await _insert_checkin(doc)
    doc.pop("_id", None)
    return doc


@platform_router.get("/checkin/mine")
async def my_individual_checkins(limit: int = 60, athlete: dict = Depends(get_current_athlete)):
    rows = await _db.checkins_v2.find(
        {"athlete_id": athlete["id"], "context": "individual"}, {"_id": 0}
    ).sort("date", -1).to_list(min(limit, 200))
    return {"checkins": rows, "today": _today_str()}


@platform_router.patch("/checkin/{checkin_id}")
async def edit_individual_checkin(checkin_id: str, payload: CheckInPayload, athlete: dict = Depends(get_current_athlete)):
    _validate_checkin(payload)
    existing = await _db.checkins_v2.find_one({"id": checkin_id, "athlete_id": athlete["id"], "context": "individual"})
    if not existing:
        raise HTTPException(404, "Check-in not found")
    updates = payload.model_dump()
    updates["load"] = _load_from_payload(payload)
    await _db.checkins_v2.update_one({"id": checkin_id}, {"$set": updates})
    existing.update(updates)
    existing.pop("_id", None)
    return existing


@platform_router.delete("/checkin/{checkin_id}")
async def delete_individual_checkin(checkin_id: str, athlete: dict = Depends(get_current_athlete)):
    result = await _db.checkins_v2.delete_one({"id": checkin_id, "athlete_id": athlete["id"], "context": "individual"})
    if result.deleted_count == 0:
        raise HTTPException(404, "Check-in not found")
    return {"message": "Deleted"}


# ================= Check-ins: team athlete (code-based, no account) =================
@platform_router.post("/checkin/team")
async def submit_team_checkin(payload: CheckInPayload, player: dict = Depends(get_current_team_athlete)):
    _validate_checkin(payload)
    today = _today_str()
    if await _db.checkins_v2.find_one({"team_player_id": player["id"], "context": "team", "date": today}):
        raise HTTPException(409, "You've already submitted a check-in for today.")
    doc = payload.model_dump()
    doc.update({"id": str(uuid.uuid4()), "context": "team", "team_id": player["team_id"],
                "team_player_id": player["id"], "player_name": player["name"], "date": today,
                "load": _load_from_payload(payload), "created_at": _now_utc().isoformat()})
    await _insert_checkin(doc)
    doc.pop("_id", None)
    return doc


@platform_router.get("/checkin/team/mine")
async def my_team_checkins(limit: int = 60, player: dict = Depends(get_current_team_athlete)):
    rows = await _db.checkins_v2.find(
        {"team_player_id": player["id"], "context": "team"}, {"_id": 0}
    ).sort("date", -1).to_list(min(limit, 200))
    return {"checkins": rows, "today": _today_str()}


@platform_router.patch("/checkin/team/{checkin_id}")
async def edit_team_checkin(checkin_id: str, payload: CheckInPayload, player: dict = Depends(get_current_team_athlete)):
    _validate_checkin(payload)
    existing = await _db.checkins_v2.find_one({"id": checkin_id, "team_player_id": player["id"], "context": "team"})
    if not existing:
        raise HTTPException(404, "Check-in not found")
    updates = payload.model_dump()
    updates["load"] = _load_from_payload(payload)
    await _db.checkins_v2.update_one({"id": checkin_id}, {"$set": updates})
    existing.update(updates)
    existing.pop("_id", None)
    return existing


@platform_router.delete("/checkin/team/{checkin_id}")
async def delete_team_checkin(checkin_id: str, player: dict = Depends(get_current_team_athlete)):
    result = await _db.checkins_v2.delete_one({"id": checkin_id, "team_player_id": player["id"], "context": "team"})
    if result.deleted_count == 0:
        raise HTTPException(404, "Check-in not found")
    return {"message": "Deleted"}


# ================= Stats (shared math for athlete self-view & admin views) =================
async def _compute_stats(base_query: dict, player_name: str) -> dict:
    today = datetime.strptime(_today_str(), "%Y-%m-%d").date()
    window_start = (today - timedelta(days=41)).strftime("%Y-%m-%d")  # 6 weeks of history for the chart
    query = {**base_query, "date": {"$gte": window_start}}
    rows = await _db.checkins_v2.find(query, {"_id": 0}).to_list(200)
    by_date = {r["date"]: r for r in rows}

    def day(offset_from_today: int) -> str:
        return (today - timedelta(days=offset_from_today)).strftime("%Y-%m-%d")

    daily_series = []
    for i in range(41, -1, -1):  # oldest -> newest
        d = day(i)
        r = by_date.get(d)
        daily_series.append({"date": d, "load": (r.get("load") or 0) if r else 0, "readiness": readiness_score(r)})

    last28 = daily_series[-28:]
    last28_loads = [pt["load"] for pt in last28]
    last7_loads = [pt["load"] for pt in daily_series[-7:]]
    prev7_loads = [pt["load"] for pt in daily_series[-14:-7]]

    nonzero_28 = [x for x in last28_loads if x > 0]
    avg_load = round(sum(nonzero_28) / len(nonzero_28)) if nonzero_28 else 0
    peak_load = max(last28_loads) if last28_loads else 0

    this_week = week_stats(last7_loads)
    prev_week = week_stats(prev7_loads)
    this_week["changePct"] = change_pct(this_week["load"], prev_week["load"])

    chronic_avg = sum(last28_loads) / 28
    acute_avg = sum(last7_loads) / 7
    acwr = round(acute_avg / chronic_avg, 2) if chronic_avg > 0 else None
    acwr_risk = None
    if acwr is not None:
        acwr_risk = "red" if acwr > 1.5 else ("amber" if (acwr >= 1.3 or acwr < 0.8) else "green")

    this_week_readi = [pt["readiness"] for pt in daily_series[-7:] if pt["readiness"] is not None]
    prev_week_readi = [pt["readiness"] for pt in daily_series[-14:-7] if pt["readiness"] is not None]
    readiness_week_avg = round(sum(this_week_readi) / len(this_week_readi)) if this_week_readi else None
    readiness_prev_avg = round(sum(prev_week_readi) / len(prev_week_readi)) if prev_week_readi else None
    readiness_trend = (readiness_week_avg - readiness_prev_avg) if (readiness_week_avg is not None and readiness_prev_avg is not None) else None

    today_row = by_date.get(_today_str())
    return {
        "player_name": player_name,
        "avgLoad": avg_load, "peakLoad": peak_load,
        "weekLoad": this_week["load"], "weekChangePct": this_week["changePct"],
        "monotony": this_week["monotony"], "strain": this_week["strain"], "monotonyRisk": this_week["monotonyRisk"],
        "acwr": acwr, "acwrRisk": acwr_risk,
        "readinessToday": readiness_score(today_row),
        "readinessWeekAvg": readiness_week_avg, "readinessPrevWeekAvg": readiness_prev_avg,
        "readinessTrend": readiness_trend,
        "dailySeries": last28,
        "checkedInToday": today_row is not None,
        "todayCheckin": today_row,
    }


RISK_LEVEL = lambda score: "red" if score >= 50 else ("amber" if score >= 25 else "green")


def _risk_score(stats: dict) -> int:
    """0-100+ composite used to rank players by concern. Combines load-spike risk
    (ACWR), fatigue-accumulation risk (monotony) and today's subjective signals
    (illness, soreness, low readiness). A triage aid, not a medical diagnosis."""
    score = 0
    score += {"red": 40, "amber": 15}.get(stats.get("acwrRisk"), 0)
    score += {"red": 25, "amber": 10}.get(stats.get("monotonyRisk"), 0)
    today = stats.get("todayCheckin")
    if today:
        if today.get("feelingIll"):
            score += 20
        score += (today.get("sorenessSeverity") or 0) * 4
        r = stats.get("readinessToday")
        if r is not None:
            if r < 50:
                score += 15
            elif r < 70:
                score += 5
    return score


@platform_router.get("/stats/team/mine")
async def my_team_stats(player: dict = Depends(get_current_team_athlete)):
    """A team athlete's own load & readiness picture: average/peak/week-total load,
    monotony, strain, ACWR, readiness vs. the previous week, and a daily series to chart."""
    stats = await _compute_stats({"team_player_id": player["id"], "context": "team"}, player["name"])
    stats.pop("todayCheckin", None)  # internal-only field used for risk scoring
    team = await _db.teams.find_one({"id": player["team_id"]}, {"_id": 0})
    pack = (await _team_packs(team, 30, only_player_id=player["id"], audience="athlete"))[0]
    stats.update({"metrics": pack["metrics"], "insights": pack["insights"]})
    return stats


@platform_router.get("/stats/mine")
async def my_individual_stats(athlete: dict = Depends(get_current_athlete)):
    """Same 'My stats' picture team athletes get, for individual athletes (no GPS)."""
    stats = await _compute_stats({"athlete_id": athlete["id"], "context": "individual"}, athlete["name"])
    stats.pop("todayCheckin", None)
    pack = await _individual_pack(athlete, 30, "athlete")
    stats.update({"metrics": pack["metrics"], "insights": pack["insights"]})
    return stats


@platform_router.get("/team/sleep-correlation")
async def team_sleep_correlation(team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    """Sleep hours vs. sleep quality across the whole squad's check-in history,
    for the command centre. Plain Pearson correlation -- no extra dependency,
    just paired (hours, quality) samples where both were actually logged."""
    team = await _admins_team(admin, team_id)
    rows = await _db.checkins_v2.find(
        {"team_id": team["id"], "context": "team", "sleepHours": {"$ne": None}},
        {"_id": 0, "sleepHours": 1, "sleepQuality": 1, "player_name": 1, "date": 1},
    ).sort("date", -1).to_list(1000)
    points = [r for r in rows if r.get("sleepHours") is not None and r.get("sleepQuality")]

    n = len(points)
    correlation = pearson_r([p["sleepHours"] for p in points], [p["sleepQuality"] for p in points])

    buckets = {}
    for p in points:
        b = round(p["sleepHours"])
        buckets.setdefault(b, []).append(p["sleepQuality"])
    bucketed = sorted(
        [{"hours": k, "avgQuality": round(sum(v) / len(v), 2), "count": len(v)} for k, v in buckets.items()],
        key=lambda x: x["hours"],
    )
    return {"points": points, "correlation": correlation, "sampleSize": n, "buckets": bucketed}


@platform_router.get("/team/dashboard")
async def team_dashboard(team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    """The command centre's player-card grid + the data the ranking view sorts on."""
    team = await _admins_team(admin, team_id)
    players = await _db.team_players.find({"team_id": team["id"]}, {"_id": 0}).sort("name", 1).to_list(500)
    today_str = _today_str()
    acked_today = {
        n["team_player_id"] async for n in _db.player_notes.find(
            {"team_id": team["id"], "type": "acknowledgment", "date": today_str}, {"team_player_id": 1}
        )
    }

    out = []
    for p in players:
        entry = {"id": p["id"], "name": p["name"], "contact": p.get("contact", ""),
                  "joined": bool(p.get("claimed_at")), "acknowledgedToday": p["id"] in acked_today}
        if p.get("claimed_at"):
            stats = await _compute_stats({"team_player_id": p["id"], "context": "team"}, p["name"])
            risk = _risk_score(stats)
            today = stats.pop("todayCheckin", None)
            entry.update(stats)
            entry["riskScore"] = risk
            entry["riskLevel"] = RISK_LEVEL(risk)
            if today:
                entry["today"] = {
                    "sleepQuality": today.get("sleepQuality"), "sleepHours": today.get("sleepHours"),
                    "hydration": today.get("hydration"), "motivation": today.get("motivation"),
                    "feelingIll": today.get("feelingIll"), "symptoms": today.get("symptoms", []),
                    "sorenessAreas": today.get("sorenessAreas", []), "sorenessSeverity": today.get("sorenessSeverity", 0),
                }
        else:
            entry.update({"riskScore": None, "riskLevel": None, "checkedInToday": False, "today": None})
        out.append(entry)

    checked_in = sum(1 for a in out if a.get("checkedInToday"))
    flagged = sum(1 for a in out if a.get("riskLevel") == "red" and not a.get("acknowledgedToday"))
    return {"team_name": team["team_name"], "summary": {"total": len(out), "checkedIn": checked_in, "flagged": flagged}, "players": out}


@platform_router.get("/team/player/{player_id}")
async def team_player_detail(player_id: str, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    team = await _admins_team(admin, team_id)
    player = await _db.team_players.find_one({"id": player_id, "team_id": team["id"]}, {"_id": 0})
    if not player:
        raise HTTPException(404, "Player not found")
    if not player.get("claimed_at"):
        return {"player": player, "stats": None, "checkins": []}
    stats = await _compute_stats({"team_player_id": player_id, "context": "team"}, player["name"])
    risk = _risk_score(stats)
    stats["riskScore"] = risk
    stats["riskLevel"] = RISK_LEVEL(risk)
    stats.pop("todayCheckin", None)
    checkins = await _db.checkins_v2.find(
        {"team_player_id": player_id, "context": "team"}, {"_id": 0}
    ).sort("date", -1).to_list(30)
    acked_today = await _db.player_notes.find_one({
        "team_player_id": player_id, "type": "acknowledgment", "date": _today_str(),
    })
    pack = (await _team_packs(team, 30, only_player_id=player_id, audience="coach"))[0]
    return {"player": player, "stats": stats, "checkins": checkins, "acknowledgedToday": bool(acked_today), "today": _today_str(),
            "metrics": pack["metrics"], "insights": pack["insights"]}


@platform_router.delete("/team/player/{player_id}/checkin/{checkin_id}")
async def admin_delete_player_checkin(player_id: str, checkin_id: str, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    """Lets a coach remove a wrong/bad entry a player logged (item 5) — e.g. a
    mis-tap or duplicate. Deleting frees that day up for the player to log again."""
    team = await _admins_team(admin, team_id)
    player = await _db.team_players.find_one({"id": player_id, "team_id": team["id"]})
    if not player:
        raise HTTPException(404, "Player not found")
    result = await _db.checkins_v2.delete_one({"id": checkin_id, "team_player_id": player_id, "context": "team"})
    if result.deleted_count == 0:
        raise HTTPException(404, "Check-in not found")
    return {"message": "Deleted"}


@platform_router.get("/team/day")
async def team_day_view(date: str, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    """Calendar view (item 8): every player's status for one specific day, whether
    they checked in or not, so a coach can browse history day by day."""
    parse_day(date)
    team = await _admins_team(admin, team_id)
    players = await _db.team_players.find({"team_id": team["id"]}, {"_id": 0}).sort("name", 1).to_list(500)
    checkins = await _db.checkins_v2.find(
        {"team_id": team["id"], "context": "team", "date": date}, {"_id": 0}
    ).to_list(500)
    by_player = {c["team_player_id"]: c for c in checkins}
    out = []
    for p in players:
        c = by_player.get(p["id"])
        out.append({
            "player_id": p["id"], "name": p["name"], "joined": bool(p.get("claimed_at")),
            "checkedIn": c is not None, "checkin": c,
        })
    return {"date": date, "team_name": team["team_name"], "players": out}


@platform_router.get("/team/days-with-checkins")
async def team_days_with_checkins(month: str, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    """YYYY-MM -> which days that month have at least one check-in, so the
    calendar can highlight them without the coach having to click through
    every date one at a time."""
    team = await _admins_team(admin, team_id)
    rows = await _db.checkins_v2.find(
        {"team_id": team["id"], "context": "team", "date": {"$regex": f"^{re.escape(month)}"}}, {"date": 1}
    ).to_list(2000)
    return {"days": sorted({r["date"] for r in rows})}


# ---- flag acknowledgment + advice/treatment notes (item 9) ----
class PlayerNotePayload(BaseModel):
    note: str


@platform_router.post("/team/player/{player_id}/acknowledge")
async def acknowledge_flag(player_id: str, payload: PlayerNotePayload, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    if not payload.note.strip():
        raise HTTPException(400, "Add a note on the advice or treatment given before clearing this flag")
    team = await _admins_team(admin, team_id)
    player = await _db.team_players.find_one({"id": player_id, "team_id": team["id"]})
    if not player:
        raise HTTPException(404, "Player not found")
    entry = {"id": str(uuid.uuid4()), "team_id": team["id"], "team_player_id": player_id,
              "date": _today_str(), "type": "acknowledgment", "note": payload.note.strip(),
              "author": admin["email"], "created_at": _now_utc().isoformat()}
    await _db.player_notes.insert_one(dict(entry))
    entry.pop("_id", None)
    return entry


@platform_router.post("/team/player/{player_id}/notes")
async def add_player_note(player_id: str, payload: PlayerNotePayload, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    if not payload.note.strip():
        raise HTTPException(400, "Enter a note")
    team = await _admins_team(admin, team_id)
    player = await _db.team_players.find_one({"id": player_id, "team_id": team["id"]})
    if not player:
        raise HTTPException(404, "Player not found")
    entry = {"id": str(uuid.uuid4()), "team_id": team["id"], "team_player_id": player_id,
              "date": _today_str(), "type": "note", "note": payload.note.strip(),
              "author": admin["email"], "created_at": _now_utc().isoformat()}
    await _db.player_notes.insert_one(dict(entry))
    entry.pop("_id", None)
    return entry


@platform_router.get("/team/player/{player_id}/notes")
async def list_player_notes(player_id: str, team_id: Optional[str] = None, admin: dict = Depends(get_current_admin)):
    team = await _admins_team(admin, team_id)
    rows = await _db.player_notes.find(
        {"team_player_id": player_id, "team_id": team["id"]}, {"_id": 0}
    ).sort("created_at", -1).to_list(200)
    return {"notes": rows}


# ================= Hidden Super Admin (moderation safety net) =================
@platform_router.post("/superadmin/login")
async def superadmin_login(payload: SuperAdminLoginPayload):
    email = norm_email(payload.email)
    sa = await _db.superadmins.find_one({"email": email})
    if not sa or not _verify_password(payload.password, sa["password_hash"]):
        raise HTTPException(401, "Incorrect email or password")
    token = make_token(sa["id"], "superadmin", days=7)
    return {"token": token}


@platform_router.get("/superadmin/athletes")
async def superadmin_list_athletes(sa: dict = Depends(get_current_superadmin)):
    rows = await _db.athletes.find({}, _PRIVATE_FIELDS).sort("created_at", -1).to_list(2000)
    return {"athletes": rows}


@platform_router.delete("/superadmin/athletes/{athlete_id}")
async def superadmin_delete_athlete(athlete_id: str, sa: dict = Depends(get_current_superadmin)):
    athlete = await _db.athletes.find_one({"id": athlete_id})
    if not athlete:
        raise HTTPException(404, "Not found")
    await _delete_athlete_account(athlete)
    return {"message": "Removed"}


@platform_router.get("/superadmin/admins")
async def superadmin_list_admins(sa: dict = Depends(get_current_superadmin)):
    rows = await _db.admins.find({}, _PRIVATE_FIELDS).sort("created_at", -1).to_list(2000)
    team_ids = list({tid for r in rows for tid in (r.get("team_ids") or [])})
    names = {}
    if team_ids:
        async for t in _db.teams.find({"id": {"$in": team_ids}}, {"_id": 0, "id": 1, "team_name": 1}):
            names[t["id"]] = t["team_name"]
    for r in rows:
        r["teamNames"] = [names.get(tid, "Unknown") for tid in (r.get("team_ids") or [])]
    return {"admins": rows}


@platform_router.delete("/superadmin/admins/{admin_id}")
async def superadmin_delete_admin(admin_id: str, sa: dict = Depends(get_current_superadmin)):
    admin = await _db.admins.find_one({"id": admin_id})
    if not admin:
        raise HTTPException(404, "Not found")
    await _delete_admin_account(admin)
    return {"message": "Removed"}


@platform_router.get("/superadmin/teams")
async def superadmin_list_teams(sa: dict = Depends(get_current_superadmin)):
    rows = await _db.teams.find({}, {"_id": 0}).sort("created_at", -1).to_list(2000)
    for t in rows:
        t["rosterCount"] = await _db.team_players.count_documents({"team_id": t["id"]})
    return {"teams": rows}


@platform_router.get("/superadmin/teams/{team_id}/roster")
async def superadmin_team_roster(team_id: str, sa: dict = Depends(get_current_superadmin)):
    team = await _db.teams.find_one({"id": team_id}, {"_id": 0})
    if not team:
        raise HTTPException(404, "Team not found")
    players = await _db.team_players.find({"team_id": team_id}, {"_id": 0}).sort("name", 1).to_list(500)
    for p in players:
        p["joined"] = bool(p.get("claimed_at"))
    return {"team": team, "players": players}


@platform_router.delete("/superadmin/teams/{team_id}")
async def superadmin_delete_team(team_id: str, sa: dict = Depends(get_current_superadmin)):
    """Cascade-deletes the team: roster, all its check-ins and GPS sessions, and
    unlinks it from every admin who had access. Cannot be undone."""
    team = await _db.teams.find_one({"id": team_id})
    if not team:
        raise HTTPException(404, "Team not found")
    await _purge_team(team_id)
    return {"message": f"{team['team_name']} and all its data were removed."}
