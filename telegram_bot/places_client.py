"""
places_client.py — Google Places API (New) client for restaurant search.
Replaces yelp_client.py.

API used: Places API (New) — Text Search endpoint
Docs: https://developers.google.com/maps/documentation/places/web-service/text-search

Enable in Google Cloud Console:
  APIs & Services → Enable APIs → "Places API (New)"
  Then create an API Key under Credentials.

Free tier: $200/month credit (~4,000 Text Search calls free per month).
"""

import logging
import requests
from config import GOOGLE_PLACES_API_KEY, NYC_LATITUDE, NYC_LONGITUDE, NYC_RADIUS_METERS

logger = logging.getLogger(__name__)

# ── Google Places API (New) endpoints ─────────────────────────────────────
TEXT_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"

# Fields we request — controls billing; only request what we use
FIELD_MASK = (
    "places.id,"
    "places.displayName,"
    "places.rating,"
    "places.userRatingCount,"
    "places.priceLevel,"
    "places.formattedAddress,"
    "places.googleMapsUri,"
    "places.primaryType,"
    "places.primaryTypeDisplayName,"
    "places.regularOpeningHours.openNow,"
    "places.types"
)

# ── Price level mappings ───────────────────────────────────────────────────
# Google Places (New) returns string enum values for priceLevel
GOOGLE_PRICE_TO_INT = {
    "PRICE_LEVEL_UNSPECIFIED":   2,   # treat unknown as moderate
    "PRICE_LEVEL_FREE":          1,
    "PRICE_LEVEL_INEXPENSIVE":   1,
    "PRICE_LEVEL_MODERATE":      2,
    "PRICE_LEVEL_EXPENSIVE":     3,
    "PRICE_LEVEL_VERY_EXPENSIVE": 4,
}
PRICE_INT_TO_STR = {1: "$", 2: "$$", 3: "$$$", 4: "$$$$"}

# ── Cuisine → Google Places search term ───────────────────────────────────
CUISINE_TO_SEARCH = {
    "Italian":        "italian restaurant",
    "Japanese":       "japanese restaurant",
    "Mexican":        "mexican restaurant",
    "French":         "french restaurant",
    "Chinese":        "chinese restaurant",
    "Indian":         "indian restaurant",
    "Thai":           "thai restaurant",
    "American":       "american restaurant",
    "Mediterranean":  "mediterranean restaurant",
    "Korean":         "korean restaurant",
    "Middle Eastern": "middle eastern restaurant",
    "Vietnamese":     "vietnamese restaurant",
    "Spanish":        "spanish restaurant",
    "Greek":          "greek restaurant",
    "Seafood":        "seafood restaurant",
}


def _parse_place(place: dict) -> dict:
    """Normalise a Google Places API result into our internal restaurant format."""
    price_str    = place.get("priceLevel", "PRICE_LEVEL_MODERATE")
    price_int    = GOOGLE_PRICE_TO_INT.get(price_str, 2)
    display_name = place.get("displayName", {}).get("text", "")
    primary_type = place.get("primaryTypeDisplayName", {}).get("text", "Restaurant")
    address      = place.get("formattedAddress", "New York, NY")
    # Shorten address to neighbourhood (everything before the city)
    short_addr   = address.split(",")[0] if "," in address else address
    open_now     = (
        place.get("regularOpeningHours", {}).get("openNow", None)
    )

    return {
        "id":           place.get("id", ""),
        "name":         display_name,
        "cuisine":      primary_type,
        "price":        price_int,
        "price_str":    PRICE_INT_TO_STR.get(price_int, "$$"),
        "rating":       round(float(place.get("rating", 0)), 1),
        "review_count": place.get("userRatingCount", 0),
        "address":      short_addr,
        "full_address": address,
        "url":          place.get("googleMapsUri", ""),
        "open_now":     open_now,
        "types":        place.get("types", []),
    }


