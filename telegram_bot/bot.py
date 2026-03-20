"""
bot.py — Main Telegram bot entry point.

Flows from the Fork app PRD:
  Flow 1: /picks             — Surprise Me (top 3 personalised picks)
  Flow 2: /find <query>      — Guided Discovery (constrained search)
  Flow 3: /plan              — Concierge Mode (multi-turn occasion planning)

Account & data:
  /start               — Onboarding (cuisines → price → dietary → calendar connect)
  /connect_calendar    — (Re)connect Google Calendar at any time
  /disconnect_calendar — Remove stored Google tokens
  /sync_calendar       — Manually re-sync calendar history
  /profile             — View taste profile
  /edit                — Edit preferences
  /history             — Recent dining history
  /book <name>         — Record a booking + return reservation links
  /help                — Command reference

Architecture note:
  The Flask OAuth callback server (oauth_server.py) is launched in a daemon
  thread before the Telegram bot starts. This allows both to run concurrently
  in a single process without needing two separate processes.
"""

import logging
import threading
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ConversationHandler,
    ContextTypes,
    filters,
)
from telegram.constants import ParseMode

import database as db
import ai_engine as ai
import places_client as places
import calendar_client
import oauth_server
from config import (
    TELEGRAM_TOKEN,
    CUISINE_OPTIONS,
    PRICE_LABELS,
    DIETARY_OPTIONS,
    DEFAULT_LOCATION,
    OB_ASK_CUISINES,
    OB_ASK_PRICE,
    OB_ASK_DIETARY,
    OB_ASK_CALENDAR,
    OB_DONE,
    CONCIERGE_CHAT,
    EDIT_CHOOSING,
    EDIT_CUISINES,
    EDIT_PRICE,
    EDIT_DIETARY,
)

logging.basicConfig(
    format="%(asctime)s | %(name)s | %(levelname)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


# ══════════════════════════════════════════════════════════════════════════════
# KEYBOARD BUILDERS
# ══════════════════════════════════════════════════════════════════════════════

def _cuisine_keyboard(selected: list[str]) -> InlineKeyboardMarkup:
    buttons, row = [], []
    for i, c in enumerate(CUISINE_OPTIONS):
        label = f"✓ {c}" if c in selected else c
        row.append(InlineKeyboardButton(label, callback_data=f"cuisine:{c}"))
        if len(row) == 3 or i == len(CUISINE_OPTIONS) - 1:
            buttons.append(row)
            row = []
    buttons.append([InlineKeyboardButton("✅ Done selecting", callback_data="cuisine:DONE")])
    return InlineKeyboardMarkup(buttons)


def _price_keyboard(selected: list[str]) -> InlineKeyboardMarkup:
    buttons = []
    for tier, label in PRICE_LABELS.items():
        tick = "✓ " if tier in selected else ""
        buttons.append([InlineKeyboardButton(f"{tick}{label}", callback_data=f"price:{tier}")])
    buttons.append([InlineKeyboardButton("✅ Done selecting", callback_data="price:DONE")])
    return InlineKeyboardMarkup(buttons)


def _dietary_keyboard(selected: list[str]) -> InlineKeyboardMarkup:
    buttons, row = [], []
    for i, d in enumerate(DIETARY_OPTIONS):
        label = f"✓ {d}" if d in selected else d
        row.append(InlineKeyboardButton(label, callback_data=f"dietary:{d}"))
        if len(row) == 2 or i == len(DIETARY_OPTIONS) - 1:
            buttons.append(row)
            row = []
    buttons.append([InlineKeyboardButton("✅ Done", callback_data="dietary:DONE")])
    return InlineKeyboardMarkup(buttons)


def _calendar_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📅 Connect Google Calendar", callback_data="cal:connect")],
        [InlineKeyboardButton("⏭ Skip for now",            callback_data="cal:skip")],
    ])


# ══════════════════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════════════════

async def _get_or_prompt_onboard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> dict | None:
    user_id = update.effective_user.id
    profile = db.get_profile(user_id)
    if not profile or not profile.get("onboarded"):
        await update.message.reply_text(
            "👋 You haven't set up your taste profile yet!\n"
            "Run /start to complete your quick setup (under 2 minutes)."
        )
        return None
    profile["booking_history"] = db.get_booking_history(user_id)
    profile["calendar_connected"] = db.is_calendar_connected(user_id)
    return profile


