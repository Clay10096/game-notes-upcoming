#!/usr/bin/env python3
"""Official Nintendo Switch 2 / PlayStation 5 coming-soon snapshots.

Each source owns its JSON and status. A failed scan only replaces the status;
the last validated game list remains available to the static site.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import math
from pathlib import Path
import re
import unicodedata
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

from lxml import html

from common import (ROOT, CURRENCIES, ZONES, Client, SourceError, amount, atomic_json, iso,
                    official_url, playstation_url, query_url)
from ps_store import (PS_API, PS_LOCALES, PS_PATHS, PS_PREFIXES, PS_QUERY_HASH,
                       PS_TYPES, ps_artwork, ps_price)

HK_LIST = "https://www.nintendo.com/hk/games/switch2/lineup"
HK_API = "https://www.nintendo.com/hk/api/games/switch2"
HK_PRICE = "https://api.ec.nintendo.com/v1/price"
JP_LIST = "https://www.nintendo.com/jp/games/switch2/index.html"
JP_API = "https://search.nintendo.jp/nintendo_soft/search.json"
US_LIST = "https://www.nintendo.com/us/store/games/coming-soon/"
PS_CATEGORIES = {
    "hk": "3bf499d7-7acf-4931-97dd-2667494ee2c9",
    "jp": "0c9f6f09-d84c-433e-9acd-d7e222eef034",
    "us": "82ced94c-ed3f-4d81-9b50-4d4cf1da170b",
}
EDITION_WORDS = re.compile(
    r"(?:\s*[-–—:：]\s*)?(?:デジタル|數位|数字|Digital\s+)?(?:デラックス|豪華|Deluxe|Ultimate|Gold|Premium|Special|Collector'?s)"
    r"(?:\s*(?:版|エディション|Edition|版本))?(?:\s*\([^)]*\))?$",
    re.I,
)
EXCLUDE_WORDS = re.compile(r"体験版|試玩版|试玩版|デモ版|\bDemo\b|Upgrade\s*(?:Pack|Pass)|アップグレード|升級包|升级包", re.I)


class IncompletePSPage(SourceError):
    """A successful HTTP response without the requested official product."""


def release(raw, now, region=None):
    """Preserve the official text; only a complete day is actionable."""
    text = str(raw or "").strip()
    if not text or text in ("未定", "發售日待定", "発売日未定", "TBD", "TBA"):
        return None, "tbd", text or None
    match = re.fullmatch(r"(20\d\d)[./年-](\d{1,2})[./月-](\d{1,2})(?:日)?", text)
    us_day = region == "us" and re.fullmatch(r"(\d{1,2})/(\d{1,2})/(20\d\d)", text)
    if match or us_day:
        try:
            parts = match.groups() if match else (us_day[3], us_day[1], us_day[2])
            day = date(*map(int, parts)).isoformat()
            return day, "day", text
        except ValueError as exc:
            raise SourceError("Invalid official release day") from exc
    if re.fullmatch(r"20\d\d-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)", text):
        return text[:10], "day", text
    if re.fullmatch(r"20\d\d(?:年)?", text):
        return None, "year", text
    if re.search(r"20\d\d|今春|今夏|今秋|今冬|来春|来夏|来秋|来冬|春|夏|秋|冬|初頭|年内", text):
        return None, "season", text
    return None, "tbd", text


def still_upcoming(game, now):
    if game.get("releaseAt"):
        return datetime.fromisoformat(game["releaseAt"].replace("Z", "+00:00")) > now
    if game.get("datePrecision") == "day":
        # A date-only listing is not an instant in UTC. Use store local day.
        return game["releaseDate"] > now.astimezone(ZoneInfo(ZONES[game["region"]])).date().isoformat()
    return True


def image_url(url, store):
    if not url:
        return None
    if store == "playstation":
        return playstation_url(url, True)
    if urlsplit(url).hostname == "images.ctfassets.net" and url.startswith("https://"):
        return url
    return official_url(url, True)


def base_game(region, store, title, raw_date, url, image, uid=None, publisher=None,
              price=None, original=None, offer=None, member=None, concept=None,
              release_at=None, edition=None):
    title = str(title or "").strip()
    if not title:
        raise SourceError("Upcoming product missing title")
    url = (playstation_url if store == "playstation" else official_url)(url)
    if not url:
        raise SourceError("Upcoming product missing official link")
    day, precision, text = release(raw_date, None, region)
    if release_at:
        datetime.fromisoformat(release_at.replace("Z", "+00:00"))
    if price is not None:
        price = amount(price)
    if original is not None:
        original = amount(original)
    if original is not None and price is not None and original <= price:
        raise SourceError("Invalid upcoming promotion")
    key = str(uid or hashlib.sha256((store + region + title + url).encode()).hexdigest()[:20])
    # Keep the original feed URL in the identity hash for announcements without an NSUID.
    if store == "nintendo" and region == "hk" and re.fullmatch(r"700[0-9]{11}", str(uid)):
        url = f"https://ec.nintendo.com/HK/zh/titles/{uid}"
    elif store == "nintendo" and region == "jp":
        article = re.fullmatch(
            r"https://topics\.nintendo\.co\.jp/article/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})/?", url)
        if article:
            url = f"https://www.nintendo.com/jp/topics/article/{article[1]}"
    return {"key": key, "id": str(uid) if uid else None, "conceptId": str(concept) if concept else None,
            "region": region, "title": title, "edition": edition or None,
            "publisher": publisher or None, "platform": "ps5" if store == "playstation" else "switch2",
            "releaseDateRaw": text, "datePrecision": precision, "releaseDate": day,
            "releaseAt": release_at, "price": price, "originalPrice": original,
            "currency": CURRENCIES[region], "offer": offer, "memberOffer": member,
            "url": url, "image": image_url(image, store), "versions": []}


def sale_offer(price, original, end=None, start=None, raw_end=None, scope="public"):
    if price is None or original is None or price >= original:
        return None
    percent = (Decimal(str(original - price)) / Decimal(str(original)) * 100).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return {"scope": scope, "price": price, "originalPrice": original,
            "discountPercent": float(percent), "startsAt": start, "endsAt": end,
            "endsAtRaw": raw_end}


def timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(r"20\d\d-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)", value):
        raise SourceError("Invalid timestamp or missing time zone")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.utcoffset() is None:
            raise ValueError("Missing time zone")
        return result
    except ValueError as exc:
        raise SourceError("Invalid official timestamp") from exc


def active_offer(offer, now):
    return offer and (not offer.get("startsAt") or timestamp(offer["startsAt"]) <= now) and \
        (not offer.get("endsAt") or timestamp(offer["endsAt"]) > now)


def expire_offers(game, now):
    offer = game.get("offer")
    if offer and not active_offer(offer, now):
        game["price"], game["originalPrice"], game["offer"] = offer["originalPrice"], None, None
    if game.get("memberOffer") and not active_offer(game["memberOffer"], now):
        game["memberOffer"] = None
    return game


def parse_hk_page(markup):
    tree = html.fromstring(markup)
    for script in tree.xpath('//script[not(@src)]'):
        raw = (script.text or "").strip()
        if not raw.startswith("self.__next_f.push("):
            continue
        try:
            flight = json.loads(raw[len("self.__next_f.push("):-1])[1]
            marker = '"posts":'
            if marker not in flight:
                continue
            result = json.JSONDecoder().raw_decode(flight[flight.index(marker) + len(marker):])[0]
            if isinstance(result.get("total"), int) and isinstance(result.get("items"), list):
                return result
        except (ValueError, KeyError, IndexError, TypeError):
            continue
    raise SourceError("Nintendo HK lineup payload changed")


def hk_rows(client):
    first = parse_hk_page(client.request(HK_LIST))
    total, rows = first["total"], list(first["items"])
    if not 0 < total <= 5000 or not rows:
        raise SourceError("Nintendo HK lineup empty or oversized")
    size = len(rows)
    for page in range(2, math.ceil(total / size) + 1):
        result = client.json(query_url(HK_API, {"spage": page}))
        items = result.get("items")
        if result.get("total") != total or not isinstance(items, list) or len(items) != min(size, total - len(rows)):
            raise SourceError("Nintendo HK lineup pagination changed")
        rows.extend(items)
    keys = [str((r.get("sys") or {}).get("id")) for r in rows]
    if len(rows) != total or len(set(keys)) != total:
        raise SourceError("Nintendo HK lineup missing or duplicated page")
    return rows, total


def hk_prices(client, ids):
    values = {}
    for start in range(0, len(ids), 50):
        chunk = ids[start:start + 50]
        data = client.json(query_url(HK_PRICE, {"country": "HK", "lang": "zh", "ids": ",".join(chunk)}))
        entries = data.get("prices")
        if data.get("country") != "HK" or data.get("personalized") is not False or not isinstance(entries, list):
            raise SourceError("Nintendo HK price context changed")
        if {str(e.get("title_id")) for e in entries} != set(chunk):
            raise SourceError("Nintendo HK price batch incomplete")
        values.update({str(e["title_id"]): e for e in entries})
    return values


def scrape_hk(client, now):
    rows, total = hk_rows(client)
    upcoming = []
    for row in rows:
        if row.get("hardwareCategory") != "Nintendo Switch 2" or EXCLUDE_WORDS.search(row.get("title") or ""):
            continue
        raw = row.get("releaseDateUndecided") or row.get("releaseDate")
        if raw and "T" in str(raw):
            raw = str(raw)[:10]
        uid = row.get("nsuid")
        link = row.get("pageLinkCustom") or row.get("pageLink") or HK_LIST
        link = link.replace("{NSUID}", str(uid)) if uid else link
        link = urljoin(HK_LIST, link)
        if urlsplit(link).hostname not in ("www.nintendo.com", "ec.nintendo.com", "store.nintendo.com.hk"):
            link = f"https://ec.nintendo.com/HK/zh/titles/{uid}" if uid else HK_LIST
        image = (row.get("imageHero") or {}).get("url")
        g = base_game("hk", "nintendo", row.get("title"), raw, link, image,
                      uid=uid, publisher=row.get("publisher"))
        if still_upcoming(g, now):
            upcoming.append(g)
    prices = hk_prices(client, [g["id"] for g in upcoming if g["id"] and re.fullmatch(r"700\d{11}", g["id"])])
    for g in upcoming:
        p = prices.get(g["id"], {})
        regular, discount = p.get("regular_price"), p.get("discount_price")
        if regular:
            if regular.get("currency") != "HKD":
                raise SourceError("Nintendo HK upcoming currency changed")
            g["price"] = amount(regular["raw_value"])
        if discount:
            if discount.get("currency") != "HKD" or g["price"] is None:
                raise SourceError("Nintendo HK upcoming discount currency changed")
            discounted = amount(discount["raw_value"])
            g["offer"] = sale_offer(discounted, g["price"], discount.get("end_datetime"), discount.get("start_datetime"), discount.get("end_datetime"))
            if g["offer"]:
                g["originalPrice"], g["price"] = g["price"], discounted
    return upcoming, {"name": "Nintendo HK Switch 2 lineup and official price service", "url": HK_LIST,
                      "candidateCount": total, "coverage": "official-lineup", "notes": []}


def jp_rows(client):
    params = {"opt_hard": "05_BEE", "opt_search": 1, "limit": 400, "page": 1,
              "sort": "sodate asc,titlek asc"}
    first = client.json(query_url(JP_API, params)).get("result") or {}
    total, items = first.get("total"), first.get("items")
    if not isinstance(total, int) or not 0 < total <= 20000 or not isinstance(items, list):
        raise SourceError("Nintendo JP search schema changed")
    rows = list(items)
    for page in range(2, math.ceil(total / 400) + 1):
        params["page"] = page
        result = client.json(query_url(JP_API, params)).get("result") or {}
        if result.get("total") != total or not isinstance(result.get("items"), list):
            raise SourceError("Nintendo JP search pagination changed")
        rows.extend(result["items"])
    if len(rows) != total or len({r.get("id") for r in rows}) != total or any(r.get("hard") != "05_BEE" for r in rows):
        raise SourceError("Nintendo JP search coverage incomplete")
    return rows, total


def enrich_jp(client, games):
    """Only attach original artwork and URLs to unambiguous, exact editions."""
    if not client or not any(not game.get("image") or game["url"] == JP_LIST for game in games):
        return
    try:
        data = client.json("https://www.nintendo.com/jp/data/games/switch2/json/coming-soon-group.json")
        rows = data.get("comingSoon") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise SourceError("Nintendo JP feature list changed")
    except (SourceError, ValueError) as exc:
        print(f"Nintendo JP supplementary artwork unavailable ({type(exc).__name__})", flush=True)
        return

    def identity(title, maker):
        return tuple("".join(unicodedata.normalize("NFKC", str(v or "")).split()).casefold()
                     for v in (title, maker))

    extras = {}
    for row in rows:
        if isinstance(row, dict) and row.get("title") and row.get("maker"):
            key = identity(row["title"], row["maker"])
            extras[key] = row if key not in extras else None
    for game in games:
        row = extras.get(identity(game["title"], game.get("publisher")))
        if not row:
            continue
        day = re.match(r"(20\d\d)\.(\d{1,2})\.(\d{1,2})", str(row.get("releaseDate")))
        if day and game["releaseDate"] and "%04d-%02d-%02d" % tuple(map(int, day.groups())) != game["releaseDate"]:
            continue
        url = urljoin(JP_LIST, str(row.get("url") or ""))
        image = urljoin(JP_LIST, str(row.get("image") or ""))
        if game["url"] == JP_LIST and re.fullmatch(r"https://www\.nintendo\.com/jp/games/switch2/[\w-]+/(?:index\.html)?", url):
            game["url"] = url  # The stable key still comes from the original announcement.
        if not game.get("image") and image.startswith("https://www.nintendo.com/jp/games/switch2/assets/img/"):
            game["image"] = image



def scrape_jp(client, now):
    rows, total = jp_rows(client)
    games = []
    for row in rows:
        title = row.get("title") or ""
        uid = row.get("nsuid")
        if str(row.get("id", "")).endswith("-2") or EXCLUDE_WORDS.search(title):
            continue
        if uid and not str(uid).startswith(("700100", "700700")):
            continue
        if row.get("ssitu") in ("onsale", "sales_termination"):
            continue
        raw = row.get("sdate")
        if not raw:
            continue
        link = row.get("url") or (f"https://store-jp.nintendo.com/item/software/D{uid}" if uid else JP_LIST)
        art = row.get("iurl")
        if art and not art.startswith("https://") and not art.startswith("/"):
            art = f"https://img-eshop.cdn.nintendo.net/i/{art}.jpg"
        elif art and art.startswith("/"):
            art = urljoin(JP_LIST, art)
        regular = row.get("dprice")
        sale = row.get("sprice")
        regular = amount(regular) if regular is not None else None
        sale = amount(sale) if sale is not None else None
        offer = sale_offer(sale, regular, iso(row.get("sedate"), ZONES["jp"]),
                           iso(row.get("ssdate"), ZONES["jp"]), row.get("sedate"))
        g = base_game("jp", "nintendo", title, raw, link, art, uid=uid,
                      publisher=row.get("maker"), price=sale if offer else regular,
                      original=regular if offer else None, offer=offer)
        if still_upcoming(g, now):
            games.append(g)
    enrich_jp(client, games)
    return games, {"name": "Nintendo JP official Switch 2 search", "url": JP_LIST,
                   "candidateCount": total, "coverage": "official-search", "notes": []}


def us_featured(client, now):
    tree = html.fromstring(client.request(US_LIST))
    scripts = tree.xpath('//script[@id="__NEXT_DATA__"]/text()')
    if len(scripts) != 1:
        raise SourceError("Nintendo US coming-soon page data missing")
    try:
        grid = json.loads(scripts[0])["props"]["pageProps"]["page"]["content"]["merchandisedGrid"][0]
    except (KeyError, IndexError, ValueError, TypeError) as exc:
        raise SourceError("Nintendo US coming-soon payload changed") from exc
    if not isinstance(grid, list) or not grid:
        raise SourceError("Nintendo US coming-soon list empty")
    games = []
    for row in grid:
        if not isinstance(row, dict):
            continue
        platform = row.get("platform")
        if (platform.get("label") if isinstance(platform, dict) else platform) != "Nintendo Switch 2":
            continue
        if row.get("dlcType") or EXCLUDE_WORDS.search(row.get("name") or ""):
            continue
        uid = row.get("nsuid")
        if not uid or not str(uid).startswith(("700100", "700700")):
            continue
        slug = row.get("urlKey")
        if not slug or not re.fullmatch(r"[a-z0-9-]+", slug):
            raise SourceError("Nintendo US product URL missing")
        picture = row.get("productImageSquare") or row.get("productImage") or {}
        art = picture.get("url") or ("https://assets.nintendo.com/image/upload/f_auto,q_auto,w_160/" + picture["publicId"] if picture.get("publicId") else None)
        if art and "/image/upload/" in art and "w_160" not in art:
            art = art.replace("/image/upload/", "/image/upload/w_160/", 1)
        prices = row.get("prices") or {}
        regular = prices.get("regularPrice")
        final = prices.get("finalPrice")
        if prices and prices.get("currency") != "USD":
            raise SourceError("Nintendo US upcoming currency changed")
        offer = sale_offer(amount(final), amount(regular), (row.get("eshopDetails") or {}).get("discountPriceEnd")) if final is not None and regular is not None else None
        g = base_game("us", "nintendo", row.get("name"), row.get("releaseDateDisplay") or row.get("releaseDate"),
                      f"https://www.nintendo.com/us/store/products/{slug}/", art,
                      uid=uid, publisher=row.get("softwarePublisher"),
                      price=final if final is not None else regular,
                      original=regular if offer else None, offer=offer,
                      edition=row.get("edition"))
        if still_upcoming(g, now):
            games.append(g)
    return games


def us_search_rows(client):
    """Use the same public store index as Nintendo's US games search."""
    home = "https://www.nintendo.com/us/store/games/"
    scripts = re.findall(r'<script[^>]+src="([^"]+/pages/_app-[^"]+\.js)"', client.request(home))
    if len(scripts) != 1:
        raise SourceError("Nintendo US public search script missing")
    script = client.request(official_url(urljoin(home, scripts[0])))
    match = re.search(r'appId:"([A-Z0-9]+)",appKey:"([a-z0-9]+)"', script)
    if not match or 'indexName:"store_game"' not in script:
        raise SourceError("Nintendo US public search configuration changed")
    app_id, key = match.groups()
    url = f"https://{app_id.lower()}-dsn.algolia.net/1/indexes/store_game_en_us/query"
    headers = {"X-Algolia-Application-Id": app_id, "X-Algolia-API-Key": key}
    filters = ('platform:"Nintendo Switch 2" AND (availability:"Coming soon" OR availability:"Pre-order") '
               'AND NOT editions:DLC AND NOT editions:"Upgrade pack"')
    rows, total, seen = [], None, set()
    for page in range(5):
        result = client.json(url, {"filters": filters, "hitsPerPage": 200, "page": page,
                                   "analytics": False, "clickAnalytics": False}, headers)
        if not isinstance(result, dict):
            raise SourceError("Nintendo US search response changed")
        hits = result.get("hits")
        if total is None:
            total = result.get("nbHits")
        if (type(total) is not int or not 0 < total <= 1000 or result.get("nbHits") != total
                or result.get("page") != page or result.get("nbPages") != math.ceil(total / 200)
                or result.get("exhaustiveNbHits", (result.get("exhaustive") or {}).get("nbHits")) is not True
                or not isinstance(hits, list) or len(hits) != min(200, total - len(rows))):
            raise SourceError("Nintendo US search result incomplete")
        for hit in hits:
            if (not isinstance(hit, dict) or not hit.get("objectID") or hit["objectID"] in seen
                    or hit.get("platform") != "Nintendo Switch 2"
                    or not {"Coming soon", "Pre-order"}.intersection(hit.get("availability") or [])):
                raise SourceError("Nintendo US search filter or identity changed")
            seen.add(hit["objectID"])
            rows.append(hit)
        if len(rows) == total:
            return rows
    raise SourceError("Nintendo US upcoming pagination exceeded limit")


