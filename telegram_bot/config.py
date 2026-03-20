"""
config.py — Environment variables and app constants.
All secrets are read from environment variables (never hardcoded).
"""

import os
from dotenv import load_dotenv

load_dotenv()  # Load from .env file if present

# ── API Keys ───────────────────────────────────────────────────────────────
TELEGRAM_TOKEN        = os.environ["TELEGRAM_TOKEN"]         # BotFather token
ANTHROPIC_API_KEY     = os.environ["ANTHROPIC_API_KEY"]      # Anthropic Console
GOOGLE_PLACES_API_KEY = os.environ["GOOGLE_PLACES_API_KEY"]  # Google Cloud → Places API (New)

# ── Google OAuth (for Google Calendar) ────────────────────────────────────
# Create at console.cloud.google.com → APIs & Services → Credentials → OAuth 2.0 Client IDs
GOOGLE_CLIENT_ID      = os.environ["GOOGLE_CLIENT_ID"]
GOOGLE_CLIENT_SECRET  = os.environ["GOOGLE_CLIENT_SECRET"]

# The URL Google will redirect to after the user grants access.
# Local:   http://localhost:5000/oauth/callback
# Railway: https://your-app.railway.app/oauth/callback
OAUTH_REDIRECT_URI    = os.environ.get("OAUTH_REDIRECT_URI", "http://localhost:5000/oauth/callback")

# Port the OAuth callback web server listens on (Flask)
OAUTH_SERVER_PORT     = int(os.environ.get("OAUTH_SERVER_PORT", "5000"))

# ── App Settings ───────────────────────────────────────────────────────────
DEFAULT_CITY          = "New York City, NY"
DEFAULT_LOCATION      = "NYC"
# NYC lat/lng used as location bias for Google Places search
NYC_LATITUDE          = 40.7128
NYC_LONGITUDE         = -74.0060
NYC_RADIUS_METERS     = 15000.0

DB_PATH               = "fork_bot.db"

# ── Claude Model ───────────────────────────────────────────────────────────
CLAUDE_MODEL          = "claude-sonnet-4-6"
CLAUDE_MAX_TOKENS     = 1024

# ── Google Calendar OAuth Scope ───────────────────────────────────────────
GOOGLE_SCOPES = ["https://www.googleapis.com/auth/calendar.readonly"]

# ── Cuisine Choices for Onboarding ────────────────────────────────────────
CUISINE_OPTIONS = [
    "Italian", "Japanese", "Mexican", "French", "Chinese",
    "Indian", "Thai", "American", "Mediterranean", "Korean",
    "Middle Eastern", "Vietnamese", "Spanish", "Greek", "Seafood",
]

# ── Price Range Labels ─────────────────────────────────────────────────────
# Values map to Google Places priceLevel integers (1–4)
PRICE_LABELS = {
    "1": "$ — Under $20/head",
    "2": "$$ — $20–$50/head",
    "3": "$$$ — $50–$100/head",
    "4": "$$$$ — $100+/head",
}

# ── Dietary Restriction Options ────────────────────────────────────────────
DIETARY_OPTIONS = [
    "Vegetarian", "Vegan", "Gluten-Free", "Halal", "Kosher",
    "Nut-Free", "Dairy-Free", "None",
]

# ── Conversation States ────────────────────────────────────────────────────
# Onboarding
(
    OB_ASK_CUISINES,
    OB_ASK_PRICE,
    OB_ASK_DIETARY,
    OB_ASK_CALENDAR,
    OB_DONE,
) = range(5)

# Concierge mode
CONCIERGE_CHAT = 10

# Profile editing
EDIT_CHOOSING, EDIT_CUISINES, EDIT_PRICE, EDIT_DIETARY = range(20, 24)