def _format_picks_message(picks: list[dict]) -> str:
    if not picks:
        return "😕 Couldn't find recommendations right now\\. Try /find with specific criteria\\."
    lines = ["🍽️ *Your Top 3 Picks Tonight*\n"]
    for i, r in enumerate(picks[:3], 1):
        name     = places.escape_md(r.get("name", "?"))
        cuisine  = places.escape_md(r.get("cuisine", "?"))
        price    = places.escape_md(r.get("price_str") or "$" * r.get("price", 2))
        rating   = r.get("rating", "")
        address  = places.escape_md(r.get("address", ""))
        rationale = places.escape_md(r.get("rationale", ""))
        url      = r.get("url", "")
        open_tag = ""
        if r.get("open_now") is True:
            open_tag = " ✅"
        elif r.get("open_now") is False:
            open_tag = " ⏰"

        lines.append(
            f"*{i}\\. {name}*{open_tag}\n"
            f"{cuisine} \\| {price} \\| ⭐{rating}\n"
            f"📍 {address}\n"
            f"💡 _{rationale}_\n"
            f"[View on Google Maps]({url})\n"
        )
    lines.append("─────────────────────")
    lines.append("Use /plan for a special occasion or /find for specific constraints\\.")
    return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════════════════
# ONBOARDING FLOW  (/start)
# ══════════════════════════════════════════════════════════════════════════════

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user    = update.effective_user
    user_id = user.id
    name    = user.first_name or "there"

    context.user_data["ob_cuisines"] = []
    context.user_data["ob_price"]    = []
    context.user_data["ob_dietary"]  = []

    db.upsert_profile(user_id, name)

    existing = db.get_profile(user_id)
    if existing and existing.get("onboarded"):
        await update.message.reply_text(
            f"👋 Welcome back, {places.escape_md(name)}\\!\n\n"
            f"Your profile is ready\\. Quick commands:\n"
            f"/picks — Tonight's top 3\n"
            f"/find — Search with constraints\n"
            f"/plan — Occasion planning\n"
            f"/profile — Your taste profile\n"
            f"/connect\\_calendar — Sync dining history",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return ConversationHandler.END

    await update.message.reply_text(
        f"🍴 *Welcome to Fork, {places.escape_md(name)}\\!*\n\n"
        f"I'm your personal dining concierge\\. In under 2 minutes I'll learn "
        f"your taste and find 3 great restaurant picks — always on Google Maps\\.\n\n"
        f"*Step 1 of 4:* Which cuisines do you love? \\(select all that apply\\)",
        parse_mode=ParseMode.MARKDOWN_V2,
        reply_markup=_cuisine_keyboard([]),
    )
    return OB_ASK_CUISINES


async def ob_cuisine_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query  = update.callback_query
    await query.answer()
    choice = query.data.split(":")[1]
    selected: list = context.user_data.setdefault("ob_cuisines", [])

    if choice == "DONE":
        if not selected:
            await query.edit_message_text("Please pick at least one cuisine! 👆",
                                          reply_markup=_cuisine_keyboard(selected))
            return OB_ASK_CUISINES
        await query.edit_message_text(
            f"✅ Got it: *{places.escape_md(', '.join(selected))}*\n\n"
            f"*Step 2 of 4:* What's your typical spend per head?",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=_price_keyboard([]),
        )
        return OB_ASK_PRICE
    if choice in selected:
        selected.remove(choice)
    else:
        selected.append(choice)
    context.user_data["ob_cuisines"] = selected
    await query.edit_message_reply_markup(_cuisine_keyboard(selected))
    return OB_ASK_CUISINES


async def ob_price_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query  = update.callback_query
    await query.answer()
    choice = query.data.split(":")[1]
    selected: list = context.user_data.setdefault("ob_price", [])

    if choice == "DONE":
        if not selected:
            await query.edit_message_text("Please pick at least one price range! 💰",
                                          reply_markup=_price_keyboard(selected))
            return OB_ASK_PRICE
        await query.edit_message_text(
            f"✅ Budget noted\\.\n\n*Step 3 of 4:* Any dietary restrictions?",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=_dietary_keyboard([]),
        )
        return OB_ASK_DIETARY
    if choice in selected:
        selected.remove(choice)
    else:
        selected.append(choice)
    context.user_data["ob_price"] = selected
    await query.edit_message_reply_markup(_price_keyboard(selected))
    return OB_ASK_PRICE


async def ob_dietary_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query  = update.callback_query
    await query.answer()
    choice = query.data.split(":")[1]
    selected: list = context.user_data.setdefault("ob_dietary", [])

    if choice == "DONE":
        await query.edit_message_text(
            f"✅ Almost done\\!\n\n"
            f"*Step 4 of 4:* Connect Google Calendar\\?\n\n"
            f"I'll scan your past reservation emails \\(Resy, OpenTable, etc\\.\\) "
            f"to learn which restaurants you've actually visited\\. "
            f"This makes recommendations *much more personal* from day one\\.\n\n"
            f"Your raw calendar events are never stored — only the restaurant name, date, and party size\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=_calendar_keyboard(),
        )
        # Save dietary in context for use after calendar step
        context.user_data["ob_dietary"] = [d for d in selected if d != "None"]
        return OB_ASK_CALENDAR
    if choice in selected:
        selected.remove(choice)
    else:
        selected.append(choice)
    await query.edit_message_reply_markup(_dietary_keyboard(selected))
    return OB_ASK_DIETARY


async def ob_calendar_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Onboarding step 4: connect Google Calendar or skip."""
    query   = update.callback_query
    await query.answer()
    choice  = query.data.split(":")[1]
    user_id = update.effective_user.id
    name    = update.effective_user.first_name or ""

    cuisines = context.user_data.get("ob_cuisines", [])
    price    = context.user_data.get("ob_price", ["2"])
    dietary  = context.user_data.get("ob_dietary", [])

    # Save profile regardless
    db.upsert_profile(user_id, name, cuisines=cuisines, price_range=price,
                      dietary=dietary, onboarded=True)
    db.mark_onboarded(user_id)

    if choice == "connect":
        auth_url = calendar_client.get_authorization_url(user_id)
        await query.edit_message_text(
            f"🎉 *Profile saved\\!*\n\n"
            f"Tap the button below to connect Google Calendar in your browser\\. "
            f"Once you grant access, I'll automatically import your dining history and message you here\\.\n\n"
            f"[🔗 Connect Google Calendar]({auth_url})\n\n"
            f"_You can close this link any time and use /picks without connecting\\._",
            parse_mode=ParseMode.MARKDOWN_V2,
            disable_web_page_preview=True,
        )
    else:
        await query.edit_message_text(
            f"🎉 *Profile saved\\!* Here's what I know:\n\n"
            f"🍝 *Cuisines:* {places.escape_md(', '.join(cuisines))}\n"
            f"💰 *Budget:* {places.escape_md(', '.join(['$'*int(p) for p in price]))}\n"
            f"🥗 *Dietary:* {places.escape_md(', '.join(dietary) if dietary else 'None')}\n\n"
            f"Type /picks to get your first recommendations\\! 🍴\n"
            f"You can connect Google Calendar later with /connect\\_calendar\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
    return OB_DONE


# ══════════════════════════════════════════════════════════════════════════════
# GOOGLE CALENDAR COMMANDS
# ══════════════════════════════════════════════════════════════════════════════

async def cmd_connect_calendar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/connect_calendar — Send the Google OAuth authorization link."""
    user_id = update.effective_user.id
    profile = await _get_or_prompt_onboard(update, context)
    if not profile:
        return

    already = db.is_calendar_connected(user_id)
    if already:
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 Reconnect / re-authorize", callback_data="recal:yes")],
            [InlineKeyboardButton("🔁 Sync now instead",          callback_data="recal:sync")],
            [InlineKeyboardButton("❌ Cancel",                     callback_data="recal:cancel")],
        ])
        await update.message.reply_text(
            "📅 Google Calendar is already connected\\.\n\n"
            "What would you like to do?",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=keyboard,
        )
        return

    auth_url = calendar_client.get_authorization_url(user_id)
    await update.message.reply_text(
        "📅 *Connect Google Calendar*\n\n"
        "Tap the link below to authorize access in your browser\\. "
        "I'll scan your past dining reservations \\(Resy, OpenTable, Tock, etc\\.\\) "
        "and use them to personalise your picks\\.\n\n"
        f"[🔗 Authorize Google Calendar]({auth_url})\n\n"
        "_Raw calendar events are never stored — only restaurant name, date, and party size\\._",
        parse_mode=ParseMode.MARKDOWN_V2,
        disable_web_page_preview=True,
    )


