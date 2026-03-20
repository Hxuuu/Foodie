"""
calendar_client.py — Google Calendar OAuth 2.0 integration.

Handles:
  1. Generating the OAuth authorization URL (sent to user in Telegram)
  2. Exchanging the auth code for tokens (called by oauth_server.py)
  3. Rebuilding Credentials from stored tokens (with auto-refresh)
  4. Fetching calendar events from the past 12 months
  5. Parsing events to extract restaurant dining history

Reservation sources detected:
  - Resy (organizer contains "resy")
  - OpenTable (organizer contains "opentable")
  - Tock (organizer contains "tock")
  - SevenRooms / Reserve (organizer patterns)
  - Generic: events with "reservation", "dinner at", "lunch at" in title + location field
"""

import re
import logging
from datetime import datetime, timedelta, timezone

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build

import database as db
from config import (
    GOOGLE_CLIENT_ID,
    GOOGLE_CLIENT_SECRET,
    GOOGLE_SCOPES,
    OAUTH_REDIRECT_URI,
)

logger = logging.getLogger(__name__)

# ── OAuth client config dict (mirrors what a downloaded client_secret.json contains) ──
CLIENT_CONFIG = {
    "web": {
        "client_id":                GOOGLE_CLIENT_ID,
        "client_secret":            GOOGLE_CLIENT_SECRET,
        "auth_uri":                 "https://accounts.google.com/o/oauth2/auth",
        "token_uri":                "https://oauth2.googleapis.com/token",
        "redirect_uris":            [OAUTH_REDIRECT_URI],
        "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
    }
}


def get_authorization_url(user_id: int) -> str:
    """
    Generate the Google OAuth URL to send to the user.
    The `state` parameter carries the user_id so the callback can identify who authorized.
    """
    flow = Flow.from_client_config(
        CLIENT_CONFIG,
        scopes=GOOGLE_SCOPES,
        redirect_uri=OAUTH_REDIRECT_URI,
    )
    auth_url, _ = flow.authorization_url(
        access_type="offline",      # Request a refresh_token
        include_granted_scopes="true",
        prompt="consent",           # Force consent screen to ensure refresh_token is issued
        state=str(user_id),
    )
    return auth_url


def exchange_code_for_tokens(code: str, state: str) -> int:
    """
    Exchange the authorization code (from Google's redirect) for access + refresh tokens.
    Stores tokens in the database and returns the user_id.
    Called by oauth_server.py after Google redirects to /oauth/callback.
    """
    user_id = int(state)

    flow = Flow.from_client_config(
        CLIENT_CONFIG,
        scopes=GOOGLE_SCOPES,
        redirect_uri=OAUTH_REDIRECT_URI,
        state=state,
    )
    flow.fetch_token(code=code)
    creds = flow.credentials

    db.save_google_tokens(user_id, {
        "access_token":  creds.token,
        "refresh_token": creds.refresh_token,
        "token_uri":     creds.token_uri,
        "client_id":     creds.client_id,
        "client_secret": creds.client_secret,
        "scopes":        list(creds.scopes) if creds.scopes else GOOGLE_SCOPES,
        "expires_at":    creds.expiry.isoformat() if creds.expiry else None,
    })

    logger.info("Google Calendar connected for user %s", user_id)
    return user_id


def _get_credentials(user_id: int) -> Credentials | None:
    """
    Rebuild a google.oauth2.credentials.Credentials object from stored tokens.
    The library handles token refresh automatically on the next API call.
    Returns None if the user hasn't connected their calendar.
    """
    token_data = db.get_google_tokens(user_id)
    if not token_data or not token_data.get("refresh_token"):
        return None

    expiry = None
    if token_data.get("expires_at"):
        try:
            expiry = datetime.fromisoformat(token_data["expires_at"])
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
        except ValueError:
            pass

    creds = Credentials(
        token=token_data["access_token"],
        refresh_token=token_data["refresh_token"],
        token_uri=token_data["token_uri"] or "https://oauth2.googleapis.com/token",
        client_id=token_data["client_id"],
        client_secret=token_data["client_secret"],
        scopes=token_data["scopes"],
        expiry=expiry,
    )
    return creds


