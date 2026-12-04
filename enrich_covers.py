#!/usr/bin/env python3
"""Ergaenzt die unveraenderten offiziellen Chart-Ranglisten um optionale Single-Cover.

Quelle fuer die Cover: MusicBrainz + Cover Art Archive (beide ohne API-Key).
Unpassende oder nicht bestaetigte Cover werden NICHT verwendet.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
import json
import logging
import re
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

CHARTS = Path("charts-latest.json")
PREVIOUS = Path("/tmp/charts-before-sync.json")
USER_AGENT = (
    "ChartsMorgenueberblick/1.1 "
    "(https://github.com/tpab7/charts-morgenueberblick; cover lookup)"
)
COVER_SOURCE = "MusicBrainz / Cover Art Archive"
CACHE_RETRY_DAYS = 14
_last_mb_call = 0.0


def clean(value: str) -> str:
    value = unicodedata.normalize("NFKD", value or "")
    value = "".join(c for c in value if not unicodedata.combining(c))
    value = value.casefold().replace("&", " and ")
    return " ".join(re.findall(r"[a-z0-9]+", value))


def lead_artist(value: str) -> str:
    # Das originale feat./Duett bleibt fuer die Charts unangetastet.
    return re.split(r"\s+(?:feat\.?|featuring|ft\.?|vs\.?|x)\s+|\s*[,;&]\s*", value, maxsplit=1, flags=re.I)[0].strip()


def artist_credit(item: dict) -> str:
    parts = item.get("artist-credit") or []
    return "".join(p.get("name", "") if isinstance(p, dict) else str(p) for p in parts)


def request_json(url: str, *, is_musicbrainz: bool = False) -> dict:
    global _last_mb_call
    if is_musicbrainz:
        elapsed = time.monotonic() - _last_mb_call
        if elapsed < 1.2:
            time.sleep(1.2 - elapsed)
        _last_mb_call = time.monotonic()
    req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urlopen(req, timeout=16) as response:
            return json.load(response)
    except (HTTPError, URLError, TimeoutError, ValueError) as err:
        raise RuntimeError(f"Abruf nicht moeglich: {url.split('?')[0]} ({err})") from err


def find_candidates(title: str, artist: str) -> list[dict]:
    # Suchanfragen auf Single-Releases beschraenken. Nicht Album-Cover raten.
    escaped = lambda s: re.sub(r'["\\]', ' ', s)
    query = (
        f'releasegroup:"{escaped(title)}" AND '
        f'artistname:"{escaped(lead_artist(artist))}" AND primarytype:single'
    )
    params = urlencode({"query": query, "fmt": "json", "limit": 20})
    url = f"https://musicbrainz.org/ws/2/release-group/?{params}"
    return request_json(url, is_musicbrainz=True).get("release-groups", [])


def matched(item: dict, row: dict, chart_year: int) -> bool:
    if item.get("primary-type", "").casefold() != "single":
        return False
    earliest = str(item.get("first-release-date", ""))[:4]
    if earliest.isdigit() and int(earliest) > chart_year + 1:
        return False
    wanted_title = clean(row["title"])
    candidate_title = clean(item.get("title", ""))
    # Ein exakter Titel, oder mindestens 88% Aehnlichkeit; z.B. Klammerzusatz.
    if min(len(wanted_title), len(candidate_title)) < 4:
        return False
    title_score = SequenceMatcher(None, wanted_title, candidate_title).ratio()
    if title_score < 0.88:
        return False
    lead = clean(lead_artist(row["artist"]))
    present = clean(artist_credit(item))
    # Artikel/Schreibweisen wie *NSYNC / 'N Sync duerfen abweichen.
    a, b = lead.replace(" ", ""), present.replace(" ", "")
    if not a or not b:
        return False
    return a in b or SequenceMatcher(None, a, b).ratio() >= 0.82


def cover_for(row: dict, chart_year: int) -> dict | None:
    candidates = find_candidates(row["title"], row["artist"])
    matches = [c for c in candidates if matched(c, row, chart_year)]
    matches.sort(
        key=lambda c: (
            SequenceMatcher(None, clean(row["title"]), clean(c.get("title", ""))).ratio(),
            c.get("score", 0),
        ), reverse=True,
    )
    for candidate in matches[:5]:
        mbid = candidate.get("id", "")
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", mbid):
            continue
        try:
            info = request_json(f"https://coverartarchive.org/release-group/{mbid}")
        except RuntimeError as err:
            # Ein fehlendes Cover ist normal; versuche ggf. andere Single-Veroeffentlichungen.
            logging.info("Cover nicht vorhanden fuer %s: %s", candidate.get("title"), err)
            continue
        front = next((im for im in info.get("images", []) if im.get("front") is True), None)
        if not front:
            continue
        thumbs = front.get("thumbnails") or {}
        url = thumbs.get("250") or thumbs.get("small") or front.get("image")
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            continue
        return {
            "cover_url": url.replace("http://", "https://", 1),
            "cover_source": COVER_SOURCE,
            "cover_page_url": f"https://musicbrainz.org/release-group/{mbid}",
        }
    return None


def preserve_or_refresh(data: dict, before: dict, today: date) -> tuple[int, int, int]:
    found = missing = errors = 0
    for group_name in ("aktuell", "historisch"):
        group = data["charts"][group_name]
        chart_year = int(group["chart_date"][:4])
        prev_group = before.get("charts", {}).get(group_name, {})
        old_rows = {
            (clean(x.get("artist", "")), clean(x.get("title", ""))): x
            for x in prev_group.get("top10", [])
        }
        for row in group["top10"]:
            previous = old_rows.get((clean(row["artist"]), clean(row["title"])), {})
            was_checked = previous.get("cover_checked_on", "")
            try:
                age = (today - date.fromisoformat(was_checked)).days
            except (TypeError, ValueError):
                age = CACHE_RETRY_DAYS
            if previous.get("cover_url") or (0 <= age < CACHE_RETRY_DAYS):
                for field in ("cover_url", "cover_source", "cover_page_url", "cover_checked_on"):
                    if field in previous:
                        row[field] = previous[field]
                if previous.get("cover_url"):
                    found += 1
                else:
                    missing += 1
                continue
            try:
                cover = cover_for(row, chart_year)
                row.update(cover or {"cover_url": None})
                row["cover_checked_on"] = today.isoformat()
                if cover:
                    found += 1
                else:
                    missing += 1
            except Exception as err:
                # Grunddaten niemals von einer externen Cover-API abhaengig machen.
                logging.warning("Cover-Suche fehlgeschlagen fuer %s / %s: %s", row["artist"], row["title"], err)
                if previous.get("cover_url"):
                    for field in ("cover_url", "cover_source", "cover_page_url", "cover_checked_on"):
                        if field in previous:
                            row[field] = previous[field]
                    found += 1
                else:
                    row["cover_url"] = None
                    errors += 1
    return found, missing, errors


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    data = json.loads(CHARTS.read_text(encoding="utf-8"))
    before = json.loads(PREVIOUS.read_text(encoding="utf-8")) if PREVIOUS.exists() else {}
    found, missing, errors = preserve_or_refresh(data, before, datetime.now(timezone.utc).date())
    CHARTS.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    logging.info("Cover-Suche: %d gefunden, %d ohne Treffer, %d temporaere Fehler", found, missing, errors)


if __name__ == "__main__":
    main()