async def recalendar_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle reconnect / sync / cancel inline buttons from /connect_calendar."""
    query   = update.callback_query
    await query.answer()
    choice  = query.data.split(":")[1]
    user_id = update.effective_user.id

    if choice == "cancel":
        await query.edit_message_text("✅ No changes made.")

    elif choice == "sync":
        await query.edit_message_text("🔄 Syncing your calendar…")
        result = calendar_client.fetch_and_import_calendar(user_id)
        n = result.get("imported", 0)
        await query.edit_message_text(
            f"✅ Sync complete\\! Imported {n} new dining event{'s' if n != 1 else ''}\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
        )

    elif choice == "yes":
        auth_url = calendar_client.get_authorization_url(user_id)
        await query.edit_message_text(
            f"[🔗 Authorize Google Calendar]({auth_url})\n\n"
            f"_Complete authorization in your browser and return to Telegram\\._",
            parse_mode=ParseMode.MARKDOWN_V2,
            disable_web_page_preview=True,
        )


async def cmd_disconnect_calendar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/disconnect_calendar — Remove stored Google tokens."""
    user_id = update.effective_user.id
    if not db.is_calendar_connected(user_id):
        await update.message.reply_text("Google Calendar isn't connected.")
        return
    db.delete_google_tokens(user_id)
    await update.message.reply_text(
        "✅ Google Calendar disconnected\\. Your imported dining history is still saved\\.\n"
        "Reconnect any time with /connect\\_calendar\\.",
        parse_mode=ParseMode.MARKDOWN_V2,
    )