def _text_search(query: str, price_levels: list[int] | None = None, open_now: bool = False, max_results: int = 15) -> list[dict]:
    """
    Internal: run a single Google Places Text Search call.
    Returns a list of parsed restaurant dicts.
    """
    headers = {
        "Content-Type":   "application/json",
        "X-Goog-Api-Key": GOOGLE_PLACES_API_KEY,
        "X-Goog-FieldMask": FIELD_MASK,
    }
    body: dict = {
        "textQuery":      query,
        "maxResultCount": min(max_results, 20),  # API max is 20
        "locationBias": {
            "circle": {
                "center": {"latitude": NYC_LATITUDE, "longitude": NYC_LONGITUDE},
                "radius": NYC_RADIUS_METERS,
            }
        },
        "minRating": 3.8,
    }
    if open_now:
        body["openNow"] = True
    if price_levels:
        # Google Places (New) accepts priceLevels as a filter
        body["priceLevels"] = [
            list(GOOGLE_PRICE_TO_INT.keys())[list(GOOGLE_PRICE_TO_INT.values()).index(p)]
            for p in price_levels
            if p in GOOGLE_PRICE_TO_INT.values()
        ]

    try:
        resp = requests.post(TEXT_SEARCH_URL, json=body, headers=headers, timeout=10)
        resp.raise_for_status()
        places = resp.json().get("places", [])
        parsed = [_parse_place(p) for p in places]
        # Sort by rating desc, then review count
        parsed.sort(key=lambda r: (r["rating"], r["review_count"]), reverse=True)
        return parsed
    except requests.RequestException as e:
        logger.error("Google Places text search failed: %s", e)
        return []


def search_restaurants(
    cuisines: list[str],
    price_range: list[str],
    location: str = "New York City",
    limit: int = 15,
    open_now: bool = True,
) -> list[dict]:
    """
    Main search: given a list of cuisine preferences and price tiers,
    fetch up to `limit` restaurants via Google Places.

    Strategy: run one search per cuisine, merge, deduplicate, then trim.
    This gives better coverage than a single broad query.
    """
    price_ints = [int(p) for p in price_range if p.isdigit()]
    seen_ids   = set()
    results    = []

    for cuisine in (cuisines or ["restaurants"])[:4]:  # cap at 4 cuisine queries
        query = f"{CUISINE_TO_SEARCH.get(cuisine, cuisine + ' restaurant')} in {location}"
        batch = _text_search(query, price_levels=price_ints, open_now=open_now, max_results=10)
        for r in batch:
            if r["id"] not in seen_ids:
                seen_ids.add(r["id"])
                results.append(r)

    # If we didn't get enough, try a broad search
    if len(results) < 5:
        broad = _text_search(f"top rated restaurants in {location}", price_levels=price_ints, open_now=open_now, max_results=15)
        for r in broad:
            if r["id"] not in seen_ids:
                seen_ids.add(r["id"])
                results.append(r)

    # Filter by price if we have price data
    if price_ints:
        filtered = [r for r in results if r["price"] in price_ints]
        if filtered:
            results = filtered

    # Sort and trim
    results.sort(key=lambda r: (r["rating"], r["review_count"]), reverse=True)
    return results[:limit]


def search_by_query(query: str, price_range: list[str], location: str = "New York City") -> list[dict]:
    """
    Free-text search for guided discovery.
    E.g. query = "handmade pasta romantic" or "ramen under $30"
    """
    price_ints = [int(p) for p in price_range if p.isdigit()] if price_range else []
    full_query = f"{query} restaurant in {location}"
    return _text_search(full_query, price_levels=price_ints or None, open_now=False, max_results=15)


# ── Telegram formatting helpers ───────────────────────────────────────────

def escape_md(text: str) -> str:
    """Escape special MarkdownV2 characters for Telegram."""
    if not text:
        return ""
    special = r"\_*[]()~`>#+-=|{}.!"
    return "".join(f"\\{c}" if c in special else c for c in str(text))


def format_pick_text(r: dict, rank: int, rationale: str) -> str:
    """Format a single recommendation as a Telegram MarkdownV2 message block."""
    name     = escape_md(r.get("name", "?"))
    cuisine  = escape_md(r.get("cuisine", "?"))
    price    = escape_md(r.get("price_str", "$$"))
    rating   = r.get("rating", "")
    address  = escape_md(r.get("address", ""))
    reason   = escape_md(rationale)
    url      = r.get("url", "")

    open_tag = ""
    if r.get("open_now") is True:
        open_tag = " ✅ Open now"
    elif r.get("open_now") is False:
        open_tag = " ⏰ Check hours"

    return (
        f"*{rank}\\. {name}*{open_tag}\n"
        f"{cuisine} \\| {price} \\| ⭐ {rating}\n"
        f"📍 {address}\n"
        f"\n💡 _{reason}_\n"
        f"\n[View on Google Maps]({url})"
    )
