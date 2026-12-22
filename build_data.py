"""
build_data.py — Lokal daglig opdatering af BeerSniffer.

Workflow:
1. Kører alle 6 scrapers
2. Gemmer i Supabase (samme som før — bevarer historik)
3. Eksporterer grupperet ølliste til data.json (frontend læser denne)

Kør med: python build_data.py
"""

import json
import os
import re
import sys
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from dotenv import load_dotenv
from sqlalchemy import and_, create_engine, select
from sqlalchemy.orm import sessionmaker

# Indlæs DB_URL fra .env
load_dotenv()

from app.database import Base, SessionLocal
from app.models import Beer, Price, PriceHistory, PriceAlert
from sqlalchemy import func
from sqlalchemy.orm import joinedload

from shops import DISABLED_SHOPS, get_scrapers, get_shopify_names

from app.services.ingest import ingest_batch
from app.utils.overrides import load_fejlliste, apply_overrides, write_fejlliste, load_brewery_aliases
from app.utils.utc import utcnow_naive
from app.services.matching import set_brewery_aliases
from app.services.matching import (
    normalize_for_matching,
    style_fingerprint,
    styles_compatible,
    volumes_compatible,
    abv_compatible,
    breweries_compatible,
    variants_compatible,
    similarity_score,
    has_meaningful_overlap,
    required_threshold,
    MATCH_THRESHOLD,
)


# BEER-VÆRKTØJ: spærre mod store fald (start)
COUNTS_FILE = "scrape_counts.json"
FALD_GRAENSE = 0.20      # stop, hvis en butik er faldet mere end 20 % siden sidste godkendte kørsel
OPTIONAL_LIVE_SHOPS = frozenset({"ØL2GO"})
FALD_MIN_FOER = 30       # kun butikker, der havde mindst så mange varer sidst


