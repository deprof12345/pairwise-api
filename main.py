from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import secrets
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field


# ==============================================================================
# Configuration & Storage Setup
# ==============================================================================

APP_SECRET = os.environ.get("PAIRWISE_SECRET_KEY", "pairwise-dev-secret-change-in-prod")
BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

PLAN_RULES: dict[str, dict[str, Any]] = {
    "free": {
        "name": "Pairwise Starter",
        "price_monthly": 0.0,
        "price_ngn": 0,
        "daily_likes_limit": 10,
        "max_photos": 3,
        "video_calls_allowed": False,
    },
    "plus": {
        "name": "Pairwise Plus",
        "price_monthly": 14.99,
        "price_ngn": 5000,
        "daily_likes_limit": None,  # Unlimited
        "max_photos": 5,
        "video_calls_allowed": True,
    },
    "gold": {
        "name": "Pairwise Gold",
        "price_monthly": 24.99,
        "price_ngn": 15000,
        "daily_likes_limit": None,  # Unlimited
        "max_photos": 6,
        "video_calls_allowed": True,
    },
}

DEFAULT_TRAITS: dict[str, float] = {
    "warmth": 0.85,
    "curiosity": 0.85,
    "adventure": 0.72,
    "calm": 0.82,
}


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def today_utc_str() -> str:
    """Return current UTC date as YYYY-MM-DD."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def refresh_daily_likes(user: dict[str, Any]) -> None:
    """Reset daily like usage when the UTC calendar day changes."""
    today = today_utc_str()
    if user.get("last_like_date") != today:
        user["last_like_date"] = today
        user["daily_likes_used"] = 0


def hash_password(password: str, salt: str | None = None) -> str:
    """Hash a password with PBKDF2-HMAC-SHA256 and a random salt."""
    active_salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        active_salt.encode("utf-8"),
        120_000,
    ).hex()
    return f"{active_salt}${digest}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a 'salt$digest' hash."""
    try:
        salt, expected_digest = stored_hash.split("$", 1)
    except ValueError:
        return False
    candidate = hash_password(password, salt=salt).split("$", 1)[1]
    return hmac.compare_digest(candidate, expected_digest)


def create_session_token(user_id: str) -> str:
    """Create a lightweight signed token for demo/local sessions."""
    payload = json.dumps({"sub": user_id, "nonce": secrets.token_hex(8)}).encode("utf-8")
    encoded_payload = base64.urlsafe_b64encode(payload).decode("utf-8")
    signature = hmac.new(
        APP_SECRET.encode("utf-8"),
        encoded_payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{encoded_payload}.{signature}"


def decode_session_token(token: str) -> str | None:
    """Validate signature and return user_id if valid."""
    try:
        encoded_payload, signature = token.split(".", 1)
        expected_sig = hmac.new(
            APP_SECRET.encode("utf-8"),
            encoded_payload.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(signature, expected_sig):
            return None
        decoded = json.loads(base64.urlsafe_b64decode(encoded_payload.encode("utf-8")).decode("utf-8"))
        return decoded.get("sub")
    except Exception:
        return None


# ==============================================================================
# Pydantic Schemas
# ==============================================================================

class RegisterRequest(BaseModel):
    full_name: str = Field(..., min_length=1, max_length=120)
    age: int = Field(..., ge=18, le=120)
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=6, max_length=128)
    gender: str = Field(default="Non-binary", max_length=40)
    city: str = Field(default="Antwerp", max_length=120)


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=1, max_length=128)


class ProfileUpdateRequest(BaseModel):
    full_name: str | None = Field(default=None, min_length=1, max_length=120)
    age: int | None = Field(default=None, ge=18, le=120)
    gender: str | None = Field(default=None, max_length=40)
    city: str | None = Field(default=None, max_length=120)
    distance_km: float | None = Field(default=None, ge=0.0, le=500.0)
    role_title: str | None = Field(default=None, max_length=120)
    relationship_intent: str | None = Field(default=None, max_length=80)
    bio: str | None = Field(default=None, max_length=1000)
    interests: list[str] | None = None
    traits: dict[str, float] | None = None


class PreferenceFilterRequest(BaseModel):
    min_age: int = Field(default=18, ge=18, le=120)
    max_age: int = Field(default=65, ge=18, le=120)
    max_distance_km: float = Field(default=25.0, ge=1.0, le=500.0)
    intent: str = Field(default="any")
    interested_in: str = Field(default="Everyone")
    ai_lifestyle_weight: float = Field(default=0.70, ge=0.0, le=1.0)
    dealbreaker_tag: str = Field(default="")
    sort_by: Literal["ai_desc", "distance_asc", "age_asc"] = "ai_desc"


class SwipeRequest(BaseModel):
    target_id: str = Field(..., min_length=1)
    direction: Literal["like", "pass", "spark"]
    opening_note: str | None = None


class ChatMessageRequest(BaseModel):
    text: str = Field(default="", max_length=2000)
    photo_url: str | None = None


class CheckoutRequest(BaseModel):
    plan_tier: Literal["free", "plus", "gold"]
    promo_code: str | None = None


class VideoCallStartRequest(BaseModel):
    match_id: str = Field(..., min_length=1)


# ==============================================================================
# In-Memory Store (Seeded with Demo User & Candidates)
# ==============================================================================

