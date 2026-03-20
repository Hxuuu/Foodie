"""
oauth_server.py — Flask web server that handles Google's OAuth 2.0 redirect.

How the flow works:
  1. User sends /connect_calendar in Telegram
  2. bot.py calls calendar_client.get_authorization_url(user_id) and sends the link
  3. User clicks the link → browser opens Google consent screen
  4. User grants access → Google redirects to OAUTH_REDIRECT_URI with ?code=...&state=user_id
  5. This server receives the redirect, exchanges the code for tokens (via calendar_client)
  6. Tokens are stored in SQLite via database.py
  7. This server sends a Telegram message to notify the user: "Calendar connected! ✅"
  8. Server returns an HTML success page (user can close the browser tab)

Run alongside bot.py using threading (see the bottom of bot.py for wiring).

Local:   OAUTH_REDIRECT_URI = http://localhost:5000/oauth/callback
Railway: OAUTH_REDIRECT_URI = https://your-app.railway.app/oauth/callback
"""

import logging
import threading
import requests
from flask import Flask, request, Response

import calendar_client
import database as db
from config import TELEGRAM_TOKEN, OAUTH_SERVER_PORT

logger = logging.getLogger(__name__)
app = Flask(__name__)


# ── Telegram notification helper ──────────────────────────────────────────

def _telegram_notify(chat_id: int, text: str) -> None:
    """Send a plain-text message to a Telegram user via the Bot API."""
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=10,
        )
    except Exception as e:
        logger.error("Failed to send Telegram notification to %s: %s", chat_id, e)


# ── OAuth Callback Endpoint ───────────────────────────────────────────────

@app.route("/oauth/callback")
def oauth_callback() -> Response:
    """
    Google redirects here after the user grants (or denies) calendar access.
    Query params:
      code  — authorization code to exchange for tokens
      state — the user_id we embedded in the auth URL
      error — set if the user denied access
    """
    error = request.args.get("error")
    code  = request.args.get("code")
    state = request.args.get("state")

    # User denied access
    if error:
        logger.warning("OAuth denied for state=%s error=%s", state, error)
        if state and state.isdigit():
            _telegram_notify(
                int(state),
                "❌ Calendar access was not granted. You can try again with /connect_calendar.",
            )
        return Response(
            "<html><body style='font-family:sans-serif;text-align:center;padding:60px'>"
            "<h2>❌ Access not granted</h2>"
            "<p>Return to Telegram and try /connect_calendar again if you change your mind.</p>"
            "</body></html>",
            status=200, mimetype="text/html",
        )

    if not code or not state or not state.isdigit():
        return Response("Invalid request", status=400)

    # Exchange code for tokens
    try:
        user_id = calendar_client.exchange_code_for_tokens(code=code, state=state)
    except Exception as e:
        logger.error("Token exchange failed for state=%s: %s", state, e)
        if state.isdigit():
            _telegram_notify(
                int(state),
                "⚠️ Something went wrong connecting your calendar. Please try /connect_calendar again.",
            )
        return Response("Token exchange failed", status=500)

    # Kick off calendar import in a background thread (non-blocking)
    def _import_in_background(uid: int) -> None:
        _telegram_notify(uid, "🔄 Scanning your calendar for dining history… this takes a few seconds.")
        try:
            result = calendar_client.fetch_and_import_calendar(uid)
            n = result.get("imported", 0)
            if n > 0:
                _telegram_notify(
                    uid,
                    f"✅ Google Calendar connected!\n\n"
                    f"Found {n} dining event{'s' if n != 1 else ''} in your history. "
                    f"Your recommendations will now be personalised based on where you've actually been.\n\n"
                    f"Type /picks to see your first personalised picks! 🍴"
                )
            else:
                _telegram_notify(
                    uid,
                    "✅ Google Calendar connected!\n\n"
                    "I didn't find past reservation events in your calendar yet — that's fine! "
                    "Recommendations will still use your taste profile and improve as you use /book.\n\n"
                    "Type /picks to get started! 🍴"
                )
        except Exception as exc:
            logger.error("Background calendar import failed for user %s: %s", uid, exc)
            _telegram_notify(uid, "✅ Calendar connected! Type /picks to get personalised recommendations.")

    thread = threading.Thread(target=_import_in_background, args=(user_id,), daemon=True)
    thread.start()

    return Response(
        "<html><body style='font-family:sans-serif;text-align:center;padding:60px;"
        "background:#fff8f5'>"
        "<h2 style='color:#E8481C'>✅ Calendar Connected!</h2>"
        "<p style='font-size:18px'>Return to Telegram — your dining history is being imported.</p>"
        "<p style='color:#aaa;font-size:14px'>You can close this tab.</p>"
        "</body></html>",
        status=200, mimetype="text/html",
    )


# ── Health check (used by Railway / hosting platforms) ───────────────────

@app.route("/health")
def health() -> Response:
    return Response("ok", status=200, mimetype="text/plain")


# ── Start function (called from bot.py in a daemon thread) ────────────────

def start_oauth_server() -> None:
    """
    Start the Flask server in the current thread.
    Call this from a daemon thread so it doesn't block the bot.
    """
    logger.info("OAuth callback server starting on port %d", OAUTH_SERVER_PORT)
    # use_reloader=False is critical — Flask's reloader forks processes
    # which breaks when running alongside python-telegram-bot.
    app.run(
        host="0.0.0.0",
        port=OAUTH_SERVER_PORT,
        debug=False,
        use_reloader=False,
    )