async def cmd_sync_calendar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/sync_calendar — Manually re-scan Google Calendar for new reservations."""
    user_id = update.effective_user.id
    if not db.is_calendar_connected(user_id):
        await update.message.reply_text(
            "Google Calendar isn't connected yet\\. Use /connect\\_calendar to set it up\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return
    msg = await update.message.reply_text("🔄 Scanning your calendar…")
    result = calendar_client.fetch_and_import_calendar(user_id)
    n  = result.get("imported", 0)
    sk = result.get("skipped", 0)
    await msg.edit_text(
        f"✅ Sync complete\\!\n"
        f"• {n} new dining event{'s' if n != 1 else ''} imported\n"
        f"• {sk} already known / skipped\n\n"
        f"Your recommendations will reflect this new history\\.",
        parse_mode=ParseMode.MARKDOWN_V2,
    )


# ══════════════════════════════════════════════════════════════════════════════
# FLOW 1 — SURPRISE ME  (/picks)
# ══════════════════════════════════════════════════════════════════════════════

async def cmd_picks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    profile = await _get_or_prompt_onboard(update, context)
    if not profile:
        return

    cal_note = ""
    if not profile.get("calendar_connected"):
        cal_note = "\n\n_Tip: Connect Google Calendar with /connect\\_calendar for better picks\\._"

    thinking = await update.message.reply_text("🔍 Finding your top 3 picks tonight…")

    try:
        restaurants = places.search_restaurants(
            cuisines=profile.get("cuisines", []),
            price_range=profile.get("price_range", ["2", "3"]),
            location=DEFAULT_LOCATION,
            limit=20,
            open_now=True,
        )
        if not restaurants:
            await thinking.edit_text("😕 Couldn't fetch restaurants right now. Try again in a moment!")
            return

        picks = ai.get_surprise_picks(profile, restaurants)

        text = _format_picks_message(picks)
        if cal_note:
            text += cal_note

        await thinking.edit_text(text, parse_mode=ParseMode.MARKDOWN_V2, disable_web_page_preview=True)

    except Exception as e:
        logger.error("cmd_picks error: %s", e)
        await thinking.edit_text("⚠️ Something went wrong. Please try again.")


# ══════════════════════════════════════════════════════════════════════════════
# FLOW 2 — GUIDED DISCOVERY  (/find)
# ══════════════════════════════════════════════════════════════════════════════

async def cmd_find(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    profile = await _get_or_prompt_onboard(update, context)
    if not profile:
        return

    query = " ".join(context.args) if context.args else ""
    if not query:
        await update.message.reply_text(
            "💬 Tell me what you're looking for\\!\n\n"
            "Examples:\n"
            "• `/find Italian under $50 for 4 people`\n"
            "• `/find something new with outdoor seating`\n"
            "• `/find romantic French Saturday night`",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return

    thinking = await update.message.reply_text(
        f"🔍 Searching for: _{places.escape_md(query)}_…",
        parse_mode=ParseMode.MARKDOWN_V2,
    )

    try:
        parsed       = ai.parse_nl_query(query)
        cuisine_term = parsed.get("cuisine") or query
        price_hint   = parsed.get("price", "").split(",") if parsed.get("price") else profile.get("price_range", ["2", "3"])

        restaurants  = places.search_by_query(
            query=cuisine_term, price_range=price_hint, location=DEFAULT_LOCATION
        )
        if not restaurants:
            await thinking.edit_text("😕 Nothing found matching that. Try different keywords!")
            return

        result     = ai.get_guided_picks(profile, restaurants, query)
        picks      = result.get("recommendations", [])
        constraint = places.escape_md(result.get("parsed_constraint", query))

        lines = [f"🔎 *Results for:* _{constraint}_\n"]
        for i, r in enumerate(picks[:3], 1):
            name      = places.escape_md(r.get("name", "?"))
            cuisine   = places.escape_md(r.get("cuisine", "?"))
            price_s   = places.escape_md(r.get("price_str") or "$" * r.get("price", 2))
            rating    = r.get("rating", "")
            address   = places.escape_md(r.get("address", ""))
            rationale = places.escape_md(r.get("rationale", ""))
            url       = r.get("url", "")
            lines.append(
                f"*{i}\\. {name}*\n"
                f"{cuisine} \\| {price_s} \\| ⭐{rating}\n"
                f"📍 {address}\n"
                f"💡 _{rationale}_\n"
                f"[Google Maps]({url})\n"
            )

        await thinking.edit_text(
            "\n".join(lines), parse_mode=ParseMode.MARKDOWN_V2, disable_web_page_preview=True
        )

    except Exception as e:
        logger.error("cmd_find error: %s", e)
        await thinking.edit_text("⚠️ Something went wrong. Please try again.")


# ══════════════════════════════════════════════════════════════════════════════
# FLOW 3 — CONCIERGE MODE  (/plan)
# ══════════════════════════════════════════════════════════════════════════════

async def cmd_plan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    profile = await _get_or_prompt_onboard(update, context)
    if not profile:
        return ConversationHandler.END

    context.user_data["concierge_profile"] = profile
    db.clear_concierge_session(profile["user_id"])
    session_id = db.get_or_create_concierge_session(profile["user_id"])
    context.user_data["concierge_session_id"] = session_id

    await update.message.reply_text(
        "✨ *Concierge Mode*\n\n"
        "Describe your occasion and I'll put together a curated shortlist\\.\n\n"
        "_Examples:_\n"
        "• Anniversary dinner, she loves French, somewhere intimate\n"
        "• Client dinner, 6 people, upscale, Midtown\n"
        "• Birthday brunch, fun atmosphere, under $40/head\n\n"
        "Type /done when finished\\.",
        parse_mode=ParseMode.MARKDOWN_V2,
    )
    return CONCIERGE_CHAT


async def concierge_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_message = update.message.text
    profile      = context.user_data.get("concierge_profile", {})
    session_id   = context.user_data.get("concierge_session_id")

    if not session_id:
        await update.message.reply_text("Session expired. Please /plan again.")
        return ConversationHandler.END

    db.append_concierge_message(session_id, "user", user_message)
    history = db.get_concierge_messages(session_id)
    thinking = await update.message.reply_text("✨ Thinking…")

    try:
        restaurants = places.search_restaurants(
            cuisines=profile.get("cuisines", []),
            price_range=profile.get("price_range", ["2", "3"]),
            location=DEFAULT_LOCATION,
            limit=20,
            open_now=False,
        )
        reply = ai.get_concierge_reply(
            profile=profile,
            conversation_history=history[:-1],
            user_message=user_message,
            restaurants=restaurants,
        )
        db.append_concierge_message(session_id, "assistant", reply)
        await thinking.edit_text(reply)
    except Exception as e:
        logger.error("concierge_message error: %s", e)
        await thinking.edit_text("⚠️ Something went wrong. Try again or type /done to exit.")

    return CONCIERGE_CHAT


async def concierge_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text(
        "👍 Concierge mode closed\\.\n\n"
        "/picks — Surprise Me\n"
        "/find — Search with constraint\n"
        "/plan — New occasion plan",
        parse_mode=ParseMode.MARKDOWN_V2,
    )
    return ConversationHandler.END


# ══════════════════════════════════════════════════════════════════════════════
# PROFILE COMMANDS
# ══════════════════════════════════════════════════════════════════════════════

async def cmd_profile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    profile = db.get_profile(user_id)
    if not profile or not profile.get("onboarded"):
        await update.message.reply_text("No profile yet. Run /start!")
        return

    history      = db.get_booking_history(user_id)
    cal_status   = "✅ Connected" if db.is_calendar_connected(user_id) else "❌ Not connected"
    cal_count    = sum(1 for b in history if b.get("source") == "calendar")
    manual_count = sum(1 for b in history if b.get("source") != "calendar")

    cuisines     = places.escape_md(", ".join(profile.get("cuisines", [])) or "None set")
    prices_str   = places.escape_md(", ".join(["$"*int(p) for p in profile.get("price_range", [])]) or "Any")
    dietary_str  = places.escape_md(", ".join(profile.get("dietary", [])) or "None")
    history_lines = (
        "\n".join(
            f"  • {places.escape_md(b['restaurant'])} "
            f"\\({'📅' if b.get('source')=='calendar' else '🔗'}\\)"
            for b in history[:6]
        ) or "  _None recorded yet_"
    )

    await update.message.reply_text(
        f"👤 *Your Taste Profile*\n\n"
        f"🍝 *Cuisines:* {cuisines}\n"
        f"💰 *Budget:* {prices_str}\n"
        f"🥗 *Dietary:* {dietary_str}\n\n"
        f"📅 *Google Calendar:* {places.escape_md(cal_status)}\n"
        f"   {cal_count} calendar events \\| {manual_count} manual bookings\n\n"
        f"📖 *Recent History \\(📅 = calendar, 🔗 = manual\\):*\n{history_lines}\n\n"
        f"Use /edit to update preferences\\.\n"
        f"Use /sync\\_calendar to re\\-scan your calendar\\.",
        parse_mode=ParseMode.MARKDOWN_V2,
    )


async def cmd_edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🍝 Edit Cuisines",    callback_data="edit:cuisines")],
        [InlineKeyboardButton("💰 Edit Budget",      callback_data="edit:price")],
        [InlineKeyboardButton("🥗 Edit Dietary",     callback_data="edit:dietary")],
        [InlineKeyboardButton("❌ Cancel",           callback_data="edit:cancel")],
    ])
    await update.message.reply_text("What would you like to edit?", reply_markup=keyboard)
    return EDIT_CHOOSING


async def edit_choose_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query   = update.callback_query
    await query.answer()
    choice  = query.data.split(":")[1]
    user_id = update.effective_user.id
    profile = db.get_profile(user_id)

    if choice == "cancel":
        await query.edit_message_text("✅ No changes made.")
        return ConversationHandler.END
    elif choice == "cuisines":
        context.user_data["edit_cuisines"] = list(profile.get("cuisines", []))
        await query.edit_message_text("Select your cuisine preferences:",
                                      reply_markup=_cuisine_keyboard(context.user_data["edit_cuisines"]))
        return EDIT_CUISINES
    elif choice == "price":
        context.user_data["edit_price"] = list(profile.get("price_range", ["2", "3"]))
        await query.edit_message_text("Select your budget range:",
                                      reply_markup=_price_keyboard(context.user_data["edit_price"]))
        return EDIT_PRICE
    elif choice == "dietary":
        context.user_data["edit_dietary"] = list(profile.get("dietary", []))
        await query.edit_message_text("Select dietary restrictions:",
                                      reply_markup=_dietary_keyboard(context.user_data["edit_dietary"]))
        return EDIT_DIETARY
    return EDIT_CHOOSING


async def edit_cuisines_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query  = update.callback_query
    await query.answer()
    choice = query.data.split(":")[1]
    selected: list = context.user_data.setdefault("edit_cuisines", [])
    if choice == "DONE":
        db.upsert_profile(update.effective_user.id, "", cuisines=selected)
        await query.edit_message_text(f"✅ Cuisines updated: {', '.join(selected)}")
        return ConversationHandler.END
    if choice in selected: selected.remove(choice)
    else: selected.append(choice)
    await query.edit_message_reply_markup(_cuisine_keyboard(selected))
    return EDIT_CUISINES


async def edit_price_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query  = update.callback_query
    await query.answer()
    choice = query.data.split(":")[1]
    selected: list = context.user_data.setdefault("edit_price", [])
    if choice == "DONE":
        db.upsert_profile(update.effective_user.id, "", price_range=selected)
        await query.edit_message_text(f"✅ Budget updated: {', '.join(['$'*int(p) for p in selected])}")
        return ConversationHandler.END
    if choice in selected: selected.remove(choice)
    else: selected.append(choice)
    await query.edit_message_reply_markup(_price_keyboard(selected))
    return EDIT_PRICE


async def edit_dietary_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query  = update.callback_query
    await query.answer()
    choice = query.data.split(":")[1]
    selected: list = context.user_data.setdefault("edit_dietary", [])
    if choice == "DONE":
        dietary = [d for d in selected if d != "None"]
        db.upsert_profile(update.effective_user.id, "", dietary=dietary)
        await query.edit_message_text(f"✅ Dietary updated: {', '.join(dietary) or 'None'}")
        return ConversationHandler.END
    if choice in selected: selected.remove(choice)
    else: selected.append(choice)
    await query.edit_message_reply_markup(_dietary_keyboard(selected))
    return EDIT_DIETARY


# ══════════════════════════════════════════════════════════════════════════════
# MISC COMMANDS
# ══════════════════════════════════════════════════════════════════════════════

async def cmd_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    history = db.get_booking_history(user_id)
    if not history:
        await update.message.reply_text(
            "No dining history yet\\.\n"
            "Use /book to record a visit or /connect\\_calendar to import past reservations\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return
    lines = ["📖 *Dining History* \\(📅=calendar, 🔗=manual\\)\n"]
    for b in history:
        icon = "📅" if b.get("source") == "calendar" else "🔗"
        lines.append(
            f"{icon} {places.escape_md(b['restaurant'])} — "
            f"{places.escape_md(b.get('cuisine','?'))} \\| {places.escape_md(b.get('price_tier',''))}"
        )
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN_V2)


async def cmd_book(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/book <name> — Record a visit and return Google Maps + reservation links."""
    name = " ".join(context.args) if context.args else ""
    if not name:
        await update.message.reply_text("Usage: /book <restaurant name>\nExample: /book Lilia")
        return

    user_id = update.effective_user.id
    db.add_booking(user_id, restaurant=name, cuisine="Unknown", price_tier="$$", source="manual")

    encoded       = name.replace(" ", "+")
    maps_url      = f"https://www.google.com/maps/search/{encoded}+New+York+NY"
    resy_url      = f"https://resy.com/cities/ny?query={encoded}"
    opentable_url = f"https://www.opentable.com/s/?term={encoded}&covers=2&dateTime=19%3A00"

    await update.message.reply_text(
        f"🔗 *Book {places.escape_md(name)}*\n\n"
        f"[Google Maps]({maps_url})\n"
        f"[Reserve on Resy]({resy_url})\n"
        f"[Reserve on OpenTable]({opentable_url})\n\n"
        f"_Booking recorded to improve your recommendations\\._",
        parse_mode=ParseMode.MARKDOWN_V2,
        disable_web_page_preview=True,
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "🍴 *Fork Bot — Commands*\n\n"
        "/start               — Set up your taste profile\n"
        "/picks               — Tonight's top 3 picks\n"
        "/find                — Search: `/find Italian under $50`\n"
        "/plan                — Concierge mode \\(type /done to exit\\)\n"
        "/book                — Record a visit: `/book Lilia`\n"
        "/connect\\_calendar  — Link Google Calendar\n"
        "/sync\\_calendar     — Re\\-scan your calendar\n"
        "/disconnect\\_calendar — Unlink Google Calendar\n"
        "/profile             — Your taste profile\n"
        "/edit                — Edit preferences\n"
        "/history             — Dining history\n"
        "/help                — This message\n\n"
        "Powered by Claude 🤖 \\| Restaurants via Google Places",
        parse_mode=ParseMode.MARKDOWN_V2,
    )