def build_seed_store() -> dict[str, Any]:
    """Create initial users, candidate profiles, matches, and billing receipts."""
    demo_user_id = "u-elena"
    users: dict[str, dict[str, Any]] = {
        demo_user_id: {
            "id": demo_user_id,
            "email": "elena@pairwise.demo",
            "password_hash": hash_password("pairwise2026"),
            "full_name": "Elena Vance",
            "age": 29,
            "gender": "Woman",
            "city": "Antwerp",
            "distance_km": 0.0,
            "role_title": "Editorial Art Director",
            "relationship_intent": "Long-term relationship",
            "bio": "Curating warm visual stories by day, exploring specialty coffee shops and evening film screenings by night.",
            "interests": ["Art-House Film", "Pour-Over Coffee", "Cycling", "Vintage Books"],
            "traits": {"warmth": 0.91, "curiosity": 0.90, "adventure": 0.72, "calm": 0.84},
            "photos": [],
            "plan_tier": "free",
            "daily_likes_used": 0,
            "last_like_date": today_utc_str(),
            "will_match_back": True,
        }
    }

    candidates: list[dict[str, Any]] = [
        {
            "id": "p-1",
            "full_name": "Clara Vermeulen",
            "age": 28,
            "gender": "Woman",
            "city": "Zurenborg, Antwerp",
            "distance_km": 4.0,
            "role_title": "Architectural Researcher",
            "relationship_intent": "Long-term relationship",
            "bio": "Looking for someone who enjoys slow Sunday markets, art-house cinemas, and debating whether sourdough ever truly gets better.",
            "interests": ["Art-House Film", "Sourdough", "Cycling", "Architecture"],
            "traits": {"warmth": 0.90, "curiosity": 0.92, "adventure": 0.68, "calm": 0.82},
            "photos": [],
            "will_match_back": True,
        },
        {
            "id": "p-2",
            "full_name": "Jonas Peeters",
            "age": 31,
            "gender": "Man",
            "city": "Sint-Andries, Antwerp",
            "distance_km": 6.0,
            "role_title": "Botanical Illustrator",
            "relationship_intent": "Thoughtful dating",
            "bio": "Half my week is spent sketching ferns and half trying new pour-over ratios. Always down for an unplanned walk along the Scheldt.",
            "interests": ["Pour-Over Coffee", "Sketching", "Indie Folk", "Botany"],
            "traits": {"warmth": 0.85, "curiosity": 0.88, "adventure": 0.60, "calm": 0.90},
            "photos": [],
            "will_match_back": False,
        },
        {
            "id": "p-3",
            "full_name": "Nadia Benali",
            "age": 27,
            "gender": "Woman",
            "city": "Eilandje, Antwerp",
            "distance_km": 8.0,
            "role_title": "Product Designer",
            "relationship_intent": "Long-term relationship",
            "bio": "Collecting vintage paperbacks and searching for the city's best cardamom buns. Warm humor and curiosity go a long way.",
            "interests": ["Vintage Books", "Pastry Hunting", "Design", "Running"],
            "traits": {"warmth": 0.94, "curiosity": 0.86, "adventure": 0.78, "calm": 0.75},
            "photos": [],
            "will_match_back": True,
        },
        {
            "id": "p-4",
            "full_name": "Lukas De Vries",
            "age": 30,
            "gender": "Man",
            "city": "Berchem, Antwerp",
            "distance_km": 11.0,
            "role_title": "Acoustic Sound Engineer",
            "relationship_intent": "Long-term relationship",
            "bio": "Spend evenings dialing in warm analog mixes or cooking big pots of stew for friends. Easygoing, attentive, and curious.",
            "interests": ["Vinyl & Hi-Fi", "Home Cooking", "Jazz", "Board Games"],
            "traits": {"warmth": 0.88, "curiosity": 0.81, "adventure": 0.55, "calm": 0.92},
            "photos": [],
            "will_match_back": True,
        },
    ]

    for cand in candidates:
        users[cand["id"]] = cand

    return {
        "users": users,
        "candidate_ids": [c["id"] for c in candidates],
        "swipes_by_user": defaultdict(dict),  # user_id -> {target_id: direction}
        "matches": [],  # list of match dicts
        "receipts_by_user": defaultdict(list),
    }


STORE = build_seed_store()


# ==============================================================================
# Real-Time WebSocket Connection Manager (Chat & Video Signaling)
# ==============================================================================

class MatchRoomManager:
    """Manages connected WebSocket clients per match room."""

    def __init__(self) -> None:
        self.rooms: dict[str, list[WebSocket]] = defaultdict(list)

    async def connect(self, room_id: str, websocket: WebSocket) -> None:
        await websocket.accept()
        self.rooms[room_id].append(websocket)

    def disconnect(self, room_id: str, websocket: WebSocket) -> None:
        if websocket in self.rooms[room_id]:
            self.rooms[room_id].remove(websocket)
        if not self.rooms[room_id]:
            self.rooms.pop(room_id, None)

    async def broadcast(self, room_id: str, payload: dict[str, Any], sender: WebSocket | None = None) -> None:
        stale: list[WebSocket] = []
        for client in list(self.rooms.get(room_id, [])):
            if client is sender:
                continue
            try:
                await client.send_json(payload)
            except Exception:
                stale.append(client)
        for dead in stale:
            self.disconnect(room_id, dead)


room_manager = MatchRoomManager()


# ==============================================================================
# Helper Functions (Auth, AI Scorer, Match Lookup)
# ==============================================================================