def us_search_game(row, now):
    uid = str(row.get("nsuid") or "")
    if (not re.fullmatch(r"700(?:100|700)\d{8}", uid)
            or row.get("dlcType") not in (None, "", "ROM Bundle")
            or EXCLUDE_WORDS.search(row.get("title") or "")):
        return None
    slug = row.get("urlKey") or ""
    if not re.fullmatch(r"[a-z0-9-]+", slug):
        raise SourceError("US upcoming search product URL missing")
    art = row.get("productImageSquare")
    if not art and row.get("productImage"):
        art = "https://assets.nintendo.com/image/upload/f_auto,q_auto/" + row["productImage"].lstrip("/")
    if art and "/image/upload/" in art:
        art = art.replace("/image/upload/", "/image/upload/w_160/", 1)
    details = row.get("eshopDetails") or {}
    regular = details.get("regularPrice")
    final = details.get("discountPrice")
    if (regular is not None or final is not None) and details.get("currency") != "USD":
        raise SourceError("Nintendo US search currency changed")
    offer = sale_offer(amount(final), amount(regular), details.get("discountPriceEnd"),
                       details.get("discountPriceStart")) if final is not None and regular is not None else None
    if not active_offer(offer, now):
        offer = None
    # Year/season display text takes precedence over placeholder December 31.
    return base_game("us", "nintendo", row.get("title"), row.get("releaseDateDisplay") or row.get("releaseDate"),
                     f"https://www.nintendo.com/us/store/products/{slug}/", art, uid=uid,
                     publisher=row.get("softwarePublisher"), price=final if offer else regular,
                     original=regular if offer else None, offer=offer)


