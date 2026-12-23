"""Read what has been watched or favorited in Jellyfin. Read-only (GET requests only)."""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

PAGE = 500
# (filter, item types). Jellyfin is very slow at working out whether a whole series
# is played, and played episodes already identify the series, so Series is only
# asked about for favorites.
QUERIES = (("IsPlayed", "Movie,Episode"), ("IsResumable", "Movie,Episode"),
           ("IsFavorite", "Movie,Series,Episode"))


class JellyfinError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # A redirect would carry the API key to another address.
    def redirect_request(self, *args, **kwargs):
        return None


def normalize(name):
    return "".join(ch for ch in str(name or "").lower() if ch.isalnum())


def _folder_name(path, kind):
    """The title folder vod2mlib created, e.g. '.../Show (2001) {tmdb-7}/Season 01/x.strm' -> 'Show'."""
    parts = [p for p in re.split(r"[\\/]", path or "") if p]
    if kind != "series" or (parts and "." in parts[-1]):
        parts = parts[:-1]  # drop the file name
    while kind == "series" and parts and re.match(r"(?i)^(season[ ._-]*\d+|specials)$", parts[-1]):
        parts = parts[:-1]
    if not parts:
        return ""
    name = re.sub(r"\s*(\{tmdb-\d+\}|\[tmdbid-\d+\])", "", parts[-1])
    return re.sub(r"\s*\(\d{4}\)\s*$", "", name).strip()


class Client:
    service = "Jellyfin"

    def headers(self):
        return {"Authorization": f'MediaBrowser Token="{self.key}"', "Accept": "application/json"}

    def __init__(self, url, api_key, timeout=600):
        url = str(url or "").strip().rstrip("/")
        if urllib.parse.urlparse(url).scheme not in ("http", "https"):
            raise JellyfinError(f"{self.service} URL must start with http:// or https://")
        if not str(api_key or "").strip():
            raise JellyfinError(f"{self.service} API key is empty")
        self.url, self.key, self.timeout = url, str(api_key).strip(), timeout
        self._open = urllib.request.build_opener(_NoRedirect).open

    def get(self, path, **params):
        query = urllib.parse.urlencode(params)
        request = urllib.request.Request(
            f"{self.url}{path}{'?' + query if query else ''}",
            headers=self.headers())
        try:
            with self._open(request, timeout=self.timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            hint = " (check the API key)" if exc.code in (401, 403) else ""
            raise JellyfinError(f"{self.service} answered {exc.code} for {path}{hint}")
        except (OSError, ValueError) as exc:
            what = f"{path} {params['filters']}" if "filters" in params else path
            raise JellyfinError(f"Could not read {self.service} at {self.url} ({what}): {getattr(exc, 'reason', exc)}")

    def items(self, **params):
        start = 0
        while True:
            page = self.get("/Items", startIndex=start, limit=PAGE, enableTotalRecordCount="false",
                            enableImages="false", enableUserData="false", **params)
            batch = page.get("Items") or []
            yield from batch
            start += len(batch)
            if len(batch) < PAGE:
                return


def watched_titles(client, logger, tick=lambda count: None):
    """{'movie': set of keys, 'series': set of keys} for anything any user has played,
    started or favorited. Keys are 'tmdb:<id>', 'imdb:<id>' and 'name:<normalized>'."""
    found = {"movie": set(), "series": set()}
    total = 0
    series_ids = set()

    def add(kind, item, folder=True):
        ids = {k.lower(): v for k, v in (item.get("ProviderIds") or {}).items() if v}
        keys = found[kind]
        for source in ("tmdb", "imdb"):
            if ids.get(source):
                keys.add(f"{source}:{ids[source]}")
        names = [item.get("Name")]
        if folder:
            names.append(_folder_name(item.get("Path"), kind))
        keys.update(f"name:{normalize(n)}" for n in names if normalize(n))

    users = client.get("/Users")
    if not users:
        raise JellyfinError("Jellyfin returned no users")
    for number, user in enumerate(users, 1):
        for flt, types in QUERIES:
            started, count = time.monotonic(), 0
            logger.info("Jellyfin: user %d of %d, %s...", number, len(users), flt)
            for item in client.items(userId=user["Id"], recursive="true", filters=flt,
                                     includeItemTypes=types, fields="ProviderIds,Path"):
                count += 1
                total += 1
                tick(total)
                kind = item.get("Type")
                if kind == "Movie":
                    add("movie", item)
                elif kind == "Series":
                    add("series", item)
                elif kind == "Episode" and item.get("SeriesId"):
                    series_ids.add(item["SeriesId"])
            logger.info("Jellyfin: user %d %s: %d items in %.0f s", number, flt, count,
                        time.monotonic() - started)
    ids = sorted(series_ids)
    for start in range(0, len(ids), 100):
        for item in client.items(ids=",".join(ids[start:start + 100]), fields="ProviderIds,Path"):
            add("series", item)
    logger.info("Jellyfin: %d users, %d watched or favorite series", len(users), len(series_ids))
    return found