# ══════════════════════════════════════════════════════════════════════════════
# WIRING
# ══════════════════════════════════════════════════════════════════════════════

def main() -> None:
    # 1. Initialise database
    db.create_tables()

    # 2. Start the OAuth callback server in a background daemon thread
    #    (Flask) so Google can redirect back after the user authorizes.
    oauth_thread = threading.Thread(
        target=oauth_server.start_oauth_server,
        daemon=True,
        name="oauth-server",
    )
    oauth_thread.start()
    logger.info("OAuth server thread started.")

    # 3. Build the Telegram application
    app = Application.builder().token(TELEGRAM_TOKEN).build()

    # ── Onboarding ConversationHandler ──────────────────────────────────
    onboarding_handler = ConversationHandler(
        entry_points=[CommandHandler("start", cmd_start)],
        states={
            OB_ASK_CUISINES: [CallbackQueryHandler(ob_cuisine_callback,  pattern="^cuisine:")],
            OB_ASK_PRICE:    [CallbackQueryHandler(ob_price_callback,    pattern="^price:")],
            OB_ASK_DIETARY:  [CallbackQueryHandler(ob_dietary_callback,  pattern="^dietary:")],
            OB_ASK_CALENDAR: [CallbackQueryHandler(ob_calendar_callback, pattern="^cal:")],
        },
        fallbacks=[CommandHandler("start", cmd_start)],
        per_message=False,
    )

    # ── Concierge ConversationHandler ────────────────────────────────────
    concierge_handler = ConversationHandler(
        entry_points=[CommandHandler("plan", cmd_plan)],
        states={
            CONCIERGE_CHAT: [
                CommandHandler("done", concierge_done),
                MessageHandler(filters.TEXT & ~filters.COMMAND, concierge_message),
            ],
        },
        fallbacks=[CommandHandler("done", concierge_done)],
        per_message=False,
    )

    # ── Profile Edit ConversationHandler ─────────────────────────────────
    edit_handler = ConversationHandler(
        entry_points=[CommandHandler("edit", cmd_edit)],
        states={
            EDIT_CHOOSING: [CallbackQueryHandler(edit_choose_callback,   pattern="^edit:")],
            EDIT_CUISINES: [CallbackQueryHandler(edit_cuisines_callback, pattern="^cuisine:")],
            EDIT_PRICE:    [CallbackQueryHandler(edit_price_callback,    pattern="^price:")],
            EDIT_DIETARY:  [CallbackQueryHandler(edit_dietary_callback,  pattern="^dietary:")],
        },
        fallbacks=[CommandHandler("edit", cmd_edit)],
        per_message=False,
    )

    # ── Register all handlers ─────────────────────────────────────────────
    app.add_handler(onboarding_handler)
    app.add_handler(concierge_handler)
    app.add_handler(edit_handler)

    # Calendar OAuth handlers
    app.add_handler(CallbackQueryHandler(recalendar_callback, pattern="^recal:"))

    # Command handlers
    app.add_handler(CommandHandler("picks",                cmd_picks))
    app.add_handler(CommandHandler("find",                 cmd_find))
    app.add_handler(CommandHandler("profile",              cmd_profile))
    app.add_handler(CommandHandler("history",              cmd_history))
    app.add_handler(CommandHandler("book",                 cmd_book))
    app.add_handler(CommandHandler("connect_calendar",     cmd_connect_calendar))
    app.add_handler(CommandHandler("disconnect_calendar",  cmd_disconnect_calendar))
    app.add_handler(CommandHandler("sync_calendar",        cmd_sync_calendar))
    app.add_handler(CommandHandler("help",                 cmd_help))

    logger.info("Fork bot starting…")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