# ── Regex & keyword helpers ────────────────────────────────────────────────

# Reservation platform indicators in event organizer/creator emails
PLATFORM_PATTERNS = [
    (re.compile(r"resy", re.I),         "Resy"),
    (re.compile(r"opentable", re.I),    "OpenTable"),
    (re.compile(r"tock", re.I),         "Tock"),
    (re.compile(r"sevenrooms", re.I),   "SevenRooms"),
    (re.compile(r"yelp", re.I),         "Yelp"),
    (re.compile(r"reserve", re.I),      "Reserve"),
]

# Patterns for extracting restaurant names from event titles
TITLE_PATTERNS = [
    # "Resy: Lilia" or "Resy | Lilia"
    re.compile(r"(?:Resy|OpenTable|Tock)[:\|]\s*(.+)", re.I),
    # "Dinner at Lilia" / "Lunch at Don Angie" / "Reservation at ..."
    re.compile(r"(?:dinner|lunch|brunch|reservation|booking)\s+at\s+(.+)", re.I),
    # "Lilia - Reservation" or "Lilia Reservation"
    re.compile(r"^(.+?)\s*[-–]\s*reservation", re.I),
    # "OpenTable Reservation - Lilia"
    re.compile(r"(?:OpenTable|Resy|Tock)\s+reservation\s*[-–]\s*(.+)", re.I),
    # "Lilia (party of 2)" — name before "(party of N)"
    re.compile(r"^(.+?)\s*\(party of \d+\)", re.I),
    # "Lilia (2)" — name before "(N guests)"
    re.compile(r"^(.+?)\s*\(\d+\)$", re.I),
]

# Keywords that indicate an event is likely a restaurant visit
DINING_KEYWORDS = {
    "reservation", "restaurant", "dinner", "lunch", "brunch", "dining",
    "bistro", "resy", "opentable", "tock", "yelp",
}

PRICE_KEYWORD_MAP = {
    "fine dining": "$$$$", "upscale": "$$$", "steakhouse": "$$$",
    "brasserie": "$$$", "bistro": "$$", "casual": "$$",
    "fast casual": "$", "pizza": "$", "diner": "$",
}


def _is_dining_event(event: dict) -> bool:
    """
    Heuristic: return True if this calendar event looks like a dining reservation.
    Checks title keywords, organizer email, and presence of a location field.
    """
    title    = (event.get("summary") or "").lower()
    location = event.get("location") or ""
    organizer_email = (event.get("organizer") or {}).get("email", "").lower()
    description = (event.get("description") or "").lower()

    # Check platform patterns in organizer email
    for pattern, _ in PLATFORM_PATTERNS:
        if pattern.search(organizer_email):
            return True

    # Check title keywords
    if any(kw in title for kw in DINING_KEYWORDS):
        return True

    # Check description keywords
    if any(kw in description for kw in {"your reservation", "your booking", "your table"}):
        return True

    return False


def _extract_restaurant_name(event: dict) -> str | None:
    """
    Try to extract a clean restaurant name from the event title,
    using location as a fallback.
    """
    title    = (event.get("summary") or "").strip()
    location = (event.get("location") or "").strip()

    # Try each title pattern
    for pattern in TITLE_PATTERNS:
        m = pattern.search(title)
        if m:
            name = m.group(1).strip()
            # Clean trailing noise like "- 2 guests" or "(Party of 4)"
            name = re.sub(r"\s*[-–(]\s*\d+\s*(?:guests?|people|persons?)?\s*\)?$", "", name, flags=re.I).strip()
            if name and len(name) > 1:
                return name

    # Fallback: use location (first part before comma, if it looks like a venue)
    if location:
        venue = location.split(",")[0].strip()
        # Skip if it looks like a raw street address
        if not re.match(r"^\d+\s+\w", venue):
            return venue

    # Last resort: use the raw title if it's short enough to be a restaurant name
    if 2 < len(title) < 60 and not any(c.isdigit() for c in title[:4]):
        return title

    return None


