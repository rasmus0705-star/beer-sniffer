"""Scraper for Brygshoppen's approved daily BeerSniffer CSV feed."""

import csv
import io
import re

import requests

from app.utils.detect_type import detect_type
from app.utils.slugify import is_valid_brewery

SHOP_NAME = "Brygshoppen"
SHOP_PLATFORM = "feed"
SHOP_URL = "https://brygshoppen.dk"
SHOP_SHIPPING = None

FEED_URL = (
    "https://script.google.com/macros/s/"
    "AKfycbx_b_U3qdIQ0lTTHv2AQcGpi4SuGFvvtEnO7oVhTy-2pi0DcL9rAwWbbh-jAyR3x3QP-w/exec"
    "?feed=beersniffer"
)
FEED_HEADERS = {
    "User-Agent": "BeerSniffer/1.0 (+https://beersniffer.dk)",
    "Accept": "text/csv,text/plain;q=0.9,*/*;q=0.8",
}
REQUIRED_COLUMNS = {
    "id", "title", "brewery", "type", "best_before", "price",
    "regular_price", "currency", "availability", "link", "image",
}


def _number(value):
    value = (value or "").strip().replace(" ", "")
    if not value:
        return None
    # Feed prices use decimal dots, but accept Danish decimal commas as well.
    if "," in value and "." not in value:
        value = value.replace(",", ".")
    else:
        value = value.replace(",", "")
    try:
        return float(value)
    except ValueError:
        return None


def _in_stock(value):
    return (value or "").strip().casefold() in {
        "in_stock", "in stock", "available", "true", "1", "ja",
    }


def _product_details(title, brewery, product_type):
    volume = None
    match = re.search(r"(\d+(?:[.,]\d+)?)\s*(cl|ml|l)\b", title, re.IGNORECASE)
    if match:
        volume = float(match.group(1).replace(",", "."))
        unit = match.group(2).casefold()
        if unit == "l":
            volume *= 100
        elif unit == "ml":
            volume /= 10
        if volume > 75:
            volume = None

    abv_match = re.search(r"(\d+(?:[.,]\d+)?)\s*%", title)
    abv = float(abv_match.group(1).replace(",", ".")) if abv_match else None

    brewery = (brewery or "").strip() or None
    if brewery and not is_valid_brewery(brewery):
        brewery = None
    if not brewery and " - " in title:
        candidate = title.split(" - ", 1)[0].strip()
        if is_valid_brewery(candidate):
            brewery = candidate

    product_type = (product_type or "").strip() or detect_type(title)
    return volume, abv, brewery, product_type


def scrape_brygshoppen():
    """Fetch today's CSV once and keep the cheapest available date variant per beer."""
    response = requests.get(FEED_URL, headers=FEED_HEADERS, timeout=(10, 60))
    response.raise_for_status()

    text = response.content.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    columns = {column.strip() for column in (reader.fieldnames or []) if column}
    missing = REQUIRED_COLUMNS - columns
    if missing:
        raise ValueError(f"Brygshoppen-feed mangler kolonner: {', '.join(sorted(missing))}")

    # The feed has one row per dated variant. Keep the cheapest available
    # variant for each beer so the price and direct variant URL stay together.
    cheapest_by_beer = {}
    rows_seen = 0
    for row in reader:
        rows_seen += 1
        title = (row.get("title") or "").strip()
        if not title or not _in_stock(row.get("availability")):
            continue
        if (row.get("currency") or "").strip().upper() != "DKK":
            continue

        price = _number(row.get("price"))
        if price is None or price <= 5:
            continue

        regular_price = _number(row.get("regular_price"))
        old_price = regular_price if regular_price and regular_price > price else None
        discount = round((old_price - price) / old_price * 100, 1) if old_price else None

        volume, abv, brewery, product_type = _product_details(
            title, row.get("brewery"), row.get("type")
        )
        item = {
            "name": title,
            "price": price,
            "old_price": old_price,
            "discount_pct": discount,
            "url": (row.get("link") or "").strip(),
            "shop_name": SHOP_NAME,
            "volume_cl": volume,
            "abv": abv,
            "image": (row.get("image") or "").strip() or None,
            "type": product_type,
            "brewery": brewery,
            "category": "øl",
            "description": None,
        }
        key = (title.casefold(), (brewery or "").casefold(), volume, abv)
        current = cheapest_by_beer.get(key)
        if current is None or price < current["price"]:
            cheapest_by_beer[key] = item

    items = list(cheapest_by_beer.values())
    print(f"📦 Brygshoppen-feed: {rows_seen} varianter læst, {len(items)} øl på lager")
    return items


if __name__ == "__main__":
    items = scrape_brygshoppen()
    print(f"✅ Total: {len(items)} øl")
