"""Find an app and fetch its Play Store reviews (PRD 6.1, 6.2)."""
import json
import re
from datetime import datetime, timedelta
from typing import Optional

from google_play_scraper import Sort, app, reviews, search

import config

# Privacy: we copy only these fields. userName / userImage are never kept.
KEEP_FIELDS = ("reviewId", "content", "score", "at", "thumbsUpCount", "reviewCreatedVersion")

# First entry is the default: complaint-first (PRD v1.1, 17.1) so quota isn't spent tagging praise.
STAR_FILTERS = {
    "1-3 stars": [1, 2, 3],
    "All": None,
    "1-2 stars only": [1, 2],
    "3 stars": [3],
    "4-5 stars": [4, 5],
}

PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")


class FetchError(Exception):
    """An error whose message is safe to show to the user as-is."""


def parse_app_input(text: str) -> tuple[str, str]:
    """Classify the input box text as ('package', id) or ('name', query)."""
    text = text.strip()
    if "play.google.com" in text:
        match = re.search(r"[?&]id=([A-Za-z0-9._]+)", text)
        if not match:
            raise FetchError("That link has no app id in it. Paste the full Play Store link (it contains 'id=').")
        return "package", match.group(1)
    if PACKAGE_RE.match(text):
        return "package", text
    if not text:
        raise FetchError("Type an app name, paste a Play Store link, or enter a package id.")
    return "name", text


def search_apps(query: str, n_hits: int = 5) -> list[dict]:
    """Search by name. Returns a list of results that have a usable package id."""
    try:
        # Ask for extra hits because some come back without an id and are dropped.
        hits = search(query, lang=config.LANG, country=config.COUNTRY, n_hits=n_hits + 3)
    except Exception as exc:
        print(f"[search error] {exc!r}")
        raise FetchError("Search didn't work — paste the Play Store link instead.")

    results = []
    for position, hit in enumerate(hits):
        package_id = hit.get("appId")
        if not package_id and position == 0:
            package_id = _top_hit_package_id(query) or _id_from_demo_title(hit.get("title", ""))
        if package_id:
            results.append({**hit, "appId": package_id})
    if not results:
        raise FetchError("Search didn't work — paste the Play Store link instead.")
    return results[:n_hits]


def _id_from_demo_title(title: str) -> Optional[str]:
    for name, package_id in config.DEMO_APPS.items():
        if title.lower().startswith(name.split()[0].lower()):
            return package_id
    return None


def _top_hit_package_id(query: str) -> Optional[str]:
    """Recover the package id of the top search hit.

    Why: google-play-scraper reads that id from a spot Google has moved, so the
    main app comes back with appId=None. The id is still in the page data, so we
    load the same page and take the first package-id-shaped string from the top
    result. Returns None if anything looks different (we then skip the hit).
    """
    try:
        from urllib.parse import quote

        from google_play_scraper.constants.regex import Regex
        from google_play_scraper.constants.request import Formats
        from google_play_scraper.utils.request import get

        dom = get(Formats.Searchresults.build(query=quote(query), lang=config.LANG, country=config.COUNTRY))
        data = {}
        for block in Regex.SCRIPT.findall(dom):
            key, value = Regex.KEY.findall(block), Regex.VALUE.findall(block)
            if key and value:
                data[key[0]] = json.loads(value[0])
        top = data["ds:4"][0][1][0][23][16]
        for text in re.findall(r'"([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+)"', json.dumps(top)):
            if PACKAGE_RE.match(text):
                return text
    except Exception as exc:  # fragile by nature; never break search over it
        print(f"[top hit id lookup failed] {exc!r}")
    return None


def get_app_info(package_id: str) -> dict:
    try:
        return app(package_id, lang=config.LANG, country=config.COUNTRY)
    except Exception as exc:
        print(f"[app info error] {exc!r}")
        raise FetchError(
            "Couldn't find that app on the Play Store. Check the package id or link and try again."
        )


def fetch_reviews(package_id: str, count: int, star_filter: str = "All") -> list[dict]:
    """Fetch up to `count` newest reviews, paging in chunks of 200.

    The star filter is applied one score at a time because the scraper accepts a
    single score. Results are merged and re-sorted newest first.
    """
    scores = STAR_FILTERS[star_filter] or [None]
    per_score = count if len(scores) == 1 else -(-count // len(scores))
    rows: list[dict] = []
    try:
        for score in scores:
            token = None
            got = 0
            while got < per_score:
                batch, token = reviews(
                    package_id,
                    lang=config.LANG,
                    country=config.COUNTRY,
                    sort=Sort.NEWEST,
                    count=min(200, per_score - got),
                    filter_score_with=score,
                    continuation_token=token,
                )
                if not batch:
                    break
                rows.extend(_slim(r) for r in batch)
                got += len(batch)
                if token is None:
                    break
    except Exception as exc:
        print(f"[review fetch error] {exc!r}")
        raise FetchError("Couldn't download reviews from the Play Store right now. Wait a minute and try again.")

    rows.sort(key=lambda r: r["at"], reverse=True)
    return rows[:count]


def _slim(raw: dict) -> dict:
    row = {k: raw.get(k) for k in KEEP_FIELDS}
    row["has_reply"] = bool(raw.get("replyContent"))  # true/false only, never the text
    return row


def filter_by_date(rows: list[dict], days: Optional[int]) -> list[dict]:
    """Keep reviews from the last `days` days. None means keep everything."""
    if days is None:
        return rows
    cutoff = datetime.now() - timedelta(days=days)
    return [r for r in rows if r["at"] >= cutoff]