def scrape_us(client, now):
    rows = us_search_rows(client)
    games = {}
    for row in rows:
        game = us_search_game(row, now)
        if game and still_upcoming(game, now):
            games[game["key"]] = game
    if not games:
        raise SourceError("Nintendo US search has no usable upcoming products")
    notes = []
    try:
        featured = us_featured(client, now)
    except (SourceError, ValueError, TypeError, KeyError) as exc:
        print(f"Nintendo US featured listing unavailable ({type(exc).__name__})", flush=True)
        featured = []
        notes.append("任天堂精选页暂不可用，当前展示官方商店检索结果。")
    for game in featured:
        games.setdefault(game["key"], game)
    return list(games.values()), {"name": "Nintendo US store search and Coming Soon", "url": US_LIST,
                                  "candidateCount": len(rows), "featuredCount": len(featured),
                                  "coverage": "official-search", "notes": notes}



def ps_headers(region):
    return {"x-psn-store-locale-override": PS_LOCALES[region],
            "x-psn-app-ver": "@sie-ppr-web-store/app/0.114.0-",
            "x-apollo-operation-name": "categoryGridRetrieve",
            "Referer": "https://store.playstation.com/"}


def ps_candidates(client, region):
    category = PS_CATEGORIES[region]
    seen, catalog_keys, result, total = set(), set(), [], None
    for offset in range(0, 10000, 100):
        variables = {"id": category, "pageArgs": {"size": 100, "offset": offset}, "sortBy": None,
                     "filterBy": [f"storeDisplayClassification:{kind}" for kind in PS_TYPES], "facetOptions": []}
        params = {"operationName": "categoryGridRetrieve", "variables": json.dumps(variables, separators=(",", ":")),
                  "extensions": json.dumps({"persistedQuery": {"version": 1, "sha256Hash": PS_QUERY_HASH}}, separators=(",", ":"))}
        data = client.json(query_url(PS_API, params), headers=ps_headers(region))
        if data.get("errors"):
            raise SourceError("PlayStation coming-soon category query failed")
        listing = (data.get("data") or {}).get("categoryGridRetrieve") or {}
        page = listing.get("pageInfo") or {}
        count = page.get("totalCount")
        if not isinstance(count, int) or not 0 < count <= 10000 or page.get("offset") != offset:
            raise SourceError("PlayStation coming-soon pagination changed")
        if total is None:
            total = count
        if count != total:
            raise SourceError("PlayStation coming-soon list moved during scan")
        products, concepts = listing.get("products"), listing.get("concepts")
        if products is None:
            products = []
        if concepts is None:
            concepts = []
        if not isinstance(products, list) or not isinstance(concepts, list):
            raise SourceError("PlayStation coming-soon category format changed")
        page_rows = products or concepts
        if len(page_rows) != min(100, total - offset) or page.get("isLast") != (offset + len(page_rows) == total):
            raise SourceError("PlayStation coming-soon page coverage changed")
        for item in page_rows:
            key = item.get("id") if isinstance(item, dict) else None
            if not key or key in catalog_keys:
                raise SourceError("PlayStation coming-soon category repeated an item")
            catalog_keys.add(key)
        # Some locales return products; US currently returns concepts whose
        # product IDs must be resolved from their official detail pages.
        entries = []
        if products:
            entries = [(p.get("id"), p, None) for p in products]
        elif concepts:
            for concept in concepts:
                concept_id = concept["id"]
                if not isinstance(concept_id, str) or not re.fullmatch(r"\d{1,20}", concept_id):
                    raise SourceError("PlayStation coming-soon concept ID missing")
                linked = concept.get("products")
                if not isinstance(linked, list):
                    raise SourceError("PlayStation coming-soon concept products missing")
                if linked:
                    # Preserve the official concept link separately from the
                    # product row: a concept price may belong to another edition.
                    entries.extend((p.get("id"), None, concept_id) for p in linked)
                else:
                    # Announced games have a concept page before a purchasable
                    # product exists. An entire valid page can contain these.
                    entries.append((concept_id, concept, None))
        for uid, row, concept_id in entries:
            pattern = r"\d{1,20}" if row is not None and concepts and not products else r"[A-Z0-9_-]{16,80}"
            if not uid or not re.fullmatch(pattern, uid):
                raise SourceError("PlayStation coming-soon product ID missing")
            if uid not in seen:
                seen.add(uid)
                result.append((uid, row, concept_id))
        if page.get("isLast"):
            break
    else:
        raise SourceError("PlayStation coming-soon category exceeds limit")
    if not result or len(catalog_keys) != total:
        raise SourceError("PlayStation coming-soon list has no product IDs")
    return result, total


