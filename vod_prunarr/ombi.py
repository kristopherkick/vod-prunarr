"""Read approved requests from Ombi. Read-only (GET requests only)."""
try:
    from . import jellyfin
except ImportError:  # loaded as a plain file
    import jellyfin


class Client(jellyfin.Client):
    service = "Ombi"

    def headers(self):
        return {"ApiKey": self.key, "Accept": "application/json"}


def _state(request, suffix=""):
    """True if approved or already available, and not denied."""
    return bool((request.get("approved" + suffix) or request.get("available" + suffix))
                and not request.get("denied" + suffix))


def _lower(item):
    return {k[:1].lower() + k[1:]: v for k, v in item.items()} if isinstance(item, dict) else {}


def _keys(title, date, tmdb, imdb):
    keys = set()
    if tmdb and str(tmdb) != "0":
        keys.add(f"tmdb:{tmdb}")
    if imdb:
        keys.add(f"imdb:{imdb}")
    name = jellyfin.normalize(title)
    if name:
        year = str(date or "")[:4]
        keys.add(f"name:{name}|*")
        if year.isdigit() and int(year) > 1880:
            # Providers and Ombi often disagree by a year.
            keys.update(f"name:{name}|{y}" for y in range(int(year) - 1, int(year) + 2))
        else:
            keys.add(f"name:{name}|any")
    return keys


def approved_titles(client, logger):
    """({'movie': keys, 'series': keys}, {'movie': count, 'series': count})"""
    found, counts = {"movie": set(), "series": set()}, {"movie": 0, "series": 0}
    for kind, path in (("movie", "/api/v1/Request/movie"), ("series", "/api/v1/Request/tv")):
        requests = client.get(path)
        if not isinstance(requests, list):
            raise jellyfin.JellyfinError(f"Ombi gave an unexpected answer for {path}. Check the URL.")
        for request in map(_lower, requests):
            if kind == "movie":
                wanted = _state(request) or _state(request, "4K")
                tmdb = request.get("theMovieDbId")
            else:
                # A show is one entry with a child request per person; one approval is enough.
                wanted = any(_state(_lower(c)) for c in request.get("childRequests") or [])
                tmdb = request.get("externalProviderId")
            if wanted:
                counts[kind] += 1
                found[kind] |= _keys(request.get("title"), request.get("releaseDate"), tmdb, request.get("imdbId"))
        logger.info("Ombi: %d of %d %s requests are approved", counts[kind], len(requests), kind)
    return found, counts


def matches(keys, name, year, tmdb, imdb):
    if (tmdb and f"tmdb:{tmdb}" in keys) or (imdb and f"imdb:{imdb}" in keys):
        return True
    name = jellyfin.normalize(name)
    if not name:
        return False
    # With no year in the catalog, the name alone decides: keeping too much is the safe side.
    return f"name:{name}|{year}" in keys or f"name:{name}|any" in keys if year else f"name:{name}|*" in keys