def _indlaes_tal():
    try:
        with open(COUNTS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _find_fald(results, foer, graense=FALD_GRAENSE, minimum=FALD_MIN_FOER):
    """[(butik, før, nu)] for butikker, der er faldet mere end grænsen siden sidst."""
    fald = []
    for shop, nu in results.items():
        gammel = foer.get(shop)
        if isinstance(nu, int) and isinstance(gammel, int) and gammel >= minimum and nu < gammel * (1 - graense):
            fald.append((shop, gammel, nu))
    return fald


def _gem_tal(results):
    tal = _indlaes_tal()
    for shop, n in results.items():
        if isinstance(n, int) and n > 0:
            tal[shop] = n
    try:
        with open(COUNTS_FILE, "w", encoding="utf-8") as f:
            json.dump(tal, f, ensure_ascii=False, indent=1)
    except OSError:
        pass
# BEER-VÆRKTØJ (slut)


# BEER-VÆRKTØJ: bryggeri-udledning (start)
_STIL_ORD = {"ipa", "dipa", "tipa", "neipa", "stout", "porter", "sour", "gose", "lager", "pilsner", "pils", "ale", "weisse", "weizen", "saison",
             "lambic", "gueuze", "kriek", "witbier", "hvedeøl", "øl", "beer", "brew", "brewing", "bryg", "bryghus", "brewery", "collab", "special",
             "limited", "imperial", "double", "triple", "pale", "india", "session"}


def _norm_navn(s):
    s = (s or "").replace("’", "'").replace("`", "'").replace("´", "'")
    return " ".join(s.lower().split())


def udled_bryggeri(items):
    """Fyld manglende bryggeri ud fra navnet, når det begynder med et kendt bryggeri.
    Kendt = optræder som bryggeri på mindst 2 varer og ligner ikke en stilart. Længste match vinder. Rører aldrig et udfyldt bryggeri."""
    antal = {}
    for it in items:
        b = (it.get("brewery") or "").strip()
        if b:
            antal.setdefault(_norm_navn(b), [b, 0])[1] += 1
    kendte = {k: v[0] for k, v in antal.items()
              if v[1] >= 2 and 3 <= len(k) <= 40 and not any(c.isdigit() for c in k) and k not in _STIL_ORD}
    per_foerste = {}
    for k in kendte:
        per_foerste.setdefault(k.split(" ", 1)[0], []).append(k)
    for lst in per_foerste.values():
        lst.sort(key=len, reverse=True)
    n = 0
    for it in items:
        if (it.get("brewery") or "").strip():
            continue
        navn = _norm_navn(it.get("name"))
        foerste = navn.split(" ", 1)[0] if navn else ""
        for k in per_foerste.get(foerste, ()):
            if navn.startswith(k + " ") and len(navn) > len(k) + 1:
                it["brewery"] = kendte[k]
                n += 1
                break
    return n
# BEER-VÆRKTØJ: bryggeri-udledning (slut)


def run_all_scrapers(*, scrapers_override=None, shopify_names_override=None,
                     cache_dir=None, sleep_fn=time.sleep, shop_pause=(15, 30)):
    """Kører alle scrapers parallelt. Hver scraper rammer sin egen butik,
    så den enkelte butik belastes ikke mere end før. Resultaterne samles
    i samme rækkefølge som get_scrapers(), så ingest/matching er uændret."""
    from concurrent.futures import ThreadPoolExecutor
    import random
    from app.utils.scrape_cache import load_shop_cache, save_shop_cache
    from app.utils.shopify import ShopifyFejl

    scrapers = scrapers_override if scrapers_override is not None else get_scrapers()

    def _koer(name, func):
        t0 = time.time()
        try:
            items = list(func())
            return name, items, None, time.time() - t0
        except Exception as e:
            return name, [], e, time.time() - t0

    # Shopify-kilderne kører serielt. Ved to side-1 429-fejl i træk åbnes
    # kredsløbsafbryderen, og resten bruger kun en gyldig cache (højst 14 dage).
    SHOPIFY = set(shopify_names_override if shopify_names_override is not None else get_shopify_names())
    seriel = [(n, f) for n, f in scrapers if n in SHOPIFY]
    parallel = [(n, f) for n, f in scrapers if n not in SHOPIFY]

    def _koer_seriel():
        ud = {}
        blocked = False
        consecutive_first_page_429 = 0
        for i, (name, func) in enumerate(seriel):
            if blocked:
                ud[name] = (name, [], ShopifyFejl(
                    "sprunget over efter to Shopify 429-fejl på side 1", status_code=429, page=1
                ), 0.0)
                continue
            if i:
                wait = random.uniform(*shop_pause)
                if wait:
                    print(f"   ⏳ Shopify-pause før {name}: {wait:.0f}s")
                    sleep_fn(wait)
            result = _koer(name, func)
            _name, items, err, _sek = result
            if err and getattr(err, "status_code", None) == 429 and getattr(err, "page", None) == 1:
                consecutive_first_page_429 += 1
                if consecutive_first_page_429 >= 2:
                    blocked = True
                    print("   🛑 Shopify-afbryder slået til efter to 429-fejl på første side; springer resterende butikker over.")
            else:
                consecutive_first_page_429 = 0
            ud[name] = result
        return ud

    print(f"\n🍺 Kører {len(parallel)} scrapers parallelt + {len(seriel)} Shopify-butikker i rækkefølge...")
    with ThreadPoolExecutor(max_workers=len(parallel) + 1) as pool:
        f_seriel = pool.submit(_koer_seriel)
        f_par = {name: pool.submit(_koer, name, func) for name, func in parallel}
        seriel_res = f_seriel.result()
        resultater = [
            seriel_res[name] if name in seriel_res else f_par[name].result()
            for name, _ in scrapers
        ]

    all_items = []
    results = {}
    errors = {}
    fallback_info = {}
    print(f"\n⏱ Tid pr. scraper:")
    for name, items, err, sek in resultater:
        if name in SHOPIFY:
            if not err and items:
                fetched_at = save_shop_cache(name, items, cache_dir=cache_dir)
                if fetched_at:
                    print(f"   💾 {name}: frisk cache gemt ({fetched_at})")
            else:
                cached = load_shop_cache(name, cache_dir=cache_dir)
                if cached:
                    items, fetched_at = cached
                    fallback_info[name] = {"fetched_at": fetched_at, "error": str(err or "tomt resultat")}
                    age_text = datetime.fromisoformat(fetched_at).astimezone().strftime("%d-%m %H:%M")
                    print(f"   ♻️ {name}: {len(items)} produkter fra cache (hentet {age_text}) — {err or 'tomt resultat'}")
                    err = None
        if err:
            results[name] = 0 if not items else None
            errors[name] = str(err)
            print(f"   ❌ {name}: {err} ({sek:.1f}s)")
        else:
            all_items.extend(items)
            results[name] = len(items)
            if name not in fallback_info:
                _ikon = "✅" if items else "⚠️"
                print(f"   {_ikon} {name}: {len(items)} produkter ({sek:.1f}s)")

    return all_items, results, fallback_info, errors


def build_beer_list_from_db(db, *, unavailable_shops=()):
    """
    Genopbygger den grupperede ølliste fra databasen.
    Samme logik som beers.py /beers endpoint.
    """
    excluded_shops = DISABLED_SHOPS.union(unavailable_shops)
    beers = db.query(Beer).options(joinedload(Beer.prices)).all()
    beers = sorted(beers, key=lambda b: len(b.prices or []), reverse=True)

    grouped = {}
    counter = 0

    for beer in beers:
        beer_prices = [p for p in beer.prices if p.shop_name not in excluded_shops]
        if not beer_prices:
            continue

        description = re.sub(r"\bBeermatch\s+Notes\b", "", beer.description or "",
                             flags=re.IGNORECASE).strip()
        description = re.sub(
            r"\s*Beershoppen beskriver tilsvarende[^.<]*(?:\.)?", "", description,
            flags=re.IGNORECASE,
        ).strip()

        norm = normalize_for_matching(beer.name)
        fp = style_fingerprint(beer.name)
        vol = beer.volume_cl
        abv = beer.abv
        brewery = beer.brewery

        best_key = None
        best_score = 0.0
        best_threshold = MATCH_THRESHOLD

        for key, g in grouped.items():
            if not styles_compatible(fp, g["_fingerprint"]):
                continue
            if not volumes_compatible(vol, g.get("volume_cl")):
                continue
            if not abv_compatible(abv, g.get("abv")):
                continue
            if not breweries_compatible(brewery, g.get("brewery"), beer.name, g.get("name")):
                continue
            if not variants_compatible(beer.name, g.get("name")):
                continue
            if not has_meaningful_overlap(beer.name, g.get("name")):
                continue

            score = similarity_score(
                norm, g["_normalized"],
                abv, g.get("abv"),
                brewery, g.get("brewery"),
                fp, g["_fingerprint"],
            )

            threshold = required_threshold(
                abv, g.get("abv"),
                vol, g.get("volume_cl"),
                brewery, g.get("brewery"),
            )

            if score > best_score:
                best_score = score
                best_key = key
                best_threshold = threshold

        if best_key and best_score >= best_threshold:
            target = grouped[best_key]
            if beer.id < target["id"]:
                target["id"] = beer.id
                target["slug"] = beer.slug
            if description and (
                not target.get("description")
                or len(description) > len(target["description"])
            ):
                target["description"] = description
            target.setdefault("_all_ids", [target["id"]]).append(beer.id)
            for p in beer_prices:
                target["prices"].append({
                    "shop_name": p.shop_name,
                    "price": p.price_dkk,
                    "url": p.url,
                    "discount_pct": p.discount_pct or 0,
                    "old_price": p.old_price if hasattr(p, "old_price") else None,
                })
            if not target.get("image") and beer.image:
                target["image"] = beer.image
            if not target.get("brewery") and brewery:
                target["brewery"] = brewery
            if not target.get("type") and beer.type:
                target["type"] = beer.type
            if target.get("abv") is None and abv is not None:
                target["abv"] = abv
            if target.get("volume_cl") is None and vol is not None:
                target["volume_cl"] = vol
            target["_fingerprint"] = target["_fingerprint"] | fp
        else:
            counter += 1
            key = f"g_{counter}"
            grouped[key] = {
                "id": beer.id,
                "slug": beer.slug,
                "description": description,
                "_all_ids": [beer.id],
                "name": beer.name,
                "image": beer.image,
                "type": beer.type,
                "abv": abv,
                "volume_cl": vol,
                "brewery": brewery,
                "category": beer.category if hasattr(beer, "category") else None,
                "_normalized": norm,
                "_fingerprint": fp,
                "prices": [
                    {
                        "shop_name": p.shop_name,
                        "price": p.price_dkk,
                        "url": p.url,
                        "discount_pct": p.discount_pct or 0,
                        "old_price": p.old_price if hasattr(p, "old_price") else None,
                    }
                    for p in beer_prices
                ],
            }

    # Færdiggør hver gruppe
    result = []
    for g in grouped.values():
        # Dedupliker shops (behold billigste hvis samme shop flere gange)
        unique_shops = {}
        for p in g["prices"]:
            shop = p["shop_name"]
            if shop not in unique_shops or p["price"] < unique_shops[shop]["price"]:
                unique_shops[shop] = p

        prices = sorted(unique_shops.values(), key=lambda x: x["price"])
        if not prices:
            continue

        cheapest = prices[0]
        max_discount = max((p["discount_pct"] or 0) for p in prices)

        # Fjern interne nøgler
        g.pop("_normalized", None)
        g.pop("_fingerprint", None)

        g["prices"] = prices
        g["cheapest_price"] = cheapest["price"]
        g["min_price"] = cheapest["price"]
        g["shop"] = cheapest["shop_name"]
        g["discount_pct"] = cheapest["discount_pct"]
        g["max_discount_pct"] = max_discount

        result.append(g)

    # Sortér efter billigste pris
    result.sort(key=lambda b: b["cheapest_price"])

    return result


def build_price_history(db, beer_list, days=90, min_points=2):
    """
    Bygger price_history.json: {slug: [{date, price}, ...]}
    Én samlet forespørgsel til PriceHistory for alle relevante id'er,
    fremfor én forespørgsel pr. øl (samme performance-lektie som ingest.py).
    Viser billigste pris PÅ TVÆRS AF BUTIKKER pr. dag.
    """
    all_ids = set()
    for b in beer_list:
        all_ids.update(b.get("_all_ids", []))

    if not all_ids:
        print("   Ingen id'er fundet — springer prishistorik over")
        return

    cutoff = utcnow_naive() - timedelta(days=days)
    rows = (
        db.query(PriceHistory.beer_id, PriceHistory.price_dkk, PriceHistory.created_at)
        .filter(PriceHistory.beer_id.in_(all_ids))
        .filter(PriceHistory.shop_name.notin_(DISABLED_SHOPS))
        .filter(PriceHistory.created_at >= cutoff)
        .all()
    )

    # beer_id -> {dato: billigste pris den dag}
    by_id = {}
    for beer_id, price, created_at in rows:
        date_str = created_at.strftime("%Y-%m-%d")
        d = by_id.setdefault(beer_id, {})
        if date_str not in d or price < d[date_str]:
            d[date_str] = price

    history_out = {}
    _implausible_drops = []
    for b in beer_list:
        slug = b.get("slug")
        ids = b.get("_all_ids", [])
        if not slug or not ids:
            continue
        merged = {}
        for bid in ids:
            for date_str, price in by_id.get(bid, {}).items():
                if date_str not in merged or price < merged[date_str]:
                    merged[date_str] = price
        if len(merged) < min_points:
            continue
        history_out[slug] = [
            {"date": d, "price": p} for d, p in sorted(merged.items())
        ]

        # Prisaendring over de seneste ~7 dage — bruges til 📉-badge
        # paa forsiden. Tidligste pris i vinduet vs. nyeste.
        _week_cutoff = (utcnow_naive() - timedelta(days=8)).strftime("%Y-%m-%d")
        _recent = [(d, p) for d, p in sorted(merged.items()) if d >= _week_cutoff]
        if len(_recent) >= 2:
            _ref_price = _recent[0][1]
            _change = round(_recent[-1][1] - _ref_price, 2)
            if abs(_change) >= 1:
                # Plausibilitets-gate (prisloft): et aegte prisfald —
                # ogsaa store udloebsrabatter paa 80%+ — har en udgangs-
                # pris, der ligner hvad oellen faktisk koster i dag
                # (andre butikkers pris eller old_price). En falsk match
                # i historikken (kasse vs. enkeltdaase) har en udgangs-
                # pris langt over alt, hvad oellen koster nogen steder.
                _ceiling = 0
                for _p in b.get("prices", []):
                    _ceiling = max(
                        _ceiling,
                        _p.get("price_dkk") or _p.get("price") or 0,
                        _p.get("old_price") or 0,
                    )
                if _change >= 0:
                    _plausible = True
                else:
                    _pct = abs(_change) / _ref_price if _ref_price > 0 else 0
                    # Frasortér kun naar BEGGE alarmklokker ringer:
                    # faldet er ekstremt (>60%) OG referenceprisen har
                    # ingen stoette i nutidens priser (old_price eller
                    # andre butikker). Store men bekraeftede udloebs-
                    # rabatter (80%+) passerer via loftet; moderate fald
                    # (<=60%) passerer altid.
                    _plausible = _pct <= 0.60 or (_ceiling > 0 and _ref_price <= _ceiling * 1.3)
                if _plausible:
                    b["price_change_7d"] = _change
                else:
                    _implausible_drops.append((slug, _ref_price, _recent[-1][1]))

    with open("price_history.json", "w", encoding="utf-8") as f:
        json.dump(history_out, f, ensure_ascii=False)

    print(f"   {len(history_out)} øl fik en prishistorik-graf (ud af {len(beer_list)} i alt)")
    if _implausible_drops:
        print(f"   ⚠️ {len(_implausible_drops)} usandsynlige prisfald frasorteret (>60% fald uden stoette i nutidens priser — sandsynligvis falske matches):")
        for _slug, _old_p, _new_p in _implausible_drops[:10]:
            print(f"      {_old_p:8.2f} → {_new_p:8.2f} kr   {_slug}")
        if len(_implausible_drops) > 10:
            print(f"      ... og {len(_implausible_drops) - 10} flere")


@contextmanager
def build_session(no_db_write=False):
    """Åbn build-session; lokal build bruger en isoleret SQLite-kopi af databasen."""
    if not no_db_write:
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()
        return

    local_engine = create_engine("sqlite:///:memory:")
    try:
        Base.metadata.create_all(local_engine)
        source_db = SessionLocal()
        try:
            print("\n📥 BEER_NO_PUSH: læser databasegrundlag til lokal SQLite-kopi...")
            source_rows = {}
            for model in (Beer, Price, PriceAlert):
                source_rows[model] = [
                    dict(row)
                    for row in source_db.execute(select(model.__table__)).mappings()
                ]

            # Ingest skal kende seneste historikpris pr. øl/butik. Frontendens
            # prishistorik bruger kun de seneste 90 dage, så kopien behøver ikke
            # resten af den ofte langt større historiktabel.
            history = PriceHistory.__table__
            cutoff = utcnow_naive() - timedelta(days=90)
            latest_history = (
                select(
                    history.c.beer_id,
                    history.c.shop_name,
                    func.max(history.c.created_at).label("created_at"),
                )
                .group_by(history.c.beer_id, history.c.shop_name)
                .subquery()
            )
            latest_stmt = select(history).join(
                latest_history,
                and_(
                    history.c.beer_id == latest_history.c.beer_id,
                    history.c.shop_name == latest_history.c.shop_name,
                    history.c.created_at == latest_history.c.created_at,
                ),
            )
            recent_stmt = select(history).where(history.c.created_at >= cutoff)
            history_rows = {
                row["id"]: dict(row)
                for stmt in (latest_stmt, recent_stmt)
                for row in source_db.execute(stmt).mappings()
            }
            source_rows[PriceHistory] = list(history_rows.values())
        finally:
            source_db.close()

        with local_engine.begin() as connection:
            for model in (Beer, Price, PriceHistory, PriceAlert):
                rows = source_rows[model]
                if rows:
                    connection.execute(model.__table__.insert(), rows)
                print(f"   {model.__tablename__}: {len(rows)} rækker kopieret")

        local_session_factory = sessionmaker(bind=local_engine)
        db = local_session_factory()
        try:
            yield db
        finally:
            db.close()
    finally:
        local_engine.dispose()


import re as _navne_re

_MOJIBAKE_MARKERS = ("\u00c2", "\u00c3", "\u00e2\u20ac")

# Kendte mojibake-sekvenser -> korrekt tegn. Bruges naar fuld
# re-dekodning ikke er mulig, fordi strengen OGSAA indeholder aegte
# non-ASCII (fx 'Ängla-Pils Â· ...'). Laengste sekvenser foerst.
_MOJIBAKE_MAP = (
    ("\u00e2\u20ac\u201c", "\u2013"),
    ("\u00e2\u20ac\u2122", "\u2019"),
    ("\u00c3\u00a6", "\u00e6"),
    ("\u00c3\u00b8", "\u00f8"),
    ("\u00c3\u00a5", "\u00e5"),
    ("\u00c3\u00a9", "\u00e9"),
    ("\u00c3\u00bc", "\u00fc"),
    ("\u00c3\u00a4", "\u00e4"),
    ("\u00c3\u00b6", "\u00f6"),
    ("\u00c2\u00b7", "\u00b7"),
    ("\u00c2\u00a0", " "),
)

def _fix_mojibake(s):
    """Reparer UTF-8-tekst fejllaest som Latin-1 ('Â·' -> '·').
    Foerst forsoeges fuld re-dekodning (bedst naar hele strengen er
    mojibake). Fejler den — eller hjaelper den ikke — rettes kendte
    sekvenser punktvis via _MOJIBAKE_MAP."""
    if not s or not any(m in s for m in _MOJIBAKE_MARKERS):
        return s
    try:
        repaired = s.encode("latin-1").decode("utf-8")
        before = sum(s.count(m) for m in _MOJIBAKE_MARKERS)
        after = sum(repaired.count(m) for m in _MOJIBAKE_MARKERS)
        if after < before:
            return repaired
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    for _bad, _good in _MOJIBAKE_MAP:
        s = s.replace(_bad, _good)
    return s

_BEST_FOER_RE = _navne_re.compile(
    r"\s*[\u2013\-\u2014]?\s*(BEDST\s*F\u00d8R|BEST\s*BEFORE)\s*:?\s*"
    r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\s*",
    _navne_re.IGNORECASE,
)
_DUP_PAK_RE = _navne_re.compile(r"(\(\d+\s*stk\.?\))(\s*\1)+", _navne_re.IGNORECASE)

def sanitize_item_names(item, strip_kategori=False):
    """Renser navne-stoej fra kilderne: mojibake, BEDST FOER-datoer og
    dublerede pak-angivelser. Facit anvendes EFTER og vinder stadig.
    strip_kategori: fjern ogsaa '– Øl'-kategorisuffiks — KUN til
    output/visning; paa input-siden er navnet oellens identitet i
    matchingen, og suffiks-fjernelse dér skaber dublet-raekker."""
    name = item.get("name")
    if name:
        name = _fix_mojibake(name)
        name = _BEST_FOER_RE.sub(" ", name)
        name = _DUP_PAK_RE.sub(r"\1", name)
        name = _navne_re.sub(r"\s{2,}", " ", name).strip(" -\u2013\u2014,")
        if strip_kategori:
            # Vild med Vins kategorisuffiks tilfoerer intet i visningen
            name = _navne_re.sub(r"\s*[,\-\u2013\u2014]\s*\u00d8l\s*$", "", name).strip()
        item["name"] = name
    for _f in ("brewery", "description", "type"):
        _v = item.get(_f)
        if _v:
            _v = _fix_mojibake(_v)
            if _f == "description":
                _v = _BEST_FOER_RE.sub(" ", _v)
                _v = _navne_re.sub(r"\s{2,}", " ", _v).strip()
            item[_f] = _v


def simulate_shopify_429(names):
    """Offline dry-run of the Shopify circuit breaker, cache, age gate and guard."""
    from datetime import datetime, timedelta, timezone
    from tempfile import TemporaryDirectory
    from app.utils.scrape_cache import save_shop_cache
    from app.utils.shopify import ShopifyFejl

    all_scrapers = get_scrapers()
    shopify_names = get_shopify_names()
    selected = [name.strip() for name in names.split(",") if name.strip()]
    unknown = sorted(set(selected) - set(shopify_names))
    if len(selected) < 2 or unknown:
        raise ValueError(f"Angiv mindst to kendte Shopify-butikker. Ukendte: {', '.join(unknown) or 'ingen'}")

    # The selected failures run first in this isolated harness, so the dry-run
    # deterministically tests the two-failure breaker without touching a shop.
    reordered = [(n, f) for n, f in all_scrapers if n in selected]
    reordered += [(n, f) for n, f in all_scrapers if n not in selected]
    fixtures = {name: [{"name": f"Testøl {name}", "price": 25.0, "shop_name": name}]
                for name, _ in reordered}

    def run_simulation(expired_shop=None):
        with TemporaryDirectory(prefix="beersniffer-429-") as temp_cache:
            old = datetime.now(timezone.utc) - timedelta(days=15)
            recent = datetime.now(timezone.utc) - timedelta(hours=1)
            for shop in shopify_names:
                save_shop_cache(shop, fixtures[shop], cache_dir=temp_cache,
                                now=old if shop == expired_shop else recent)

            simulated = []
            for shop, _func in reordered:
                if shop in shopify_names:
                    if shop in selected:
                        def fail(shop=shop):
                            raise ShopifyFejl(f"SIMULERET HTTP 429 for {shop}", status_code=429, page=1)
                        simulated.append((shop, fail))
                    else:
                        simulated.append((shop, lambda shop=shop: fixtures[shop]))
                else:
                    simulated.append((shop, lambda shop=shop: fixtures[shop]))
            return run_all_scrapers(
                scrapers_override=simulated,
                shopify_names_override=shopify_names,
                cache_dir=temp_cache,
                sleep_fn=lambda _seconds: None,
                shop_pause=(0, 0),
            )

    items, results, fallback, errors = run_simulation()
    if any(name not in fallback for name in shopify_names):
        raise AssertionError("Cachefallback/afbryder blev ikke brugt for alle Shopify-butikker")
    if any(not item.get("_stale_cache") for item in items if item["shop_name"] in shopify_names):
        raise AssertionError("Fallback-produkter blev ikke markeret som forældede")
    if errors:
        raise AssertionError(f"Frisk cache skulle forhindre manglende butikker: {errors}")
    if _find_fald(results, results):
        raise AssertionError("Fallback-tællinger udløste fejlagtigt faldtjekket")
    print("✅ Simulering: to 429-fejl slog afbryderen til; resten blev sprunget over.")
    print("✅ Simulering: gyldig cache blev indlæst og markeret forældet; faldtjekket accepterede tællingerne.")

    items, results, fallback, errors = run_simulation(expired_shop=shopify_names[-1])
    if results.get(shopify_names[-1]) != 0 or shopify_names[-1] in fallback:
        raise AssertionError("Cache ældre end 14 dage skulle tælle som manglende butik")
    missing = [name for name, count in results.items() if not isinstance(count, int) or count == 0]
    if shopify_names[-1] not in missing:
        raise AssertionError("STOP-værnet fangede ikke den udløbne cache")
    print("✅ Simulering: cache ældre end 14 dage blev afvist og ville stoppe buildet.")

    # A successful offline run also verifies that live results refresh every cache.
    with TemporaryDirectory(prefix="beersniffer-cache-") as temp_cache:
        offline_all = [(shop, lambda shop=shop: fixtures[shop]) for shop, _func in reordered]
        run_all_scrapers(
            scrapers_override=offline_all,
            shopify_names_override=shopify_names,
            cache_dir=temp_cache,
            sleep_fn=lambda _seconds: None,
            shop_pause=(0, 0),
        )
        from app.utils.scrape_cache import load_shop_cache
        if any(load_shop_cache(shop, cache_dir=temp_cache) is None for shop in shopify_names):
            raise AssertionError("En vellykket butikskørsel gemte ikke alle Shopify-cacher")
    print("✅ Simulering: vellykkede resultater opdaterede alle Shopify-cachefiler.")


def _push_scrape_commit():
    """Push this scrape, reconciling a concurrent generated-data push safely."""
    first_push = subprocess.run(["git", "push"], capture_output=True, text=True)
    if first_push.returncode == 0:
        return

    print("\nGitHub blev opdateret under scrapingen; henter seneste master og proever igen...")
    fetch = subprocess.run(["git", "fetch", "origin"], capture_output=True, text=True)
    if fetch.returncode != 0:
        detail = fetch.stderr.strip() or fetch.stdout.strip()
        raise RuntimeError(f"Git fetch fejlede efter afvist push: {detail}")

    already_pushed = subprocess.run(
        ["git", "merge-base", "--is-ancestor", "HEAD", "origin/master"]
    )
    if already_pushed.returncode == 0:
        print("Committen ligger allerede paa GitHub.")
        return

    remote_is_ancestor = subprocess.run(
        ["git", "merge-base", "--is-ancestor", "origin/master", "HEAD"]
    )
    if remote_is_ancestor.returncode == 0:
        retry = subprocess.run(["git", "push"], capture_output=True, text=True)
        if retry.returncode == 0:
            return
        detail = retry.stderr.strip() or retry.stdout.strip()
        raise RuntimeError(f"Git push fejlede igen: {detail}")

    base = subprocess.run(
        ["git", "merge-base", "HEAD", "origin/master"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    incoming = subprocess.run(
        ["git", "diff", "--name-only", f"{base}..origin/master"],
        capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    generated_files = {
        "data.json", "price_history.json", "fejlliste.xlsx", "index.html",
        "prisfald.html", "sitemap.xml", "manifest.webmanifest", "sw.js",
        "icon-192.png", "icon-512.png", "icon-maskable-512.png",
        "apple-touch-icon.png", "logo-hero.png", "theme.css", "theme.js",
    }
    unexpected = [
        path for path in incoming
        if path not in generated_files
        and not path.startswith(("ol/", "bryggeri/", "fonts/"))
    ]
    if unexpected:
        raise RuntimeError(
            "GitHub har ogsaa kodeaendringer; ingen automatisk sammenfoejning "
            "blev foretaget. Hent og gennemgaa disse foerst: "
            + ", ".join(unexpected[:10])
        )

    merge = subprocess.run(
        ["git", "merge", "-s", "ours", "--no-edit", "-m",
         "Reconcile concurrent BeerSniffer scrape", "origin/master"],
        capture_output=True, text=True,
    )
    if merge.returncode != 0:
        detail = merge.stderr.strip() or merge.stdout.strip()
        raise RuntimeError(f"Kunne ikke sammenfoeje scrape-commits: {detail}")

    retry = subprocess.run(["git", "push"], capture_output=True, text=True)
    if retry.returncode != 0:
        detail = retry.stderr.strip() or retry.stdout.strip()
        raise RuntimeError(f"Git push fejlede efter sammenfoejning: {detail}")


def unavailable_product_pages(beer_list, unavailable_shops, snapshot_path="data.json"):
    """Hold tidligere offentlige links i live uden at vise en gammel pris."""
    try:
        with open(snapshot_path, encoding="utf-8") as file:
            previous = json.load(file)
    except (OSError, ValueError):
        return []

    live_slugs = {beer["slug"] for beer in beer_list if beer.get("slug")}
    pages = {}
    for beer in previous.get("unavailable_products", []):
        slug = beer.get("slug")
        if slug and slug not in live_slugs:
            pages[slug] = beer
    for beer in previous.get("beers", []):
        slug = beer.get("slug")
        if not slug or slug in live_slugs:
            continue
        if any(price["shop_name"] in unavailable_shops for price in beer.get("prices", [])):
            pages[slug] = {"slug": slug, "name": beer["name"]}
    return list(pages.values())


def main():
    simulation_arg = next((arg for arg in sys.argv if arg.startswith("--simuler-429=")), None)
    if simulation_arg is None and "--simuler-429" in sys.argv:
        index = sys.argv.index("--simuler-429")
        simulation_arg = sys.argv[index + 1] if index + 1 < len(sys.argv) else ""
    if simulation_arg is not None:
        simulate_shopify_429(simulation_arg.split("=", 1)[1] if simulation_arg.startswith("--simuler-429=") else simulation_arg)
        return

    start_time = time.time()
    print("=" * 60)
    print(f"🍺 BeerSniffer — Daglig opdatering")
    print(f"   Tidspunkt: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 60)

    from app.utils.scrape_cache import seed_shop_caches_from_snapshot
    seeded = seed_shop_caches_from_snapshot(get_shopify_names())
    for shop, count in seeded.items():
        print(f"♻️ {shop}: cache initialiseret fra seneste data.json ({count} produkter)")

    # 1. Kør alle scrapers
    items, results, fallback_info, scrape_errors = run_all_scrapers()

    print(f"\n📊 Scraping resultat:")
    for shop, count in results.items():
        if shop in fallback_info:
            entry = fallback_info[shop]
            age_text = datetime.fromisoformat(entry["fetched_at"]).astimezone().strftime("%d-%m %H:%M")
            print(f"   ♻️ {shop}: {count} fra cache hentet {age_text} — {entry['error']}")
        elif shop in scrape_errors:
            print(f"   ❌ {shop}: {scrape_errors[shop]}")
        else:
            print(f"   {shop}: {count}")
    print(f"   TOTAL: {len(items)} produkter")

    if not items:
        print("\n❌ Ingen items hentet — afbryder")
        sys.exit(1)

    unavailable_shops = {shop for shop, count in results.items() if not isinstance(count, int) or count <= 0}
    required_missing = unavailable_shops - OPTIONAL_LIVE_SHOPS
    if required_missing:
        print(f"\n❌ STOP: ingen produkter fra {', '.join(sorted(required_missing))}.")
        print("   Intet er gemt eller pushet. De manglende butikker har ingen gyldig reserve.")
        sys.exit(1)
    if unavailable_shops:
        print(f"\n⚠️ Udgiver uden aktuelle priser fra {', '.join(sorted(unavailable_shops))}.")

    # Faldkontrollen skal fortsat beskytte alle kilder, som leverede et resultat.
    available_counts = {shop: count for shop, count in results.items() if shop not in unavailable_shops}
    _fald = _find_fald(available_counts, _indlaes_tal())
    if _fald and "--tillad-fald" not in sys.argv:
        print("\n❌ STOP: store fald siden sidste kørsel:")
        for _s, _a, _b in _fald:
            print(f"   {_s}: {_a} → {_b} ({(_b - _a) / _a * 100:+.0f} %)")
        print("   Intet er gemt eller pushet. Prøv igen senere, eller kør med --tillad-fald, hvis faldet er reelt.")
        sys.exit(1)

    # 1a2. Rens navne-stoej fra kilderne (mojibake, BEDST FOER-datoer,
    #       dublerede pak-angivelser) — facit anvendes efter og vinder.
    _renset = 0
    for _it in items:
        _foer = _it.get("name")
        sanitize_item_names(_it)
        if _it.get("name") != _foer:
            _renset += 1
    if _renset:
        print(f"   \U0001F9F9 {_renset} navne renset for kilde-stoej")

    # BEER-VÆRKTØJ: bryggeri-udledning: udled manglende bryggeri fra navnets start (fx "Gamborg Bryghus Ein Hefeweizen").
    #   Kører FØR facitlisten, så dine egne rettelser stadig vinder.
    _udledt = udled_bryggeri(items)
    if _udledt:
        print(f"   🏭 {_udledt} manglende bryggerier udledt af navnet")

    # 1b. Facitliste: anvend manuelle overrides FOER matchning (facit vinder)
    print(f"\n\U0001F4D8 Anvender facitliste (fejlliste.xlsx)...")
    _facit = load_fejlliste("fejlliste.xlsx")
    _aliaser = load_brewery_aliases("fejlliste.xlsx")
    set_brewery_aliases(_aliaser)
    print(f"   {len(_aliaser)} bryggeri-aliaser aktive")
    for _it in items:
        apply_overrides(_it, _facit)
    print(f"   {len(_facit)} kendte rettelser i facit")

    # 2. Ingestér og byg output. BEER_NO_PUSH bruger en lokal databasekopi,
    # så Supabase kun læses og aldrig modtager ingest-skrivninger.
    _no_db_write = bool(os.environ.get("BEER_NO_PUSH"))
    if _no_db_write:
        print("\n🧪 BEER_NO_PUSH: ingest kører kun i lokal SQLite-kopi.")
    else:
        print("\n💾 Gemmer i Supabase...")

    with build_session(no_db_write=_no_db_write) as db:
        _t = time.time()
        ingest_batch(db, items)
        print(f"   ⏱ ingest: {time.time() - _t:.1f}s")

        print(f"\n🔗 Bygger grupperet ølliste...")
        _t = time.time()
        beer_list = build_beer_list_from_db(db, unavailable_shops=unavailable_shops)
        print(f"   ⏱ gruppering: {time.time() - _t:.1f}s")

        # Cached shop prices remain visible but are explicitly marked stale.
        # Their discount must not be presented as a current offer.
        for beer in beer_list:
            fresh_discounts = []
            for price in beer.get("prices", []):
                stale = fallback_info.get(price.get("shop_name"))
                if stale:
                    price["stale"] = True
                    price["fetched_at"] = stale["fetched_at"]
                elif price.get("discount_pct"):
                    fresh_discounts.append(price["discount_pct"])
            beer["max_discount_pct"] = max(fresh_discounts, default=0)
            beer["discount_pct"] = beer["max_discount_pct"]

        print(f"\n📈 Bygger prishistorik...")
        _t = time.time()
        build_price_history(db, beer_list)
        print(f"   ⏱ prishistorik: {time.time() - _t:.1f}s")

    # Rens navne-stoej OGSAA paa output-siden: navnene her kommer fra
    # databasen, hvor oel fra tidligere ingests stadig kan baere
    # mojibake/BEDST FOER/dublerede pak-angivelser. (Input-rensningen
    # i trin 1a2 forhindrer kun NY forurening.)
    _renset_out = 0
    for _b in beer_list:
        _foer = _b.get("name")
        sanitize_item_names(_b, strip_kategori=True)
        if _b.get("name") != _foer:
            _renset_out += 1
    if _renset_out:
        print(f"   \U0001F9F9 {_renset_out} navne renset i output (gamle DB-navne)")

    # Fjern interne id-lister — de skal ikke med i data.json
    for _b in beer_list:
        _b.pop("_all_ids", None)

    # 4. Beregn stats
    total_beers = len(beer_list)
    deals_count = sum(1 for b in beer_list if b["max_discount_pct"] > 0)
    shop_names = sorted(set(
        p["shop_name"]
        for b in beer_list
        for p in b["prices"]
    ))
    types = sorted(set(b["type"] for b in beer_list if b.get("type")))
    cheapest = min((b["cheapest_price"] for b in beer_list), default=0)

    # 5. Saml data.json
    output = {
        "updated_at": datetime.now().isoformat(),
        "stats": {
            "total": total_beers,
            "deals": deals_count,
            "shops": len(shop_names),
            "shop_names": shop_names,
            "types": types,
            "cheapest": round(cheapest, 0),
            "stale_shops": sorted(fallback_info),
            "unavailable_shops": sorted(unavailable_shops),
        },
        "beers": beer_list,
    }

    if unavailable_shops:
        output["unavailable_products"] = unavailable_product_pages(beer_list, unavailable_shops)

    # 6. Skriv til data.json
    with open("data.json", "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    # Pre-render current stats and featured offers so the homepage is useful before JS loads.
    subprocess.run([sys.executable, "generate_homepage.py"], check=True)

    # 7. Generér individuelle øl-sider og sitemap ud fra det nye data.json
    print(f"\n🌐 Genererer øl-sider og sitemap...")
    _t = time.time()
    try:
        subprocess.run([sys.executable, "generate_beer_pages.py", "--all"], check=True)
        print(f"   ⏱ øl-sider: {time.time() - _t:.1f}s")
        _t = time.time()
        subprocess.run([sys.executable, "generate_brewery_pages.py", "--all"], check=True)
        print(f"   ⏱ bryggeri-sider: {time.time() - _t:.1f}s")
        subprocess.run([sys.executable, "generate_sitemap.py"], check=True)
    except subprocess.CalledProcessError as e:
        print(f"⚠️ Fejl under generering af øl-sider/sitemap: {e}")
        print("   data.json er stadig skrevet korrekt — kør generatorerne manuelt for at se fejlen.")

    # 8. Opdater facitliste (bevarer dine rettelser, flagger nye huller)
    _stats = write_fejlliste([it for it in items if not it.get("_stale_cache")], _facit, "fejlliste.xlsx")
    print(f"\U0001F4DD fejlliste.xlsx opdateret: {_stats['rows']} raekker, {_stats['mangler']} mangler")

    # 9. Stempl DATA_VERSION i index.html — så CDN-cachen invalideres
    #    præcis når (og kun når) der er ny data.
    try:
        subprocess.run([sys.executable, "stamp_data_version.py"], check=True)
    except subprocess.CalledProcessError as e:
        print(f"⚠️ Kunne ikke stemple DATA_VERSION i index.html: {e}")
        print("   Kør 'python stamp_data_version.py' manuelt, ellers ser besøgende gammel data fra cache.")

    file_size = round(time.time() - start_time, 1)
    print(f"\n✅ FÆRDIG på {file_size}s")
    print(f"   Skrev data.json med {total_beers} unikke øl fra {len(shop_names)} butikker")
    print(f"   Aktive tilbud: {deals_count}")
    print(f"   Billigste øl: {round(cheapest, 2)} kr")
    # BEER-VÆRKTØJ: prisfald-side: bygger prisfald.html (privat, ikke linket fra sitet).
    #   Tilstanden (priser fra de forrige kørsler) gemmes kun ved en rigtig kørsel, ikke når BEER_NO_PUSH er sat.
    try:
        import prisfald
        _pf = prisfald.byg("data.json", gem_tilstand=not os.environ.get("BEER_NO_PUSH"))
        print(f"   📉 prisfald.html: {_pf['sidste']} fald siden sidste kørsel, {_pf['igaar']} siden i går")
    except Exception as _e:
        print(f"   ⚠️ prisfald.html kunne ikke bygges: {_e}")

    # BEER_NO_PUSH: gem kun lokale tællere, og spring Git-push over.
    _gem_tal(results)
    if os.environ.get("BEER_NO_PUSH"):
        print("\nℹ️ BEER_NO_PUSH er sat: lokal build færdig; Supabase kun læst, intet pushet.")
        return
    print(f"\n📤 Pusher til GitHub...")
    subprocess.run(["git", "add", "data.json", "ol/", "bryggeri/", "sitemap.xml", "index.html"], check=True)
    # Prishistorik + PWA-filer. Uden check=True: en .gitignore'd fil må ikke vælte kørslen.
    _extra = [p for p in ("price_history.json", "manifest.webmanifest", "sw.js", "fonts",
                          "icon-192.png", "icon-512.png", "icon-maskable-512.png", "apple-touch-icon.png", "logo-hero.png",
                          "theme.css", "theme.js", "fejlliste.xlsx", "prisfald.html")
              if os.path.exists(p)]
    if _extra:
        subprocess.run(["git", "add", *_extra])
    result = subprocess.run(["git", "commit", "-m", f"Daglig opdatering {datetime.now().strftime('%Y-%m-%d')}"], capture_output=True, text=True)
    if result.returncode == 0:
        _push_scrape_commit()
        print("✅ Pushet til GitHub")
    else:
        print("ℹ️ Ingen ændringer at committe")


if __name__ == "__main__":
    main()