def ps_detail(markup, uid, region, listing_row, *, concept_page_id=None):
    tree = html.fromstring(markup)
    product = {}
    page_concept = {}
    ctas = []
    for script in tree.xpath('//script[@type="application/json"]'):
        try:
            payload = json.loads(script.text or "")
        except ValueError:
            continue
        cache = payload.get("cache") or {}
        part = cache.get(f"Product:{uid}") or {}
        product.update(part)
        if concept_page_id is not None:
            page_concept.update(cache.get(f"Concept:{concept_page_id}") or {})
        ctas.extend(v for k, v in cache.items() if k.startswith("GameCTA:") and uid in k and isinstance(v, dict) and v.get("local"))
    if product.get("id") != uid:
        raise IncompletePSPage(f"PlayStation product detail missing identity: {uid}")
    if concept_page_id is not None:
        # A concept page can contain multiple editions. Its visible release
        # label and CTA describe the default product, so only accept a fallback
        # when that exact product and its parent concept are confirmed.
        if (tree.get("lang", "").lower() != PS_PATHS[region]
                or page_concept.get("id") != concept_page_id
                or (page_concept.get("defaultProduct") or {}).get("__ref") != f"Product:{uid}"
                or (product.get("concept") or {}).get("__ref") != f"Concept:{concept_page_id}"):
            raise IncompletePSPage(f"PlayStation concept {concept_page_id} did not verify default product {uid}")
        if (not product.get("storeDisplayClassification")
                or not isinstance(product.get("platforms"), list)):
            raise IncompletePSPage(f"PlayStation concept detail missing product eligibility: {uid}")
    if product.get("storeDisplayClassification") not in PS_TYPES or "PS5" not in product.get("platforms", []):
        return None
    if EXCLUDE_WORDS.search(product.get("name") or ""):
        return None
    raw_timestamp = product.get("releaseDate")
    if raw_timestamp:
        try:
            release_at = datetime.fromisoformat(raw_timestamp.replace("Z", "+00:00")).isoformat()
        except ValueError as exc:
            raise SourceError("PlayStation release timestamp changed") from exc
    else:
        release_at = None
    for item in tree.xpath('//script|//style'):
        item.drop_tree()
    visible = " ".join(tree.xpath("//body")[0].text_content().split())
    patterns = {"hk": r"推出日:\s*(\d{1,2}/\d{1,2}/20\d\d)",
                "jp": r"発売日[:：]\s*(20\d\d[年./]\d{1,2}[月./]\d{1,2}日?)",
                "us": r"Release:\s*(\d{1,2}/\d{1,2}/20\d\d)"}
    found = re.search(patterns[region], visible)
    raw_day = found.group(1) if found else raw_timestamp
    if found and region in ("hk", "us"):
        fields = list(map(int, raw_day.split("/")))
        d, m, y = fields if region == "hk" else (fields[1], fields[0], fields[2])
        release_day = date(y, m, d).isoformat()
    else:
        release_day = raw_timestamp[:10] if raw_timestamp else None
    media = product.get("media") or (listing_row or {}).get("media") or []
    art, fallback = ps_artwork(media) if media else (None, None)
    if not art:
        raise SourceError("PlayStation upcoming cover missing")
    regular_price = None
    offer = member_offer = None
    for cta in ctas:
        local = cta.get("local") or {}
        detail = cta.get("price") or {}
        kind = cta.get("type") or local.get("type") or ""
        if kind == "UPSELL_PS_PLUS_DISCOUNT" or "ps-plus" in local.get("serviceIcons", []):
            current = ps_price(local["priceOrText"], region) if local.get("priceOrText", "").startswith(PS_PREFIXES[region]) else None
            original = ps_price(local["originalPrice"], region) if local.get("originalPrice", "").startswith(PS_PREFIXES[region]) else None
            member_offer = sale_offer(current, original, local.get("offerAvailability"), raw_end=local.get("offerAvailability"), scope="member")
            continue
        if offer:
            continue
        if kind not in ("PREORDER", "BUY_NOW", "PURCHASE", "FREE"):
            continue
        if detail.get("isExclusive") or detail.get("isTiedToSubscription") or "PS_PLUS" in detail.get("serviceBranding", []):
            continue
        value = detail.get("discountedValue")
        base = detail.get("basePriceValue")
        if local.get("priceOrText", "").startswith(PS_PREFIXES[region]):
            current = ps_price(local["priceOrText"], region)
            original = ps_price(local["originalPrice"], region) if local.get("originalPrice", "").startswith(PS_PREFIXES[region]) else current
        elif isinstance(value, int) and isinstance(base, int) and detail.get("currencyCode") == CURRENCIES[region]:
            divisor = 1 if region == "jp" else 100
            current, original = amount(Decimal(value) / divisor), amount(Decimal(base) / divisor)
        else:
            continue
        regular_price = current
        offer = sale_offer(current, original, detail.get("endTime") or local.get("offerAvailability"),
                           raw_end=detail.get("endTime") or local.get("offerAvailability"))
    if regular_price is None and listing_row:
        p = listing_row.get("price") or {}
        if not (p.get("isExclusive") or p.get("isTiedToSubscription")) and p.get("discountedPrice"):
            is_free = p.get("isFree") is True
            regular_price = ps_price(p["discountedPrice"], region, is_free=is_free)
            original = ps_price(p["basePrice"], region, is_free=is_free) if p.get("basePrice") else regular_price
            offer = sale_offer(regular_price, original)
    concept = product.get("concept") or {}
    if release_day and not re.fullmatch(r"20\d\d-\d\d-\d\d", release_day):
        release_day = None
    g = base_game(region, "playstation", product.get("name") or (listing_row or {}).get("name"),
                  release_day or raw_day, f"https://store.playstation.com/{PS_PATHS[region]}/product/{uid}",
                  art, uid=uid, publisher=product.get("publisherName"), price=regular_price,
                  original=offer["originalPrice"] if offer else None, offer=offer,
                  member=member_offer, concept=concept.get("__ref", "").removeprefix("Concept:"),
                  release_at=release_at, edition=(product.get("edition") or {}).get("name"))
    # Keep the verbatim visible store label even when its date is represented
    # separately as an ISO day for filtering and sorting.
    if found:
        g["releaseDateRaw"] = raw_day
        g["releaseDate"] = release_day
        g["datePrecision"] = "day"
    g["imageFallback"] = fallback
    return g


