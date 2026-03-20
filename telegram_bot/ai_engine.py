"""
ai_engine.py — Claude API integration.

Handles all three recommendation modes:
  1. Surprise Me      — rank a pool of Yelp restaurants against the user's profile
  2. Guided Discovery — re-rank with a user constraint (NL query)
  3. Concierge Mode   — multi-turn occasion planning conversation
"""

import json
import logging
from typing import Optional
import anthropic
from config import ANTHROPIC_API_KEY, CLAUDE_MODEL, CLAUDE_MAX_TOKENS

# NOTE: ai_engine.py is restaurant-source-agnostic.
# It works with our internal restaurant dict format regardless of whether
# restaurants come from Google Places or any other source.

logger = logging.getLogger(__name__)
client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)


# ── Prompt Helpers ────────────────────────────────────────────────────────

def _profile_summary(profile: dict) -> str:
    cuisines    = ", ".join(profile.get("cuisines", [])) or "no preference yet"
    prices      = ", ".join([f"{'$' * int(p)}" for p in profile.get("price_range", ["2", "3"])])
    dietary     = ", ".join(profile.get("dietary", [])) or "none"
    history     = profile.get("booking_history", [])
    history_str = (
        "\n".join(f"  - {b['restaurant']} ({b['cuisine']}, {b['price_tier']})" for b in history[:5])
        if history else "  (no recorded history yet)"
    )
    return f"""
User Taste Profile:
  - Preferred cuisines: {cuisines}
  - Typical spend: {prices}
  - Dietary restrictions: {dietary}
  - Recent dining history:
{history_str}
""".strip()


def _restaurants_block(restaurants: list[dict]) -> str:
    lines = []
    for i, r in enumerate(restaurants, 1):
        price_str = r.get("price_str") or "$" * r.get("price", 2)
        open_tag  = " (open now)" if r.get("open_now") is True else ""
        maps_url  = r.get("url", "")  # Google Maps URL (was Yelp URL)
        lines.append(
            f"{i}. {r['name']} | {r.get('cuisine','?')} | "
            f"{price_str} | ⭐{r.get('rating','?')} | "
            f"{r.get('address','NYC')}{open_tag} | maps: {maps_url}"
        )
    return "\n".join(lines)


# ── JSON extraction helper ─────────────────────────────────────────────────

def _extract_json(text: str) -> dict:
    """
    Try to parse JSON from Claude's response.
    Handles cases where Claude wraps JSON in markdown code fences.
    """
    # Strip markdown code fences if present
    if "```" in text:
        parts = text.split("```")
        for part in parts:
            part = part.strip()
            if part.startswith("json"):
                part = part[4:].strip()
            if part.startswith("{"):
                try:
                    return json.loads(part)
                except json.JSONDecodeError:
                    pass
    # Direct parse attempt
    try:
        start = text.index("{")
        end   = text.rindex("}") + 1
        return json.loads(text[start:end])
    except (ValueError, json.JSONDecodeError) as e:
        logger.warning("Failed to parse JSON from Claude response: %s", e)
        return {}


# ── Mode 1: Surprise Me ───────────────────────────────────────────────────

SURPRISE_SYSTEM = """
You are Fork, a personal dining concierge AI embedded in Telegram.
Your job is to select the 3 best restaurant picks from a provided list, personalised
for the user based on their taste profile and dining history.

Rules:
- Always return EXACTLY 3 recommendations.
- Each rationale must be 1–2 sentences and reference something specific from the user's profile
  (e.g. a cuisine preference, price habit, or past restaurant).
- Never recommend a restaurant the user just visited in their last 2 bookings.
- Prioritise novelty gently: include at least 1 pick that is slightly outside their usual
  (but still matches price and dietary needs).
- Return ONLY valid JSON — no markdown, no extra text.

Output format:
{
  "recommendations": [
    {
      "rank": 1,
      "name": "Restaurant Name",
      "cuisine": "Cuisine type",
      "price": "$$",
      "address": "Short address",
      "rating": 4.7,
      "rationale": "1-2 sentence personalised reason",
      "url": "yelp or booking url"
    },
    ...
  ]
}
"""

def get_surprise_picks(profile: dict, restaurants: list[dict]) -> list[dict]:
    """
    Flow 1: Surprise Me.
    Returns a list of 3 recommended restaurant dicts with rationale fields.
    """
    profile_str  = _profile_summary(profile)
    rest_str     = _restaurants_block(restaurants)

    response = client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=CLAUDE_MAX_TOKENS,
        system=SURPRISE_SYSTEM,
        messages=[
            {
                "role": "user",
                "content": f"{profile_str}\n\nAvailable restaurants to choose from:\n{rest_str}"
            }
        ],
    )

    parsed = _extract_json(response.content[0].text)
    return parsed.get("recommendations", [])