def _extract_party_size(event: dict) -> int | None:
    """Extract party size from title or description."""
    text = (event.get("summary") or "") + " " + (event.get("description") or "")
    m = re.search(r"(?:party of|for|,?\s*)(\d+)\s*(?:guests?|people|persons?)?", text, re.I)
    if m:
        n = int(m.group(1))
        if 1 <= n <= 20:
            return n
    # Also match "(2)" pattern in title
    m2 = re.search(r"\((\d+)\)", event.get("summary") or "")
    if m2:
        n = int(m2.group(1))
        if 1 <= n <= 20:
            return n
    return None


def _extract_price_tier(event: dict) -> str:
    """Guess price tier from keywords in event title/description."""
    text = ((event.get("summary") or "") + " " + (event.get("description") or "")).lower()
    for kw, tier in PRICE_KEYWORD_MAP.items():
        if kw in text:
            return tier
    return "$$"  # default moderate


def _event_start_time(event: dict) -> str | None:
    """Return the event's start datetime as an ISO string."""
    start = event.get("start", {})
    return start.get("dateTime") or start.get("date")


# ── Main public functions ─────────────────────────────────────────────────

def fetch_and_import_calendar(user_id: int) -> dict:
    """
    Fetch up to 12 months of calendar events, parse them for restaurant visits,
    and bulk-import them into booking_history.

    Returns a summary dict: {"imported": N, "skipped": M, "errors": [...]}
    """
    creds = _get_credentials(user_id)
    if not creds:
        return {"imported": 0, "skipped": 0, "errors": ["Calendar not connected"]}

    try:
        service = build("calendar", "v3", credentials=creds, cache_discovery=False)
    except Exception as e:
        logger.error("Failed to build calendar service for user %s: %s", user_id, e)
        return {"imported": 0, "skipped": 0, "errors": [str(e)]}

    # Fetch events from the past 12 months
    time_min = (datetime.utcnow() - timedelta(days=365)).isoformat() + "Z"
    time_max = datetime.utcnow().isoformat() + "Z"

    imported = 0
    skipped  = 0
    errors   = []
    page_token = None

    while True:
        try:
            request_kwargs: dict = {
                "calendarId":  "primary",
                "timeMin":     time_min,
                "timeMax":     time_max,
                "maxResults":  250,
                "singleEvents": True,
                "orderBy":     "startTime",
            }
            if page_token:
                request_kwargs["pageToken"] = page_token

            result = service.events().list(**request_kwargs).execute()
            events = result.get("items", [])

            for event in events:
                if event.get("status") == "cancelled":
                    continue
                if not _is_dining_event(event):
                    continue

                name = _extract_restaurant_name(event)
                if not name:
                    skipped += 1
                    continue

                # Skip duplicates (same restaurant from calendar already imported)
                if db.restaurant_already_imported(user_id, name):
                    skipped += 1
                    continue

                price_tier = _extract_price_tier(event)
                booked_at  = _event_start_time(event)

                db.add_booking(
                    user_id=user_id,
                    restaurant=name,
                    cuisine="Unknown",   # cuisine is inferred by AI; not from calendar
                    price_tier=price_tier,
                    source="calendar",
                    booked_at=booked_at,
                )
                imported += 1

            page_token = result.get("nextPageToken")
            if not page_token:
                break

        except Exception as e:
            logger.error("Calendar fetch error for user %s: %s", user_id, e)
            errors.append(str(e))
            break

    # Save updated credentials (in case they were refreshed)
    try:
        if creds.token:
            token_data = db.get_google_tokens(user_id) or {}
            token_data["access_token"] = creds.token
            if creds.expiry:
                token_data["expires_at"] = creds.expiry.isoformat()
            db.save_google_tokens(user_id, token_data)
    except Exception as e:
        logger.warning("Could not save refreshed token for user %s: %s", user_id, e)

    logger.info(
        "Calendar import for user %s: imported=%d, skipped=%d, errors=%d",
        user_id, imported, skipped, len(errors)
    )
    return {"imported": imported, "skipped": skipped, "errors": errors}