def ps_concept_detail(markup, uid, region, listing_row):
    """Read announced games without inventing a product ID or price."""
    tree = html.fromstring(markup)
    concept = {}
    for script in tree.xpath('//script[@type="application/json"]'):
        try:
            payload = json.loads(script.text or "")
        except ValueError:
            continue
        concept.update((payload.get("cache") or {}).get(f"Concept:{uid}") or {})
    if concept.get("id") != uid:
        raise IncompletePSPage(f"PlayStation announced concept missing identity: {uid}")
    if concept.get("isAnnounce") is not True:
        raise SourceError("PlayStation announced concept identity/status changed")
    if concept.get("defaultProduct") or concept.get("products"):
        raise SourceError("PlayStation announced concept became purchasable during scan")
    if EXCLUDE_WORDS.search(concept.get("name") or ""):
        return None
    compatibility = concept.get("compatibilityNoticesByPlatform") or {}
    if "PS5" not in (concept.get("platforms") or []) and not compatibility.get("PS5"):
        # Compatibility notices on the official page identify platforms even
        # when the announced concept's platforms array is empty.
        return None
    official_date = concept.get("releaseDate") or {}
    kind, value = official_date.get("type"), official_date.get("value")
    release_at = None
    if kind == "DAY_MONTH_YEAR":
        try:
            release_at = datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()
        except (ValueError, AttributeError) as exc:
            raise SourceError("PlayStation announced release date changed") from exc
        raw = release_at[:10]
    else:
        raw = value
    # Prefer the verbatim official date label for year/season/TBD precision.
    labels = tree.xpath('//*[@data-qa="mfe-game-title#release-date"]')
    label = " ".join(labels[0].text_content().split()) if labels else None
    # A near-release title header can show a ticking countdown rather than a
    # date. Fall back to the structured official date, never the countdown.
    if label and re.fullmatch(r"\d{1,3}:\d{2}:\d{2}", label):
        label = None
    if kind != "DAY_MONTH_YEAR" and label:
        raw = label
    art, fallback = ps_artwork(concept.get("media") or listing_row.get("media") or [])
    if not art:
        raise SourceError("PlayStation announced cover missing")
    game = base_game(region, "playstation", concept.get("name"), raw,
                     f"https://store.playstation.com/{PS_PATHS[region]}/concept/{uid}",
                     art, publisher=concept.get("publisherName"), concept=uid,
                     release_at=release_at)
    if label:
        game["releaseDateRaw"] = label
    game["imageFallback"] = fallback
    return game