def get_current_user(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """
    Resolve Bearer token from Authorization header.
    Falls back to the demo user when no header is supplied so local testing is frictionless.
    """
    if not authorization:
        user = STORE["users"]["u-elena"]
        refresh_daily_likes(user)
        return user

    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Authorization header")

    user_id = decode_session_token(token.strip())
    if not user_id or user_id not in STORE["users"]:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired session token")

    user = STORE["users"][user_id]
    refresh_daily_likes(user)
    return user


def sanitize_user(user: dict[str, Any]) -> dict[str, Any]:
    """Return user fields safe for API responses (never expose password_hash)."""
    return {k: v for k, v in user.items() if k != "password_hash"}


def cosine_similarity(vec_a: dict[str, float], vec_b: dict[str, float]) -> float:
    """Compute cosine similarity between two trait dictionaries."""
    shared_keys = set(vec_a.keys()) & set(vec_b.keys())
    if not shared_keys:
        return 0.75
    dot = sum(float(vec_a[k]) * float(vec_b[k]) for k in shared_keys)
    norm_a = math.sqrt(sum(float(vec_a[k]) ** 2 for k in shared_keys)) or 1.0
    norm_b = math.sqrt(sum(float(vec_b[k]) ** 2 for k in shared_keys)) or 1.0
    return max(0.0, min(1.0, dot / (norm_a * norm_b)))


def score_candidate_for_user(user: dict[str, Any], candidate: dict[str, Any], prefs: PreferenceFilterRequest) -> dict[str, Any]:
    """Evaluate preference eligibility and compute AI compatibility score + icebreaker."""
    age_ok = prefs.min_age <= candidate["age"] <= prefs.max_age
    dist_ok = float(candidate.get("distance_km", 5.0)) <= prefs.max_distance_km
    gender_ok = prefs.interested_in == "Everyone" or candidate.get("gender") == prefs.interested_in

    cand_interests = candidate.get("interests", [])
    cand_lower = {item.lower() for item in cand_interests}
    dealbreaker = prefs.dealbreaker_tag.strip().lower()
    dealbreaker_hit = bool(dealbreaker) and any(dealbreaker in tag for tag in cand_lower)

    eligible = age_ok and dist_ok and gender_ok and not dealbreaker_hit

    trait_sim = cosine_similarity(
        user.get("traits", DEFAULT_TRAITS),
        candidate.get("traits", DEFAULT_TRAITS),
    )

    user_lower = {item.lower() for item in user.get("interests", [])}
    shared_interests = [item for item in cand_interests if item.lower() in user_lower]
    union_count = len(user_lower | cand_lower) or 1
    interest_overlap = len(shared_interests) / union_count

    intent_aligned = prefs.intent != "any" and candidate.get("relationship_intent") == prefs.intent
    intent_score = 1.0 if intent_aligned else 0.55

    ai_w = prefs.ai_lifestyle_weight
    int_w = (1.0 - ai_w) * 0.75
    intent_w = (1.0 - ai_w) * 0.25

    raw = (trait_sim * ai_w) + (interest_overlap * int_w) + (intent_score * intent_w)
    ai_score = min(99, max(54, round(raw * 100)))

    first_name = candidate["full_name"].split(" ")[0]
    if shared_interests:
        starter = f"Hey {first_name}! I noticed we both love {shared_interests[0]} — what's your favorite spot for it?"
    else:
        starter = f"Hey {first_name}! Your bio from {candidate.get('city', 'around town')} stood out — how's your week going?"

    return {
        "eligible": eligible,
        "ai_score": ai_score,
        "cosine_pct": round(trait_sim * 100),
        "shared_interests": shared_interests,
        "intent_aligned": intent_aligned,
        "icebreaker": starter,
    }


def find_match_by_id(match_id: str) -> dict[str, Any]:
    """Look up a match or raise 404."""
    for match in STORE["matches"]:
        if match["id"] == match_id:
            return match
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Match not found")


# ==============================================================================
# FastAPI Application & Routes
# ==============================================================================

app = FastAPI(title="Pairwise API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")


@app.get("/")
def health_check() -> dict[str, Any]:
    """Health check endpoint."""
    return {
        "service": "pairwise-api",
        "status": "ok",
        "timestamp": utc_now_iso(),
    }


# --- Authentication & Account ---

@app.post("/api/auth/register", status_code=status.HTTP_201_CREATED)
def register_user(payload: RegisterRequest) -> dict[str, Any]:
    """Register a new Pairwise member account."""
    normalized_email = payload.email.strip().lower()
    for existing in STORE["users"].values():
        if existing["email"].lower() == normalized_email:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email is already registered")

    user_id = f"u-{uuid.uuid4().hex[:10]}"
    new_user = {
        "id": user_id,
        "email": normalized_email,
        "password_hash": hash_password(payload.password),
        "full_name": payload.full_name.strip(),
        "age": payload.age,
        "gender": payload.gender.strip(),
        "city": payload.city.strip(),
        "distance_km": 0.0,
        "role_title": "Pairwise Member",
        "relationship_intent": "Long-term relationship",
        "bio": "",
        "interests": [],
        "traits": dict(DEFAULT_TRAITS),
        "photos": [],
        "plan_tier": "free",
        "daily_likes_used": 0,
        "last_like_date": today_utc_str(),
        "will_match_back": True,
    }
    STORE["users"][user_id] = new_user
    token = create_session_token(user_id)
    return {"access_token": token, "token_type": "bearer", "user": sanitize_user(new_user)}


@app.post("/api/auth/login")
def login_user(payload: LoginRequest) -> dict[str, Any]:
    """Authenticate an existing user and issue a session token."""
    normalized_email = payload.email.strip().lower()
    matched_user = next(
        (u for u in STORE["users"].values() if u["email"].lower() == normalized_email),
        None,
    )
    if not matched_user or not verify_password(payload.password, matched_user["password_hash"]):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password")

    refresh_daily_likes(matched_user)
    token = create_session_token(matched_user["id"])
    return {"access_token": token, "token_type": "bearer", "user": sanitize_user(matched_user)}


@app.get("/api/profile/me")
def read_my_profile(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    """Return the authenticated user's profile and active plan rules."""
    plan_info = PLAN_RULES[user["plan_tier"]]
    return {
        "user": sanitize_user(user),
        "plan": plan_info,
    }


@app.put("/api/profile/me")
def update_my_profile(
    payload: ProfileUpdateRequest,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    """Update profile fields, interests, and trait vectors."""
    updates = payload.model_dump(exclude_none=True)
    for key, value in updates.items():
        user[key] = value
    return {"user": sanitize_user(user)}


# --- Profile Photo Upload & Storage ---

@app.post("/api/photos/upload", status_code=status.HTTP_201_CREATED)
async def upload_profile_photo(
    file: UploadFile = File(...),
    make_primary: bool = Form(default=False),
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    """Save an uploaded image to local storage and attach a storage record to the user."""
    plan_rules = PLAN_RULES[user["plan_tier"]]
    max_photos = plan_rules["max_photos"]

    if len(user["photos"]) >= max_photos:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Photo limit ({max_photos}) reached for {plan_rules['name']}. Upgrade plan for more storage.",
        )

    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only image files are supported")

    raw_bytes = await file.read()
    if not raw_bytes or len(raw_bytes) > 8 * 1024 * 1024:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Image must be between 1 byte and 8 MB")

    safe_name = Path(file.filename or "photo.jpg").name.replace(" ", "_")
    photo_id = f"ph-{uuid.uuid4().hex[:10]}"
    disk_filename = f"{user['id']}_{photo_id}_{safe_name}"
    disk_path = UPLOAD_DIR / disk_filename
    disk_path.write_bytes(raw_bytes)

    should_be_primary = make_primary or len(user["photos"]) == 0
    if should_be_primary:
        for existing_photo in user["photos"]:
            existing_photo["is_primary"] = False

    photo_record = {
        "id": photo_id,
        "filename": safe_name,
        "storage_key": f"s3://pairwise-media/{user['id']}/{disk_filename}",
        "url": f"/uploads/{disk_filename}",
        "size_bytes": len(raw_bytes),
        "is_primary": should_be_primary,
        "uploaded_at": utc_now_iso(),
    }
    user["photos"].append(photo_record)
    return {"photo": photo_record, "photos": user["photos"]}


@app.post("/api/photos/{photo_id}/primary")
def set_primary_photo(
    photo_id: str,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    """Mark one of the user's stored photos as the primary avatar."""
    found = False
    for photo in user["photos"]:
        photo["is_primary"] = photo["id"] == photo_id
        if photo["is_primary"]:
            found = True
    if not found:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Photo not found")
    return {"photos": user["photos"]}


@app.delete("/api/photos/{photo_id}")
def delete_profile_photo(
    photo_id: str,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    """Delete a stored profile photo and reassign primary if needed."""
    remaining: list[dict[str, Any]] = []
    removed_photo: dict[str, Any] | None = None

    for photo in user["photos"]:
        if photo["id"] == photo_id:
            removed_photo = photo
        else:
            remaining.append(photo)

    if not removed_photo:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Photo not found")

    disk_name = removed_photo["storage_key"].rsplit("/", 1)[-1]
    disk_path = UPLOAD_DIR / disk_name
    if disk_path.exists():
        disk_path.unlink(missing_ok=True)

    if remaining and not any(p["is_primary"] for p in remaining):
        remaining[0]["is_primary"] = True

    user["photos"] = remaining
    return {"deleted": photo_id, "photos": user["photos"]}


# --- AI & Preference Recommendations + Swipes ---

@app.post("/api/recommendations/rank")
def rank_candidates(
    prefs: PreferenceFilterRequest,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    """Filter candidates by user preferences and rank them with AI compatibility scoring."""
    swiped_map = STORE["swipes_by_user"][user["id"]]

    results: list[dict[str, Any]] = []
    for cand_id in STORE["candidate_ids"]:
        if cand_id in swiped_map or cand_id == user["id"]:
            continue
        candidate = STORE["users"].get(cand_id)
        if not candidate:
            continue

        evaluation = score_candidate_for_user(user, candidate, prefs)
        if not evaluation["eligible"]:
            continue

        results.append({
            "profile": sanitize_user(candidate),
            "ai_score": evaluation["ai_score"],
            "cosine_pct": evaluation["cosine_pct"],
            "shared_interests": evaluation["shared_interests"],
            "intent_aligned": evaluation["intent_aligned"],
            "icebreaker": evaluation["icebreaker"],
        })

    if prefs.sort_by == "distance_asc":
        results.sort(key=lambda item: float(item["profile"].get("distance_km", 10.0)))
    elif prefs.sort_by == "age_asc":
        results.sort(key=lambda item: int(item["profile"]["age"]))
    else:
        results.sort(key=lambda item: int(item["ai_score"]), reverse=True)

    return {"count": len(results), "candidates": results}


@app.post("/api/swipes")
def record_swipe(
    payload: SwipeRequest,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    """Record a like, pass, or spark swipe and create a mutual match when applicable."""
    target = STORE["users"].get(payload.target_id)
    if not target:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Target profile not found")

    limit = PLAN_RULES[user["plan_tier"]]["daily_likes_limit"]
    if payload.direction in ("like", "spark"):
        if limit is not None and user["daily_likes_used"] >= limit:
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail=f"Daily like limit ({limit}) reached on {PLAN_RULES[user['plan_tier']]['name']}.",
            )
        user["daily_likes_used"] += 1

    STORE["swipes_by_user"][user["id"]][payload.target_id] = payload.direction

    created_match: dict[str, Any] | None = None
    if payload.direction in ("like", "spark") and target.get("will_match_back", True):
        existing_match = next(
            (m for m in STORE["matches"] if set(m["member_ids"]) == {user["id"], target["id"]}),
            None,
        )
        if existing_match:
            created_match = existing_match
            if payload.opening_note and payload.opening_note.strip():
                existing_match["messages"].append({
                    "id": f"msg-{uuid.uuid4().hex[:8]}",
                    "sender_id": user["id"],
                    "text": payload.opening_note.strip(),
                    "photo_url": None,
                    "sent_at": utc_now_iso(),
                })
        else:
            score_info = score_candidate_for_user(user, target, PreferenceFilterRequest())
            initial_messages = [
                {
                    "id": f"msg-{uuid.uuid4().hex[:8]}",
                    "sender_id": target["id"],
                    "text": f"Hey {user['full_name'].split(' ')[0]}! Glad we matched on Pairwise.",
                    "photo_url": None,
                    "sent_at": utc_now_iso(),
                }
            ]
            if payload.opening_note and payload.opening_note.strip():
                initial_messages.append({
                    "id": f"msg-{uuid.uuid4().hex[:8]}",
                    "sender_id": user["id"],
                    "text": payload.opening_note.strip(),
                    "photo_url": None,
                    "sent_at": utc_now_iso(),
                })

            created_match = {
                "id": f"match-{uuid.uuid4().hex[:8]}",
                "member_ids": [user["id"], target["id"]],
                "partner": sanitize_user(target),
                "ai_score": score_info["ai_score"],
                "matched_at": utc_now_iso(),
                "messages": initial_messages,
            }
            STORE["matches"].insert(0, created_match)

    return {
        "direction": payload.direction,
        "daily_likes_used": user["daily_likes_used"],
        "daily_likes_limit": limit,
        "matched": created_match is not None,
        "match": created_match,
    }


# --- Matches, Chat History & Video Call Gate ---

@app.get("/api/matches")
def list_matches(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    """Return matches involving the current user."""
    user_matches = [m for m in STORE["matches"] if user["id"] in m["member_ids"]]
    return {"count": len(user_matches), "matches": user_matches}


@app.post("/api/matches/{match_id}/messages", status_code=status.HTTP_201_CREATED)
def send_match_message(
    match_id: str,
    payload: ChatMessageRequest,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    """Append a message (and optional photo URL) to a match conversation."""
    match = find_match_by_id(match_id)
    if user["id"] not in match["member_ids"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not a member of this match")

    if not payload.text.strip() and not payload.photo_url:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Message text or photo is required")

    msg = {
        "id": f"msg-{uuid.uuid4().hex[:8]}",
        "sender_id": user["id"],
        "text": payload.text.strip(),
        "photo_url": payload.photo_url,
        "sent_at": utc_now_iso(),
    }
    match["messages"].append(msg)
    return {"message": msg}


@app.post("/api/video-calls/session")
def create_video_call_session(
    payload: VideoCallStartRequest,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    """
    Create a 1-on-1 video call room token.
    Enforces that Starter ($0/mo) does NOT include 1-on-1 video calls.
    """
    plan_rules = PLAN_RULES[user["plan_tier"]]

    if not plan_rules["video_calls_allowed"]:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="1-on-1 video calls are not included in Starter ($0/mo). Upgrade to Pairwise Plus or Gold.",
        )

    match = find_match_by_id(payload.match_id)
    if user["id"] not in match["member_ids"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not a member of this match")

    return {
        "call_id": f"call-{uuid.uuid4().hex[:10]}",
        "match_id": match["id"],
        "plan_tier": user["plan_tier"],
        "quality": "HD 1080p",
        "signaling_ws_path": f"/ws/matches/{match['id']}",
        "created_at": utc_now_iso(),
    }


@app.websocket("/ws/matches/{match_id}")
async def match_websocket(websocket: WebSocket, match_id: str) -> None:
    """
    Real-time WebSocket channel for a match room.
    Broadcasts chat messages, typing indicators, and WebRTC video call signaling events.
    """
    await room_manager.connect(match_id, websocket)
    try:
        while True:
            incoming = await websocket.receive_json()
            event_type = incoming.get("type", "chat_message")
            outbound = {
                "type": event_type,
                "match_id": match_id,
                "payload": incoming.get("payload", incoming),
                "timestamp": utc_now_iso(),
            }
            await room_manager.broadcast(match_id, outbound, sender=websocket)
    except WebSocketDisconnect:
        room_manager.disconnect(match_id, websocket)


# --- Billing & Subscription Gateway (Pre-Paystack) ---

@app.post("/api/billing/checkout")
def checkout_subscription(
    payload: CheckoutRequest,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    """Activate a subscription plan and record a billing receipt (NGN pre-Paystack setup)."""
    plan_info = PLAN_RULES[payload.plan_tier]
    amount_ngn = int(plan_info["price_ngn"])

    promo_applied = False
    if amount_ngn > 0 and payload.promo_code and payload.promo_code.strip().upper() == "PAIR20":
        amount_ngn = int(round(amount_ngn * 0.80))
        promo_applied = True

    user["plan_tier"] = payload.plan_tier
    receipt = {
        "invoice_id": f"inv_{uuid.uuid4().hex[:10]}",
        "plan_tier": payload.plan_tier,
        "plan_name": plan_info["name"],
        "amount": amount_ngn,
        "currency": "NGN",
        "promo_applied": promo_applied,
        "video_calls_allowed": plan_info["video_calls_allowed"],
        "status": "paid" if amount_ngn > 0 else "active",
        "created_at": utc_now_iso(),
    }
    STORE["receipts_by_user"][user["id"]].insert(0, receipt)
    return {
        "plan_tier": user["plan_tier"],
        "plan": plan_info,
        "receipt": receipt,
        "receipts": STORE["receipts_by_user"][user["id"]],
    }


@app.get("/api/billing/receipts")
def get_billing_receipts(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    """Return billing receipts for the current user."""
    return {"receipts": STORE["receipts_by_user"][user["id"]]}
"""
Pairwise Backend API (FastAPI)
----------------------------
Standalone Python backend providing:
- User registration and sign-in with salted password hashing and signed session tokens
- Profile editing and profile photo upload/storage with primary photo selection
- Preference filtering and AI trait/interest compatibility scoring
- Daily UTC like resets and NGN membership checkout with PAIR20 promo support
- Real-time match WebSocket for chat messages, typing indicators, and video call signaling
- Gated 1-on-1 HD video call session creation (Starter ₦0/mo excluded)

Run locally with:
    pip install fastapi "uvicorn[standard]" python-multipart pydantic
    uvicorn main:app --reload --port 8000
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import secrets
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile, WebSocket, WebSocketDisconnect, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field


# ==============================================================================
# Configuration & Storage Setup
# ==============================================================================

APP_SECRET = os.environ.get("PAIRWISE_SECRET_KEY", "pairwise-dev-secret-change-in-prod")
BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

PLAN_RULES: dict[str, dict[str, Any]] = {
    "free": {
        "name": "Pairwise Starter",
        "price_monthly": 0.0,
        "price_ngn": 0,
        "daily_likes_limit": 10,
        "max_photos": 3,
        "video_calls_allowed": False,
    },
    "plus": {
        "name": "Pairwise Plus",
        "price_monthly": 14.99,
        "price_ngn": 5000,
        "daily_likes_limit": None,
        "max_photos": 5,
        "video_calls_allowed": True,
    },
    "gold": {
        "name": "Pairwise Gold",
        "price_monthly": 24.99,
        "price_ngn": 15000,
        "daily_likes_limit": None,
        "max_photos": 6,
        "video_calls_allowed": True,
    },
}

DEFAULT_TRAITS: dict[str, float] = {
    "warmth": 0.85,
    "curiosity": 0.85,
    "adventure": 0.72,
    "calm": 0.82,
}


def utc_now() -> datetime:
    """Return current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return utc_now().isoformat()


def today_utc_date() -> str:
    """Return current UTC date string (YYYY-MM-DD)."""
    return utc_now().strftime("%Y-%m-%d")


def hash_password(password: str, salt: str | None = None) -> str:
    """Hash a password with PBKDF2-HMAC-SHA256 and a random salt."""
    active_salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        active_salt.encode("utf-8"),
        120_000,
    ).hex()
    return f"{active_salt}${digest}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a 'salt$digest' hash."""
    try:
        salt, expected_digest = stored_hash.split("$", 1)
    except ValueError:
        return False
    candidate = hash_password(password, salt=salt).split("$", 1)[1]
    return hmac.compare_digest(candidate, expected_digest)


def create_session_token(user_id: str) -> str:
    """Create a lightweight signed token for sessions."""
    payload = json.dumps({"sub": user_id, "nonce": secrets.token_hex(8)}).encode("utf-8")
    encoded_payload = base64.urlsafe_b64encode(payload).decode("utf-8")
    signature = hmac.new(
        APP_SECRET.encode("utf-8"),
        encoded_payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{encoded_payload}.{signature}"


def decode_session_token(token: str) -> str | None:
    """Validate signature and return user_id if valid."""
    try:
        encoded_payload, signature = token.split(".", 1)
        expected_sig = hmac.new(
            APP_SECRET.encode("utf-8"),
            encoded_payload.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(signature, expected_sig):
            return None
        decoded = json.loads(base64.urlsafe_b64decode(encoded_payload.encode("utf-8")).decode("utf-8"))
        return decoded.get("sub")
    except Exception:
        return None


# ==============================================================================
# Pydantic Schemas
# ==============================================================================

class RegisterRequest(BaseModel):
    full_name: str = Field(..., min_length=1, max_length=120)
    age: int = Field(..., ge=18, le=120)
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=6, max_length=128)
    gender: str = Field(default="Non-binary", max_length=40)
    city: str = Field(default="Antwerp", max_length=120)


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=1, max_length=128)


class ProfileUpdateRequest(BaseModel):
    full_name: str | None = Field(default=None, min_length=1, max_length=120)
    age: int | None = Field(default=None, ge=18, le=120)
    gender: str | None = Field(default=None, max_length=40)
    city: str | None = Field(default=None, max_length=120)
    distance_km: float | None = Field(default=None, ge=0.0, le=500.0)
    role_title: str | None = Field(default=None, max_length=120)
    relationship_intent: str | None = Field(default=None, max_length=80)
    bio: str | None = Field(default=None, max_length=1000)
    interests: list[str] | None = None
    traits: dict[str, float] | None = None


class PreferenceFilterRequest(BaseModel):
    min_age: int = Field(default=18, ge=18, le=120)
    max_age: int = Field(default=65, ge=18, le=120)
    max_distance_km: float = Field(default=25.0, ge=1.0, le=500.0)
    intent: str = Field(default="any")
    interested_in: str = Field(default="Everyone")
    ai_lifestyle_weight: float = Field(default=0.70, ge=0.0, le=1.0)
    dealbreaker_tag: str = Field(default="")
    sort_by: Literal["ai_desc", "distance_asc", "age_asc"] = "ai_desc"


class SwipeRequest(BaseModel):
    target_id: str = Field(..., min_length=1)
    direction: Literal["like", "pass", "spark"]
    opening_note: str | None = None


class ChatMessageRequest(BaseModel):
    text: str = Field(default="", max_length=2000)
    photo_url: str | None = None


class CheckoutRequest(BaseModel):
    plan_tier: Literal["free", "plus", "gold"]
    promo_code: str | None = None


class VideoCallStartRequest(BaseModel):
    match_id: str = Field(..., min_length=1)


# ==============================================================================
# In-Memory Store (Seeded with Demo User & Candidates)
# ==============================================================================

def build_seed_store() -> dict[str, Any]:
    """Create initial users, candidate profiles, matches, and billing receipts."""
    today = today_utc_date()
    demo_user_id = "u-elena"
    users: dict[str, dict[str, Any]] = {
        demo_user_id: {
            "id": demo_user_id,
            "email": "elena@pairwise.demo",
            "password_hash": hash_password("pairwise2026"),
            "full_name": "Elena Vance",
            "age": 29,
            "gender": "Woman",
            "city": "Antwerp",
            "distance_km": 0.0,
            "role_title": "Editorial Art Director",
            "relationship_intent": "Long-term relationship",
            "bio": "Curating warm visual stories by day, exploring specialty coffee shops and evening film screenings by night.",
            "interests": ["Art-House Film", "Pour-Over Coffee", "Cycling", "Vintage Books"],
            "traits": {"warmth": 0.91, "curiosity": 0.90, "adventure": 0.72, "calm": 0.84},
            "photos": [],
            "plan_tier": "free",
            "daily_likes_used": 0,
            "last_like_date": today,
            "will_match_back": True,
        }
    }

    candidates: list[dict[str, Any]] = [
        {
            "id": "p-1",
            "full_name": "Clara Vermeulen",
            "age": 28,
            "gender": "Woman",
            "city": "Zurenborg, Antwerp",
            "distance_km": 4.0,
            "role_title": "Architectural Researcher",
            "relationship_intent": "Long-term relationship",
            "bio": "Looking for someone who enjoys slow Sunday markets, art-house cinemas, and debating whether sourdough ever truly gets better.",
            "interests": ["Art-House Film", "Sourdough", "Cycling", "Architecture"],
            "traits": {"warmth": 0.90, "curiosity": 0.92, "adventure": 0.68, "calm": 0.82},
            "photos": [],
            "will_match_back": True,
        },
        {
            "id": "p-2",
            "full_name": "Jonas Peeters",
            "age": 31,
            "gender": "Man",
            "city": "Sint-Andries, Antwerp",
            "distance_km": 6.0,
            "role_title": "Botanical Illustrator",
            "relationship_intent": "Thoughtful dating",
            "bio": "Half my week is spent sketching ferns and half trying new pour-over ratios. Always down for an unplanned walk along the Scheldt.",
            "interests": ["Pour-Over Coffee", "Sketching", "Indie Folk", "Botany"],
            "traits": {"warmth": 0.85, "curiosity": 0.88, "adventure": 0.60, "calm": 0.90},
            "photos": [],
            "will_match_back": False,
        },
        {
            "id": "p-3",
            "full_name": "Nadia Benali",
            "age": 27,
            "gender": "Woman",
            "city": "Eilandje, Antwerp",
            "distance_km": 8.0,
            "role_title": "Product Designer",
            "relationship_intent": "Long-term relationship",
            "bio": "Collecting vintage paperbacks and searching for the city's best cardamom buns. Warm humor and curiosity go a long way.",
            "interests": ["Vintage Books", "Pastry Hunting", "Design", "Running"],
            "traits": {"warmth": 0.94, "curiosity": 0.86, "adventure": 0.78, "calm": 0.75},
            "photos": [],
            "will_match_back": True,
        },
        {
            "id": "p-4",
            "full_name": "Lukas De Vries",
            "age": 30,
            "gender": "Man",
            "city": "Berchem, Antwerp",
            "distance_km": 11.0,
            "role_title": "Acoustic Sound Engineer",
            "relationship_intent": "Long-term relationship",
            "bio": "Spend evenings dialing in warm analog mixes or cooking big pots of stew for friends. Easygoing, attentive, and curious.",
            "interests": ["Vinyl & Hi-Fi", "Home Cooking", "Jazz", "Board Games"],
            "traits": {"warmth": 0.88, "curiosity": 0.81, "adventure": 0.55, "calm": 0.92},
            "photos": [],
            "will_match_back": True,
        },
    ]

    for cand in candidates:
        users[cand["id"]] = cand

    return {
        "users": users,
        "candidate_ids": [c["id"] for c in candidates],
        "swipes_by_user": defaultdict(dict),
        "matches": [],
        "receipts_by_user": defaultdict(list),
    }


STORE = build_seed_store()


# ==============================================================================
# Real-Time WebSocket Connection Manager (Chat & Video Signaling)
# ==============================================================================

class MatchRoomManager:
    """Manages connected WebSocket clients per match room."""

    def __init__(self) -> None:
        self.rooms: dict[str, list[WebSocket]] = defaultdict(list)

    async def connect(self, room_id: str, websocket: WebSocket) -> None:
        await websocket.accept()
        self.rooms[room_id].append(websocket)

    def disconnect(self, room_id: str, websocket: WebSocket) -> None:
        if websocket in self.rooms[room_id]:
            self.rooms[room_id].remove(websocket)
        if not self.rooms[room_id]:
            self.rooms.pop(room_id, None)

    async def broadcast(self, room_id: str, payload: dict[str, Any], sender: WebSocket | None = None) -> None:
        stale: list[WebSocket] = []
        for client in list(self.rooms.get(room_id, [])):
            if client is sender:
                continue
            try:
                await client.send_json(payload)
            except Exception:
                stale.append(client)
        for dead in stale:
            self.disconnect(room_id, dead)


room_manager = MatchRoomManager()


# ==============================================================================
# Helper Functions (Auth, Daily Reset, AI Scorer, Match Lookup)
# ==============================================================================

def refresh_daily_likes(user: dict[str, Any]) -> None:
    """Reset daily_likes_used when a new UTC day starts."""
    today = today_utc_date()
    if user.get("last_like_date") != today:
        user["last_like_date"] = today
        user["daily_likes_used"] = 0


def get_current_user(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """
    Resolve Bearer token from Authorization header.
    Falls back to the demo user when no header is supplied so local testing is frictionless.
    """
    if not authorization:
        user = STORE["users"]["u-elena"]
        refresh_daily_likes(user)
        return user

    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Authorization header")

    user_id = decode_session_token(token.strip())
    if not user_id or user_id not in STORE["users"]:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired session token")

    user = STORE["users"][user_id]
    refresh_daily_likes(user)
    return user


def sanitize_user(user: dict[str, Any]) -> dict[str, Any]:
    """Return user fields safe for API responses (never expose password_hash)."""
    return {k: v for k, v in user.items() if k != "password_hash"}


def cosine_similarity(vec_a: dict[str, float], vec_b: dict[str, float]) -> float:
    """Compute cosine similarity between two trait dictionaries."""
    shared_keys = set(vec_a.keys()) & set(vec_b.keys())
    if not shared_keys:
        return 0.75
    dot = sum(float(vec_a[k]) * float(vec_b[k]) for k in shared_keys)
    norm_a = math.sqrt(sum(float(vec_a[k]) ** 2 for k in shared_keys)) or 1.0
    norm_b = math.sqrt(sum(float(vec_b[k]) ** 2 for k in shared_keys)) or 1.0
    return max(0.0, min(1.0, dot / (norm_a * norm_b)))


def score_candidate_for_user(
    user: dict[str, Any],
    candidate: dict[str, Any],
    prefs: PreferenceFilterRequest,
) -> dict[str, Any]:
    """Evaluate preference eligibility and compute AI compatibility score + icebreaker."""
    age_ok = prefs.min_age <= candidate["age"] <= prefs.max_age
    dist_ok = float(candidate.get("distance_km", 5.0)) <= prefs.max_distance_km
    gender_ok = prefs.interested_in == "Everyone" or candidate.get("gender") == prefs.interested_in

    cand_interests = candidate.get("interests", [])
    cand_lower = {item.lower() for item in cand_interests}
    dealbreaker = prefs.dealbreaker_tag.strip().lower()
    dealbreaker_hit = bool(dealbreaker) and any(dealbreaker in tag for tag in cand_lower)

    eligible = age_ok and dist_ok and gender_ok and not dealbreaker_hit

    trait_sim = cosine_similarity(
        user.get("traits", DEFAULT_TRAITS),
        candidate.get("traits", DEFAULT_TRAITS),
    )

    user_lower = {item.lower() for item in user.get("interests", [])}
    shared_interests = [item for item in cand_interests if item.lower() in user_lower]
    union_count = len(user_lower | cand_lower) or 1
    interest_overlap = len(shared_interests) / union_count

    intent_aligned = prefs.intent != "any" and candidate.get("relationship_intent") == prefs.intent
    intent_score = 1.0 if intent_aligned else 0.55

    ai_w = prefs.ai_lifestyle_weight
    int_w = (1.0 - ai_w) * 0.75
    intent_w = (1.0 - ai_w) * 0.25

    raw = (trait_sim * ai_w) + (interest_overlap * int_w) + (intent_score * intent_w)
    ai_score = min(99, max(54, round(raw * 100)))

    first_name = candidate["full_name"].split(" ")[0]
    if shared_interests:
        starter = f"Hey {first_name}! I noticed we both love {shared_interests[0]} — what's your favorite spot for it?"
    else:
        starter = f"Hey {first_name}! Your bio from {candidate.get('city', 'around town')} stood out — how's your week going?"

    return {
        "eligible": eligible,
        "ai_score": ai_score,
        "cosine_pct": round(trait_sim * 100),
        "shared_interests": shared_interests,
        "intent_aligned": intent_aligned,
        "icebreaker": starter,
    }


def find_match_by_id(match_id: str) -> dict[str, Any]:
    """Look up a match or raise 404."""
    for match in STORE["matches"]:
        if match["id"] == match_id:
            return match
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Match not found")


# ==============================================================================
# FastAPI Application & Routes
# ==============================================================================

app = FastAPI(title="Pairwise API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")


@app.get("/")
def health_check() -> dict[str, Any]:
    """Health check endpoint."""
    return {
        "service": "pairwise-api",
        "status": "ok",
        "timestamp": utc_now_iso(),
    }


# --- Authentication & Account ---

@app.post("/api/auth/register", status_code=status.HTTP_201_CREATED)
def register_user(payload: RegisterRequest) -> dict[str, Any]:
    """Register a new Pairwise member account."""
    normalized_email = payload.email.strip().lower()
    for existing in STORE["users"].values():
        if existing.get("email", "").lower() == normalized_email:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email is already registered")

    user_id = f"u-{uuid.uuid4().hex[:10]}"
    new_user = {
        "id": user_id,
        "email": normalized_email,
        "password_hash": hash_password(payload.password),
        "full_name": payload.full_name.strip(),
        "age": payload.age,