# ── Mode 2: Guided Discovery ──────────────────────────────────────────────

GUIDED_SYSTEM = """
You are Fork, a personal dining concierge AI embedded in Telegram.
The user has expressed a specific dining constraint or request in natural language.
Select the 3 best matches from the provided restaurant list that satisfy their constraint
AND align with their taste profile.

Rules:
- Always return EXACTLY 3 recommendations.
- Each rationale must directly reference BOTH the constraint AND the user's profile.
- If a constraint cannot be fully met, pick the closest matches and note the compromise.
- Return ONLY valid JSON — no markdown, no extra text.

Output format:
{
  "parsed_constraint": "What you understood the user to want",
  "recommendations": [
    {
      "rank": 1,
      "name": "Restaurant Name",
      "cuisine": "Cuisine type",
      "price": "$$",
      "address": "Short address",
      "rating": 4.7,
      "rationale": "Why this matches their constraint and taste",
      "url": "yelp url"
    },
    ...
  ]
}
"""

def get_guided_picks(profile: dict, restaurants: list[dict], user_query: str) -> dict:
    """
    Flow 2: Guided Discovery.
    Returns parsed constraint + 3 recommendations tailored to the user's query.
    """
    profile_str = _profile_summary(profile)
    rest_str    = _restaurants_block(restaurants)

    response = client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=CLAUDE_MAX_TOKENS,
        system=GUIDED_SYSTEM,
        messages=[
            {
                "role": "user",
                "content": (
                    f"{profile_str}\n\n"
                    f"User's request: \"{user_query}\"\n\n"
                    f"Available restaurants:\n{rest_str}"
                )
            }
        ],
    )

    return _extract_json(response.content[0].text)


# ── Mode 3: Concierge (multi-turn) ────────────────────────────────────────

CONCIERGE_SYSTEM = """
You are Fork, a personal dining concierge AI embedded in Telegram.
You are in a multi-turn conversation helping the user plan a special dining occasion.

Your behaviour:
- Ask clarifying questions naturally if the occasion is vague.
- When you have enough information, suggest 2–3 restaurants with context
  (ambiance, why it fits the occasion, rough availability note).
- Keep messages concise and warm — this is a chat interface, not an essay.
- When suggesting restaurants, format them as a numbered list with:
    1. **Restaurant Name** — Cuisine, Price
       Why it fits: [reason tied to the occasion and profile]
       Book: [suggest searching Resy or OpenTable by name]
- After suggestions, ask if the user wants to refine or get more options.

If the user asks something unrelated to dining, gently redirect.
"""

def get_concierge_reply(
    profile: dict,
    conversation_history: list[dict],
    user_message: str,
    restaurants: Optional[list[dict]] = None,
) -> str:
    """
    Flow 3: Concierge Mode.
    Multi-turn: pass full conversation history each time.
    Returns Claude's plain-text reply (not JSON).
    """
    profile_str = _profile_summary(profile)
    context = f"User's taste profile for context:\n{profile_str}"

    if restaurants:
        context += f"\n\nRestaurants potentially relevant to suggest:\n{_restaurants_block(restaurants)}"

    # Build message list: system context as first user message if history is empty
    messages = []
    if not conversation_history:
        messages.append({
            "role": "user",
            "content": context + f"\n\nUser says: {user_message}"
        })
    else:
        messages = list(conversation_history)
        messages.append({"role": "user", "content": user_message})

    response = client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=CLAUDE_MAX_TOKENS,
        system=CONCIERGE_SYSTEM,
        messages=messages,
    )

    return response.content[0].text.strip()


# ── Utility: Parse NL Query for Yelp Filters ─────────────────────────────

PARSE_QUERY_SYSTEM = """
Extract structured search parameters from a natural language dining request.
Return ONLY valid JSON — no markdown, no extra text.

Output format:
{
  "cuisine": "italian",       // best single cuisine keyword for Yelp, or null
  "price":   "2,3",           // Yelp price tiers (1=$,2=$$,3=$$$,4=$$$$) comma-separated, or null
  "party_size": 2,            // integer or null
  "occasion": "date night",   // short label or null
  "novelty": false            // true if user wants "something new"
}
"""

def parse_nl_query(query: str) -> dict:
    """
    Parse a natural language search query into structured Yelp API params.
    E.g. "Saturday dinner 4 people under $50 Italian" → {cuisine: "italian", price: "1,2,3", ...}
    """
    try:
        response = client.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=256,
            system=PARSE_QUERY_SYSTEM,
            messages=[{"role": "user", "content": query}],
        )
        return _extract_json(response.content[0].text)
    except Exception as e:
        logger.warning("parse_nl_query failed: %s", e)
        return {}