def ps_page_game(client, url, uid, region, row, announced, *, concept_id=None):
    parser = ps_concept_detail if announced else ps_detail
    try:
        return parser(client.request(url), uid, region, row)
    except IncompletePSPage:
        # The store CDN can serve an HTTP 200 shell with no product payload.
        fresh_url = query_url(url, {"refresh": datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")})
        try:
            return parser(client.request(fresh_url, headers={"Cache-Control": "no-cache"}), uid, region, row)
        except IncompletePSPage:
            if announced or not concept_id:
                raise
            # The official concept page is a second route to its default
            # product. The parser verifies the region, concept, and exact SKU
            # before using any detail; other incomplete pages still fail.
            concept_url = f"https://store.playstation.com/{PS_PATHS[region]}/concept/{concept_id}"
            game = ps_detail(client.request(concept_url, headers={"Cache-Control": "no-cache"}),
                             uid, region, row, concept_page_id=concept_id)
            print(f"PlayStation {region.upper()} product {uid}: verified via concept {concept_id}")
            return game


def scrape_ps(client, region, now):
    candidates, total = ps_candidates(client, region)
    games = []
    for uid, row, concept_id in candidates:
        announced = bool(re.fullmatch(r"\d{1,20}", uid))
        url = f"https://store.playstation.com/{PS_PATHS[region]}/{'concept' if announced else 'product'}/{uid}"
        g = ps_page_game(client, url, uid, region, row, announced, concept_id=concept_id)
        if g and still_upcoming(g, now):
            games.append(g)
    return games, {"name": "PlayStation Store official Coming Soon / Pre-order category and product pages",
                   "url": f"https://store.playstation.com/{PS_PATHS[region]}/category/{PS_CATEGORIES[region]}/1",
                   "candidateCount": total, "productPages": len(candidates), "coverage": "official-category",
                   "notes": []}


def group_games(games):
    """Keep standard editions in the list; expose sibling products as versions."""
    def without_languages(title):
        # Store locales append language lists to both standard and deluxe
        # products. Remove only an obvious language suffix before comparing.
        return re.sub(r"\s*\((?=[^)]*(?:中文|英文|韓文|日文|Chinese|English|Japanese|Korean))[^)]*\)$", "", title, flags=re.I)

    def stem(title):
        title = unicodedata.normalize("NFKC", title).translate(str.maketrans({"’": "'", "‘": "'"}))
        return EDITION_WORDS.sub("", without_languages(title)).strip(" -–—:：")

    groups = {}
    for game in games:
        title_stem = stem(game["title"])
        key = (game["conceptId"], title_stem.casefold(), game["releaseDate"] or game["releaseDateRaw"])
        groups.setdefault(key, []).append(game)
    output = []
    for siblings in groups.values():
        siblings.sort(key=lambda g: (0 if re.search(r"standard|通常|一般|普通|標準", g.get("edition") or "", re.I) else 1,
                                     1 if EDITION_WORDS.search(without_languages(g["title"])) else 0,
                                     g["price"] if g["price"] is not None else float("inf"), g["title"]))
        primary = siblings[0]
        primary["versions"] = [{"key": v["key"], "id": v["id"], "title": v["title"],
                                "edition": v["edition"], "url": v["url"], "price": v["price"],
                                "originalPrice": v["originalPrice"], "offer": v["offer"],
                                "memberOffer": v["memberOffer"]} for v in siblings]
        output.append(primary)
    output.sort(key=lambda g: (g["releaseDate"] is None, g["releaseDate"] or "9999", g["title"].casefold()))
    return output


def validate_snapshot(data):
    if not isinstance(data, dict):
        raise SourceError("Invalid upcoming snapshot")
    region = str(data.get("region", "")).lower()
    store = data.get("store")
    if data.get("schemaVersion") != 1 or data.get("kind") != "upcoming" or region not in ZONES or store not in ("nintendo", "playstation"):
        raise SourceError("Invalid upcoming snapshot metadata")
    if data.get("region") != region.upper() or data.get("status") != "success" or data.get("currency") != CURRENCIES[region] or data.get("timezone") != ZONES[region]:
        raise SourceError("Invalid upcoming snapshot context")
    source = data.get("source")
    if source is not None and not isinstance(source, dict):
        raise SourceError("Invalid upcoming source metadata")
    notes = (source or {}).get("notes")
    if notes is not None and (not isinstance(notes, list) or any(not isinstance(note, str) for note in notes)):
        raise SourceError("Invalid upcoming source notes")
    updated = timestamp(data.get("updatedAt"))
    if (updated - datetime.now(timezone.utc)).total_seconds() > 300:
        raise SourceError("Upcoming completion time is in the future")
    games = data.get("games")
    if not isinstance(games, list) or not 0 < len(games) <= 25000 or type(data.get("gameCount")) is not int or data.get("gameCount") != len(games):
        raise SourceError("Empty or incomplete upcoming snapshot; preserving previous data")

    def numeric(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SourceError("Upcoming prices must be JSON numbers")
        return amount(value)

    def offer_valid(offer, scope):
        if offer is None:
            return
        if not isinstance(offer, dict) or offer.get("scope") != scope:
            raise SourceError("Upcoming offer scope changed")
        current, original = numeric(offer.get("price")), numeric(offer.get("originalPrice"))
        percent = offer.get("discountPercent")
        if original <= current or isinstance(percent, bool) or not isinstance(percent, (float, int)) or not math.isfinite(percent) or not 0 <= percent <= 100 or abs(percent - (1 - current / original) * 100) > .11:
            raise SourceError("Invalid upcoming offer amounts")
        for field in ("startsAt", "endsAt"):
            if offer.get(field) is not None:
                timestamp(offer[field])
        if offer.get("startsAt") and offer.get("endsAt") and timestamp(offer["startsAt"]) >= timestamp(offer["endsAt"]):
            raise SourceError("Invalid upcoming offer interval")
        if offer.get("endsAtRaw") is not None and not isinstance(offer["endsAtRaw"], str):
            raise SourceError("Invalid raw upcoming offer deadline")

    def version_valid(version):
        if not isinstance(version, dict) or any(not isinstance(version.get(k), str) or not version[k].strip() for k in ("key", "title", "url")):
            raise SourceError("Invalid upcoming version identity")
        for field in ("id", "edition"):
            if version.get(field) is not None and not isinstance(version[field], str):
                raise SourceError("Invalid upcoming optional text")
        (playstation_url if store == "playstation" else official_url)(version["url"])
        if store == "nintendo" and not any(urlsplit(version["url"]).hostname == h or urlsplit(version["url"]).hostname.endswith("." + h) for h in ("nintendo.com", "nintendo.co.jp", "nintendo.com.hk")):
            raise SourceError("Unexpected Nintendo product host")
        for field in ("price", "originalPrice"):
            if version.get(field) is not None:
                numeric(version[field])
        if version.get("originalPrice") is not None and (version.get("price") is None or version["originalPrice"] <= version["price"]):
            raise SourceError("Invalid upcoming original price")
        offer_valid(version.get("offer"), "public")
        offer_valid(version.get("memberOffer"), "member")
        if version.get("offer") and (version["offer"]["price"] != version.get("price") or version["offer"]["originalPrice"] != version.get("originalPrice")):
            raise SourceError("Upcoming offer disagrees with its version price")

    for g in games:
        version_valid(g)
        for field in ("publisher", "conceptId", "releaseDateRaw"):
            if g.get(field) is not None and not isinstance(g[field], str):
                raise SourceError("Invalid upcoming game text")
        if not g.get("title") or g.get("region") != region or g.get("currency") != CURRENCIES[region]:
            raise SourceError("Invalid upcoming game identity")
        if g.get("platform") != ("ps5" if store == "playstation" else "switch2"):
            raise SourceError("Invalid upcoming platform")
        if g.get("datePrecision") not in ("day", "year", "season", "tbd"):
            raise SourceError("Invalid upcoming date precision")
        if g["datePrecision"] == "day":
            try:
                value = g.get("releaseDate")
                if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
                    raise ValueError("Missing date")
            except ValueError as exc:
                raise SourceError("Invalid exact upcoming date") from exc
        if g["datePrecision"] != "day" and g.get("releaseDate") is not None:
            raise SourceError("Approximate upcoming date fabricated")
        if g.get("releaseAt") is not None:
            timestamp(g["releaseAt"])
        image_url(g.get("image"), store)
        image_url(g.get("imageFallback"), store)
        if not isinstance(g.get("versions"), list) or not g["versions"]:
            raise SourceError("Upcoming versions missing")
        for version in g["versions"]:
            version_valid(version)
        if len({v["key"] for v in g["versions"]}) != len(g["versions"]):
            raise SourceError("Duplicate upcoming version key")
    if len({g["key"] for g in games}) != len(games):
        raise SourceError("Duplicate upcoming game key")
    return data


def refresh(region, store, directory, client=None, scraper=None, clock=None):
    client = client or Client()
    directory = Path(directory)
    stem = f"upcoming-{'ps5' if store == 'playstation' else 'ns2'}-{region}"
    destination = directory / f"{stem}.json"
    previous_at = None
    if destination.exists():
        try:
            old = validate_snapshot(json.loads(destination.read_text()))
            if old["store"] == store and old["region"] == region.upper():
                previous_at = old["updatedAt"]
        except (SourceError, ValueError, KeyError, TypeError):
            pass
    now = clock or datetime.now(ZoneInfo(ZONES[region]))
    started = now.isoformat(timespec="seconds")
    try:
        if scraper:
            games, source = scraper(client, now)
        elif store == "playstation":
            games, source = scrape_ps(client, region, now)
        else:
            games, source = {"hk": scrape_hk, "jp": scrape_jp, "us": scrape_us}[region](client, now)
        completed = datetime.now(ZoneInfo(ZONES[region])) if clock is None else clock
        games = group_games([expire_offers(g, completed) for g in games if still_upcoming(g, completed)])
        snapshot = {"schemaVersion": 1, "kind": "upcoming", "store": store, "region": region.upper(),
                    "timezone": ZONES[region], "currency": CURRENCIES[region],
                    "updatedAt": completed.isoformat(timespec="seconds"), "status": "success",
                    "gameCount": len(games), "source": source, "games": games}
        validate_snapshot(snapshot)
        atomic_json(destination, snapshot)
        atomic_json(directory / f"{stem}.status.json",
                    {"region": region.upper(), "store": store, "status": "success", "attemptedAt": started,
                     "completedAt": snapshot["updatedAt"], "lastSuccessAt": snapshot["updatedAt"],
                     "requestCount": client.request_count, "error": None})
        return snapshot
    except Exception as exc:
        atomic_json(directory / f"{stem}.status.json",
                    {"region": region.upper(), "store": store, "status": "failed", "attemptedAt": started,
                     "completedAt": datetime.now(ZoneInfo(ZONES[region])).isoformat(timespec="seconds"),
                     "lastSuccessAt": previous_at, "requestCount": client.request_count,
                     "error": f"{type(exc).__name__}: {exc}"[:500]})
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", choices=("nintendo", "playstation"), required=True)
    parser.add_argument("--region", choices=tuple(ZONES), required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "site/data")
    args = parser.parse_args()
    try:
        snapshot = refresh(args.region, args.store, args.output)
        print(f"Upcoming {args.store} {args.region.upper()}: {snapshot['gameCount']} games at {snapshot['updatedAt']}")
        return 0
    except Exception as exc:
        print(f"FAILED upcoming {args.store} {args.region.upper()}: {exc}. Previous snapshot preserved.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
