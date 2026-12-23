"""VOD Prunarr: rule-based pruning of Dispatcharr's VOD catalog.

Removes movies/series that match user rules from the VOD tables only, and
retires the .strm/.nfo stubs that point at them. Never touches categories, M3U
accounts, channels or Live TV.

A stub belongs to a title only if the URL inside its .strm carries that
movie's or episode's UUID; folder names are never trusted.
"""
import contextlib
import csv
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

try:
    from . import jellyfin, monitor, notify_client, ombi
except ImportError:  # loaded as a plain file
    import jellyfin
    import monitor
    import notify_client
    import ombi

SCHEDULE_TASK_NAME = "vod_prunarr.auto_prune"
SCHEDULED_TASK_CELERY_NAME = "vod_prunarr.scheduled_prune"

PREVIEW_VALID_SECONDS = 2 * 3600
LARGEST_LIMIT = 40
COMPARE_LIMITS = (100, 150, 200, 300)
BRAKE_FLOOR = 50
DATA_DIR_NAMES = ("vod_prunarr", "vod-prunarr")
AFTER_CUTOFF_HOURS = 4
VOD_START_WAIT = 300     # seconds for the VOD load to begin after a channel refresh
VOD_FINISH_WAIT = 7200   # seconds for it to finish
VOD_POLL = 5
BUSY_TRIES, BUSY_WAIT = 30, 60  # if a manual run is in progress when the load ends
RETIRED_DAYS = 365  # how long IDs of removed titles are remembered
_BULLETS = r'▪▫■□●○•·◦‣⁃︎️'
STUB_READERS = 16  # parallel reads; one at a time is very slow on a network or FUSE share
NOTIFY_DIR = notify_client.DEFAULT_BASE
NOTIFY_TITLES = 10
CHECK_LIMIT = 15
STUB_EXTS = (".strm", ".nfo")
VIDEO_EXTS = (".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".wmv", ".mpg", ".mpeg", ".iso", ".m2ts", ".webm")
STUB_UUID_RE = re.compile(r"/proxy/vod/(?:movie|episode)/([0-9a-fA-F-]{36})")
SEASON_DIR_RE = re.compile(r"^(season[ ._-]*\d+|specials)$", re.IGNORECASE)
TRASH_STAMP_RE = re.compile(r"^\d{8}-\d{6}$")
# Settings that change what gets removed. A preview, and permission for
# scheduled runs, are only valid while these stay the same.
KIND_KEYS = ("exclude_name_patterns", "never_prune", "min_year", "min_rating", "exclude_genres",
             "exclude_categories", "exclude_languages", "keep_min_rating")
# Setting prefix for each title type.
PREFIX = {"series": "series_", "movie": "movies_"}
RULE_KEYS = tuple(p + k for p in PREFIX.values() for k in KIND_KEYS) + (
    "max_episodes_per_series", "apply_to", "movies_root", "series_root",
    "jellyfin_protect", "jellyfin_url", "ombi_protect", "ombi_url")
RULE_LABELS = {
    "name": "name pattern",
    "episodes": "episode limit",
    "year": "minimum year",
    "rating": "minimum rating",
    "genre": "genre",
    "category": "category",
    "language": "language",
}


KEPT_LABELS = {"never_prune": "Never prune", "watched": "watched in Jellyfin", "ombi": "approved in Ombi",
               "rated": "high rating"}


class PrunarrError(Exception):
    pass


class Busy(PrunarrError):
    pass


class Stopped(PrunarrError):
    """The run was asked to stop, or passed its cutoff time."""


# ---------------------------------------------------------------- rules

def _lines(value):
    return [ln.strip() for ln in str(value or "").splitlines() if ln.strip()]


def _compile_patterns(value):
    """One entry per line. Matches as plain text or regex, so "Show (1966)" works as typed."""
    out = []
    for line in _lines(value):
        literal = re.compile(re.escape(line), re.IGNORECASE)
        try:
            regex = re.compile(line, re.IGNORECASE)
        except re.error:
            regex = literal
        out.append((line, (literal, regex)))
    return out


def _matching_line(patterns, names):
    for line, variants in patterns:
        if any(rx.search(n) for rx in variants for n in names):
            return line
    return None


def _number(value, label):
    if value in (None, ""):
        return 0
    try:
        return float(value)
    except (TypeError, ValueError):
        raise PrunarrError(f"{label} must be a number, got {value!r}")


_PREFIX_RE = re.compile(r"^(?:[A-Z]{2,3}\s*[-|]\s+|[A-Z]{2,3}\|\s*|EN\s+)")


def _clean_name(name):
    """Strip provider language prefixes, a (year) and what follows it, and quality tags."""
    text = _PREFIX_RE.sub("", name or "").strip()
    match = re.search(r"\((\d{4})\)", text)
    if match and match.start() > 0:
        text = text[:match.start()]
    text = re.sub(r"\b(4K|UHD|FHD|HD|SD|2160p|1080p|720p|HEVC|H\.?265|H\.?264)\b", "", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", text).strip(" -_.,;:")


class Rules:
    def __init__(self, settings):
        self.exclude, self.never, self.min_year, self.min_rating, self.genres = {}, {}, {}, {}, {}
        self.categories, self.languages, self.keep_rating = {}, {}, {}
        for kind, prefix in PREFIX.items():
            def get(key):
                return settings.get(prefix + key)
            self.exclude[kind] = _compile_patterns(get("exclude_name_patterns"))
            self.never[kind] = _compile_patterns(get("never_prune"))
            self.min_year[kind] = int(_number(get("min_year"), prefix + "min_year"))
            self.min_rating[kind] = _number(get("min_rating"), prefix + "min_rating")
            self.genres[kind] = {g.strip().lower() for g in re.split(r"[,\n]", str(get("exclude_genres") or ""))
                                 if g.strip()}
            self.keep_rating[kind] = _number(get("keep_min_rating"), prefix + "keep_min_rating")
            self.categories[kind] = _compile_patterns(get("exclude_categories"))
            self.languages[kind] = {c.strip().lower() for c in re.split(r"[,\s]+", str(get("exclude_languages") or ""))
                                    if c.strip()}
        self.max_episodes = int(_number(settings.get("max_episodes_per_series"), "max_episodes_per_series"))
        apply_to = settings.get("apply_to") or "both"
        if apply_to not in ("movies", "series", "both"):
            raise PrunarrError(f"apply_to must be movies, series or both, got {apply_to!r}")
        self.kinds = ("movie", "series") if apply_to == "both" else ("movie",) if apply_to == "movies" else ("series",)

    def well_rated(self, kind, rating):
        if self.keep_rating[kind] <= 0:
            return False
        try:
            return float(rating) >= self.keep_rating[kind]
        except (TypeError, ValueError):
            return False

    def match(self, kind, name, year, rating, genre, episodes, categories=(), language=""):
        """Return (reasons, matched_pattern, protected)."""
        names = [name or "", _clean_name(name)]
        if year:
            names.append(f"{names[1]} ({year})")
        reasons = []
        pattern = _matching_line(self.exclude[kind], names)
        if pattern:
            reasons.append("name")
        if kind == "series" and self.max_episodes > 0 and episodes > self.max_episodes:
            reasons.append("episodes")
        # Unknown year / rating / genre never excludes a title.
        if self.min_year[kind] > 0 and year and year < self.min_year[kind]:
            reasons.append("year")
        if self.min_rating[kind] > 0:
            try:
                value = float(rating)
            except (TypeError, ValueError):
                value = 0.0
            if 0 < value < self.min_rating[kind]:
                reasons.append("rating")
        if self.genres[kind]:
            tokens = {g.strip().lower() for g in re.split(r"[,/|;]", genre or "") if g.strip()}
            if tokens & self.genres[kind]:
                reasons.append("genre")
        # A title listed in several categories goes only if every one of them is excluded.
        if self.categories[kind] and categories and all(
                c and _matching_line(self.categories[kind], [c]) for c in categories):
            reasons.append("category")
        if language and language.lower() in self.languages[kind]:
            reasons.append("language")
        protected = bool(reasons) and _matching_line(self.never[kind], names) is not None
        return reasons, pattern, protected


def _rules_hash(settings):
    blob = json.dumps({k: str(settings.get(k) or "").strip() for k in RULE_KEYS}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


def _identities(kind, row):
    lang = row.get("language") or ""
    keys = []
    if row.get("tmdb_id"):
        keys.append(f"{kind}|tmdb|{row['tmdb_id']}|{lang}")
    if row.get("imdb_id"):
        keys.append(f"{kind}|imdb|{row['imdb_id']}|{lang}")
    keys.append(f"{kind}|name|{_clean_name(row.get('name')).lower()}|{row.get('year') or ''}|{lang}")
    return keys


# ---------------------------------------------------------------- state

def _plugin_key():
    """The key Dispatcharr stores this plugin under: its folder name."""
    return os.path.basename(os.path.dirname(os.path.abspath(__file__))).replace(" ", "_").lower()


def _assigned_data_dir(cfg):
    """The data folder Dispatcharr assigns to this plugin, for scheduled runs, which get no context."""
    plugins = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(plugins, "_data", cfg.slug or cfg.key)


def _copy_earlier_data(data_dir, logger):
    """Copy data once from an earlier install that had another folder name.

    A ZIP import is assigned _data/vod_prunarr, an install from the plugin directory
    _data/vod-prunarr. Only a folder that was never used is filled. The earlier one is
    left as it is and never read again. Without this, switching would forget what was
    approved and removed.
    """
    parent, name = os.path.split(os.path.abspath(data_dir))
    if name not in DATA_DIR_NAMES or any(
            os.path.exists(os.path.join(data_dir, used)) for used in ("state.json", "run.lock")):
        return
    for other in DATA_DIR_NAMES:
        source = os.path.join(parent, other)
        if other == name or not os.path.isfile(os.path.join(source, "state.json")):
            continue
        try:
            os.makedirs(data_dir, exist_ok=True)
            if os.path.isdir(os.path.join(source, "runs")):
                shutil.copytree(os.path.join(source, "runs"), os.path.join(data_dir, "runs"), dirs_exist_ok=True)
            # state.json goes last: it marks the copy as complete.
            for item in ("retired.json", "state.json"):
                if os.path.isfile(os.path.join(source, item)):
                    target = os.path.join(data_dir, item)
                    shutil.copyfile(os.path.join(source, item), target + ".tmp")
                    os.replace(target + ".tmp", target)
        except OSError as exc:
            raise PrunarrError(f"Cannot copy earlier data from {source}: {exc}. Nothing was changed.")
        logger.info("Copied earlier data from %s to %s", source, data_dir)


def _state_path(data_dir):
    return os.path.join(data_dir, "state.json")


def _load_state(data_dir):
    try:
        with open(_state_path(data_dir), encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}
    except ValueError:
        raise PrunarrError(f"{_state_path(data_dir)} is corrupt. Delete it and run Preview again.")


def _save_state(data_dir, state):
    tmp = _state_path(data_dir) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, _state_path(data_dir))


def _boot_id():
    """Changes when the container restarts."""
    try:
        with open("/proc/1/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return ""


@contextlib.contextmanager
def _run_lock(data_dir, name="run.lock", wait=2):
    try:
        import fcntl
    except ImportError:
        yield
        return
    os.makedirs(data_dir, exist_ok=True)
    with open(os.path.join(data_dir, name), "w") as fh:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise Busy("Another VOD Prunarr run is already in progress.")
                time.sleep(0.2)  # Progress and Stop hold the lock for an instant
        yield


# ---------------------------------------------------------------- catalog

def _watched(settings, state, logger, progress=None):
    """Titles Jellyfin says were watched. Any failure stops the run, so nothing is removed blind."""
    if not settings.get("jellyfin_protect"):
        return None
    try:
        client = jellyfin.Client(settings.get("jellyfin_url"), settings.get("jellyfin_api_key"))
        found = jellyfin.watched_titles(client, logger, progress.step if progress else lambda n: None)
    except jellyfin.JellyfinError as exc:
        raise PrunarrError(f"Jellyfin protection is on but failed, so nothing was done: {exc}")
    state["watched"] = {k: sorted(v) for k, v in found.items()}
    return found


def _approved(settings, state, logger):
    """Titles approved in Ombi. Like Jellyfin, any failure stops the run."""
    if not settings.get("ombi_protect"):
        return None
    try:
        found, counts = ombi.approved_titles(
            ombi.Client(settings.get("ombi_url"), settings.get("ombi_api_key")), logger)
    except jellyfin.JellyfinError as exc:
        raise PrunarrError(f"Ombi protection is on but failed, so nothing was done: {exc}")
    state["approved"] = {k: sorted(v) for k, v in found.items()}
    return dict(found, counts=counts)


def _is_approved(approved, kind, row):
    return bool(approved) and ombi.matches(approved.get(kind) or (), _clean_name(row.get("name")), row.get("year"),
                                           row.get("tmdb_id"), row.get("imdb_id"))


def _is_watched(watched, kind, row):
    if not watched:
        return False
    keys = watched.get(kind) or ()
    if row.get("tmdb_id") and f"tmdb:{row['tmdb_id']}" in keys:
        return True
    if row.get("imdb_id") and f"imdb:{row['imdb_id']}" in keys:
        return True
    return f"name:{jellyfin.normalize(_clean_name(row.get('name')))}" in keys


FIELDS = ("id", "uuid", "name", "year", "rating", "genre", "tmdb_id", "imdb_id", "language")


def _episode_counts():
    from apps.vod.models import Episode
    from django.db.models import Count

    return {r["series_id"]: r["n"] for r in
            Episode.objects.order_by().values("series_id").annotate(n=Count("id"))}


def _category_map(kind, ids=None):
    """{title id: set of category names}; None stands for a listing with no category."""
    from apps.vod.models import M3UMovieRelation, M3USeriesRelation

    model, column = (M3UMovieRelation, "movie_id") if kind == "movie" else (M3USeriesRelation, "series_id")
    rows = model.objects.order_by()
    if ids is not None:
        rows = rows.filter(**{f"{column}__in": ids})
    found = {}
    for title_id, name in rows.values_list(column, "category__name").iterator():
        found.setdefault(title_id, set()).add(name)
    return found


def _size(kind, row, counts, remembered):
    if kind != "series":
        return 0
    # A provider refresh re-adds a removed series with no episodes yet, so
    # also use the size it had when it was last removed.
    return max([counts.get(row["id"], 0)] + [remembered.get(k, 0) for k in _identities(kind, row)])


def _evaluate(rules, state, logger, watched=None, inventory=None, progress=None, approved=None):
    """Read the VOD tables and decide what would go. Changes nothing.

    Returns (removed, protected, totals, sizes); sizes lists the episode count
    of every series the episode limit could remove.
    """
    from apps.vod.models import Movie, Series

    remembered = state.get("episode_memory", {})
    counts = _episode_counts()
    removed, protected, totals, sizes = [], [], {}, []
    seen_rows, all_rows = 0, Movie.objects.count() + Series.objects.count()
    for kind, model in (("movie", Movie), ("series", Series)):
        totals[kind] = model.objects.count()
        if kind not in rules.kinds:
            continue
        logger.info("Evaluating %d %s titles...", totals[kind], kind)
        categories = _category_map(kind)
        for row in model.objects.order_by("id").values(*FIELDS).iterator():
            seen_rows += 1
            if progress and seen_rows % 200 == 0:
                progress.step(seen_rows, all_rows)
            episodes = _size(kind, row, counts, remembered)
            seen = _is_watched(watched, kind, row)
            asked = _is_approved(approved, kind, row)
            if kind == "series" and episodes and not seen and not asked and _matching_line(
                    rules.never[kind], [row["name"] or "", _clean_name(row["name"])]) is None:
                if not rules.well_rated(kind, row["rating"]):
                    sizes.append((episodes, counts.get(row["id"], 0)))
            listed = categories.get(row["id"], ())
            if inventory is not None:
                for name in listed:
                    if name:
                        inventory["categories"][(kind, name)] += 1
                inventory["languages"][(kind, row.get("language") or "")] += 1
            reasons, pattern, keep = rules.match(
                kind, row["name"], row["year"], row["rating"], row["genre"], episodes,
                listed, row.get("language"))
            if not reasons:
                continue
            # A title you excluded by name goes whatever its rating.
            rated = "name" not in reasons and rules.well_rated(kind, row["rating"])
            item = dict(row, kind=kind, uuid=str(row["uuid"]), episodes=episodes,
                        stored_episodes=counts.get(row["id"], 0) if kind == "series" else 0,
                        reasons=reasons, pattern=pattern,
                        kept_by="never_prune" if keep else "watched" if seen else "ombi" if asked
                        else "rated" if rated else None)
            (protected if item["kept_by"] else removed).append(item)
    return removed, protected, totals, sizes


def _label(item):
    year = f" ({item['year']})" if item["year"] and f"({item['year']})" not in item["name"] else ""
    size = f" [{item['episodes']} episodes]" if item["kind"] == "series" else ""
    return f"{item['kind']}: {item['name']}{year}{size}"


def _summary(removed):
    movies = sum(1 for i in removed if i["kind"] == "movie")
    series = len(removed) - movies
    episodes = sum(i["stored_episodes"] for i in removed)
    return movies, series, episodes


def _build_report(rules, removed, protected, totals, sizes, watched, inventory, approved):
    movies, series, episodes = _summary(removed)
    out = [
        "VOD PRUNARR PREVIEW (nothing was changed)",
        f"Catalog: {totals['movie']} movies, {totals['series']} series",
        f"Would remove: {movies} movies, {series} series, {episodes} episodes ({len(removed)} titles)",
        "",
        "By rule (a title matching several rules is counted under each):",
    ]
    for kind, heading in (("series", "TV shows"), ("movie", "Movies")):
        out.append(f"  {heading}:")
        for rule, label in RULE_LABELS.items():
            if rule == "episodes" and kind == "movie":
                continue
            hits = [i for i in removed if i["kind"] == kind and rule in i["reasons"]]
            extra = f", {_summary(hits)[2]} episodes" if kind == "series" else ""
            out.append(f"    {label:16s} {len(hits):6d} titles{extra}")
    if "series" in rules.kinds:
        out += ["", "Episode limit comparison (series over each limit, not protected):"]
        for limit in sorted(set(COMPARE_LIMITS) | ({rules.max_episodes} if rules.max_episodes else set())):
            over = [stored for size, stored in sizes if size > limit]
            mark = "  <- current" if limit == rules.max_episodes else ""
            out.append(f"  over {limit:4d}: {len(over):5d} series, {sum(over):7d} episodes{mark}")
    out += ["", "Languages (titles; untagged titles are never excluded by language):"]
    for kind, heading in (("series", "TV shows"), ("movie", "Movies")):
        found = sorted(((n, lang or "untagged") for (k, lang), n in inventory["languages"].items() if k == kind),
                       reverse=True)
        if found:
            out.append(f"  {heading}: " + ", ".join(f"{lang} {n}" for n, lang in found))
    if watched is not None:
        out += ["", f"Jellyfin protection is on: {sum(i['kept_by'] == 'watched' for i in protected)} "
                    "titles that matched a rule are kept because they were watched or favorited."]
        if not any(watched.values()):
            out.append("  WARNING: Jellyfin reported nothing watched. Check the key and users.")
    if approved is not None:
        counts = approved["counts"]
        out += ["", f"Ombi protection is on: {counts['series']} approved shows and {counts['movie']} approved movies; "
                    f"{sum(i['kept_by'] == 'ombi' for i in protected)} titles that matched a rule are kept for this."]
        if not any(counts.values()):
            out.append("  WARNING: Ombi reported no approved requests.")
    largest = sorted(removed, key=lambda i: (-i["episodes"], i["name"]))[:LARGEST_LIMIT]
    out += ["", f"{len(largest)} largest titles that would go (by episode count):"]
    out += [f"  {_label(i)} <- {', '.join(RULE_LABELS[r] for r in i['reasons'])}" for i in largest]
    named = sorted((i for i in removed if "name" in i["reasons"]), key=lambda i: i["name"].lower())
    out += ["", f"Every title matched by a name pattern ({len(named)}):"]
    out += [f"  {_label(i)} <- pattern '{i['pattern']}'" for i in named]
    kept = sorted(protected, key=lambda i: (-i["episodes"], i["name"]))
    out += ["", "Kept although a rule matched, by reason: " + (", ".join(
        f"{label} {n}" for key, label in KEPT_LABELS.items() if (n := sum(i["kept_by"] == key for i in kept))) or "none")]
    rated = [i for i in kept if i["kept_by"] == "rated"]
    kept = [i for i in kept if i["kept_by"] != "rated"]
    if rated:
        rated.sort(key=lambda i: -float(i["rating"]))
        out += ["", f"Kept for a high rating ({len(rated)}; top {min(len(rated), LARGEST_LIMIT)} shown, all are in preview.csv):"]
        out += [f"  {_label(i)} <- rated {i['rating']}" for i in rated[:LARGEST_LIMIT]]
    out += ["", f"Kept although a rule matched ({len(kept)}):"]
    out += [f"  {_label(i)} <- {KEPT_LABELS[i['kept_by']]}"
            for i in kept]
    return out


def _cell(value):
    """Stop a spreadsheet treating a provider title as a formula."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _report_dir(settings, data_dir, logger):
    folder = str(settings.get("report_dir") or "").strip()
    try:
        if not folder:
            folder = os.path.join(os.path.dirname(_roots(settings)["movie"]), "vod-prunarr-reports")
        if not os.path.isabs(folder):
            raise PrunarrError("Report folder must be an absolute path")
        os.makedirs(folder, exist_ok=True)
        return folder
    except (PrunarrError, OSError) as exc:
        logger.warning("Saving reports in the plugin data folder instead: %s", exc)
        return data_dir


def _write_reports(folder, report, removed, protected):
    text_file = os.path.join(folder, "preview_report.txt")
    with open(text_file, "w", encoding="utf-8") as fh:
        fh.write("\n".join(report) + "\n")
    csv_file = os.path.join(folder, "preview.csv")
    decision = {None: "remove", **{k: f"keep: {v}" for k, v in KEPT_LABELS.items()}}
    with open(csv_file, "w", encoding="utf-8-sig", newline="") as fh:
        out = csv.writer(fh)
        out.writerow(["decision", "type", "title", "year", "episodes", "rating", "genre", "rules"])
        for item in sorted(removed + protected, key=lambda i: (bool(i["kept_by"]), i["kind"], -i["episodes"])):
            out.writerow([decision[item["kept_by"]], item["kind"], _cell(item["name"]), item["year"] or "",
                          item["episodes"] or "", _cell(item["rating"]), _cell(item["genre"]),
                          ", ".join(RULE_LABELS[r] for r in item["reasons"])])
    return csv_file


def _write_categories(folder, rules, inventory):
    """Every category with its title count, so category rules can be written from real names."""
    with open(os.path.join(folder, "categories.csv"), "w", encoding="utf-8-sig", newline="") as fh:
        out = csv.writer(fh)
        out.writerow(["type", "category", "titles", "matched by your category rule"])
        for (kind, name), count in sorted(inventory["categories"].items(), key=lambda kv: (kv[0][0], -kv[1])):
            hit = _matching_line(rules.categories[kind], [name])
            out.writerow([kind, _cell(name), count, "yes" if hit else ""])


# ---------------------------------------------------------------- notifications

def _notify(settings, logger, title, lines, severity="info", scheduled=False):
    """Hand a run summary to the Newsflasharr plugin. Never affects the run."""
    mode = settings.get("notify_mode") or "off"
    if mode == "off" or (mode == "scheduled" and not scheduled):
        return
    sent = notify_client.notify("vod_prunarr", title, event="run_summary", body="\n".join(lines),
                                severity=severity, base_dir=NOTIFY_DIR)
    if not sent:
        logger.warning("Could not queue the notification for Newsflasharr.")
    elif not notify_client.notifier_alive(NOTIFY_DIR):
        logger.warning("Notification queued, but Newsflasharr does not look like it is running.")


# ---------------------------------------------------------------- stubs

def _check_root(path, label):
    if not path:
        return None
    if not os.path.isabs(path):
        raise PrunarrError(f"{label} must be an absolute path: {path!r}")
    real = os.path.realpath(path)
    if len([p for p in real.split(os.sep) if p]) < 2:
        raise PrunarrError(f"{label} is too close to the filesystem root: {real}")
    if not os.path.isdir(real):
        raise PrunarrError(f"{label} does not exist: {path}")
    return real


def _inside(path, root):
    """True only if path, with every symlink resolved, is strictly below root."""
    real = os.path.realpath(path)
    return real != root and os.path.commonpath((root, real)) == root


def _roots(settings):
    """Stub roots, taken from the settings or else from vod2mlib's settings."""
    movies = str(settings.get("movies_root") or "").strip()
    series = str(settings.get("series_root") or "").strip()
    if not (movies and series):
        try:
            from apps.plugins.models import PluginConfig
            other = PluginConfig.objects.filter(key="vod2mlib").first()
            other = (other.settings or {}) if other else {}
            movies = movies or str(other.get("root_folder") or "").strip()
            series = series or str(other.get("series_root_folder") or "").strip()
        except ImportError:
            pass
    if not (movies and series):
        raise PrunarrError("Set both Movies root and Series root (vod2mlib's settings do not supply them).")
    return {"movie": _check_root(movies, "Movies root"), "series": _check_root(series, "Series root")}


def _title_dir(strm_path, root):
    folder = os.path.dirname(strm_path)
    if folder != root and SEASON_DIR_RE.match(os.path.basename(folder)):
        folder = os.path.dirname(folder)
    return folder


def _walk(root, logger):
    for current, dirs, files in os.walk(root, followlinks=False):
        for name in list(dirs):
            path = os.path.join(current, name)
            if os.path.islink(path):
                logger.warning("Refusing to follow symlink: %s", path)
                dirs.remove(name)
        yield current, dirs, files


def _stub_uuid(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            match = STUB_UUID_RE.search(fh.read(2048))
    except OSError:
        return None
    return match.group(1).lower() if match else None


# vod2mlib's folder-name cleanup, repeated here so a title's folder can be found by name.
_V2_PREFIX_RE = re.compile(r"^(?:[A-Z]{2,3}\s+-\s*|[A-Z]{2,3}\s*\|\s*|EN\s+|[%s]+\s*[A-Za-z]{2,8}\s*[%s]+\s*)" % (_BULLETS, _BULLETS))
_V2_QUALITY_RE = re.compile(
    r"\b(4K|UHD|FHD|HD|SD|HDR(?:10\+?)?|HEVC|H\.?26[45]|x26[45]|1080p|720p|2160p|480p|BluRay|BDRip|"
    r"DVDRip|WEB-?DL|HDTV|REMUX)\b", re.IGNORECASE)
_TMDB_TAG_RE = re.compile(r"\s*(?:\{tmdb-(\d+)\}|\[tmdbid-(\d+)\])", re.IGNORECASE)


def _sanitize(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name or "")
    return re.sub(r"\s+", " ", name).strip()[:200].rstrip(". ")


def _name_keys(name):
    """Loose comparison keys: no case or punctuation, with and without a trailing bare year.

    Both, because "2049" in "Blade Runner 2049" is part of the title. Loose only means a
    few more files get read; the ID inside each file decides what moves.
    """
    base = re.sub(r"\s*\(\d{4}\)\s*$", "", name or "").strip() or name or ""
    bare = re.sub(r"\s*[-–—_:.,]?\s*\b(19|20)\d\d\s*$", "", base).strip() or base
    return {jellyfin.normalize(base), jellyfin.normalize(bare)} - {""}


def _title_keys(item):
    name = item.get("name") or ""
    title = _V2_PREFIX_RE.sub("", name).strip()
    year = re.search(r"\((\d{4})\)", title)
    if year:
        title = title[:year.start()]
    title = re.sub(r"\s+", " ", _V2_QUALITY_RE.sub("", title)).strip().rstrip(" -_.,;:").strip()
    return set().union(*(_name_keys(_sanitize(t)) for t in (title, _clean_name(name), name) if t), set())


def _subfolders(path, logger):
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.is_symlink():
                    logger.warning("Refusing to follow symlink: %s", entry.path)
                elif entry.is_dir(follow_symlinks=False):
                    yield entry.name, entry.path
    except OSError as exc:
        logger.warning("Cannot list %s: %s", path, exc)


def _candidate_folders(root, kind, items, logger, tick=lambda n: None):
    """Title folders whose name fits a title being removed. Lists folders only, opens no files.

    Returns (folders, items with no matching folder).
    """
    from apps.vod.models import VODCategory

    wanted, by_tmdb = {}, {}
    for number, item in enumerate(items):
        for key in _title_keys(item):
            wanted.setdefault(key, []).append(number)
        if item.get("tmdb_id"):
            by_tmdb.setdefault(str(item["tmdb_id"]).strip(), []).append(number)
    # With "nest by category", title folders sit one level down.
    categories = {_sanitize(n) for n in VODCategory.objects.filter(category_type=kind)
                  .values_list("name", flat=True)} | {"Unassigned"}

    found, matched, listed = [], set(), 0

    def look(parent, nested):
        nonlocal listed
        for name, path in _subfolders(parent, logger):
            listed += 1
            tick(listed)
            tag = _TMDB_TAG_RE.search(name)
            hits = [n for key in _name_keys(_TMDB_TAG_RE.sub("", name)) for n in wanted.get(key, [])]
            if tag:
                hits = hits + by_tmdb.get(tag.group(1) or tag.group(2), [])
            if hits:
                found.append(path)
                matched.update(hits)
            if not nested and name in categories:
                look(path, True)

    look(root, False)
    return found, [item for number, item in enumerate(items) if number not in matched]


def _plan_stubs(root, doomed, live, logger, folders_to_read=None, tick=lambda done, total: None):
    """Decide which folders and files under root belong to removed titles.

    doomed: UUIDs being removed. live: UUIDs of everything that stays.
    """
    if not doomed:
        return [], []
    paths = []
    for top in ([root] if folders_to_read is None else folders_to_read):
        if top != root and not _inside(top, root):
            logger.warning("Refusing folder outside the stub root: %s", top)
            continue
        for current, _dirs, files in _walk(top, logger):
            for name in files:
                if not name.lower().endswith(".strm"):
                    continue
                path = os.path.join(current, name)
                # Real folders only (symlinked ones are not walked), so a real file is inside the
                # root. Each path is checked again, fully resolved, before it is moved.
                if os.path.islink(path):
                    logger.warning("Refusing symlinked path: %s", path)
                    continue
                paths.append(path)
            tick(len(paths), None)
    paths = list(dict.fromkeys(paths))
    logger.info("Reading %d stub files under %s...", len(paths), root)
    folders = {}
    pool = ThreadPoolExecutor(STUB_READERS)
    try:
        for number, (path, uuid) in enumerate(zip(paths, pool.map(_stub_uuid, paths)), 1):
            entry = folders.setdefault(_title_dir(path, root), {"mine": [], "foreign": 0})
            if uuid in doomed:
                entry["mine"].append(path)
            elif uuid is None or uuid in live:
                entry["foreign"] += 1
            # else: a dead link to a row that no longer exists
            tick(number, len(paths))
    finally:
        pool.shutdown(wait=True, cancel_futures=True)  # so Stop does not wait for the rest

    whole, single = [], []
    for folder, entry in folders.items():
        if not entry["mine"]:
            continue
        movable = folder != root and _inside(folder, root) and not entry["foreign"]
        if movable:
            for _current, _dirs, files in _walk(folder, logger):
                if any(f.lower().endswith(VIDEO_EXTS) for f in files):
                    logger.warning("Folder holds a video file, moving only our stubs: %s", folder)
                    movable = False
                    break
        if movable:
            whole.append(folder)
            continue
        for strm in entry["mine"]:
            single.append(strm)
            nfo = strm[:-len(".strm")] + ".nfo"
            if os.path.isfile(nfo) and not os.path.islink(nfo):
                single.append(nfo)
    # A folder nested inside another candidate is only moved by itself.
    whole = [f for f in whole if not any(o != f and f.startswith(o + os.sep) for o in folders)]
    return whole, single


def _trash_base(settings, root, roots):
    custom = str(settings.get("trash_dir") or "").strip()
    base = custom or os.path.join(os.path.dirname(root), ".vod-prunarr-trash")
    if not os.path.isabs(base):
        raise PrunarrError(f"Trash folder must be an absolute path: {base!r}")
    real = os.path.realpath(base)
    for stub_root in roots.values():
        if os.path.commonpath((stub_root, real)) == stub_root:
            raise PrunarrError(f"Trash folder must be outside the stub roots: {base}")
    return real


def _retire(path, root, kind, trash, stamp, logger):
    """Move a stub file or folder to the trash, or delete it if trash is None."""
    if os.path.islink(path) or not _inside(path, root):
        logger.warning("Refusing path outside the stub root: %s", path)
        return False
    if trash:
        dest = os.path.join(trash, stamp, kind, os.path.relpath(path, root))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.exists(dest):
            dest += f".{time.time_ns()}"
        shutil.move(path, dest)
    elif os.path.isdir(path):
        shutil.rmtree(path)
    else:
        os.remove(path)
    return True


def _purge_trash(trash, days, logger):
    if not os.path.isdir(trash):
        return
    cutoff = time.time() - days * 86400
    for name in os.listdir(trash):
        path = os.path.join(trash, name)
        if not TRASH_STAMP_RE.match(name) or os.path.islink(path) or not os.path.isdir(path):
            continue
        if datetime.strptime(name, "%Y%m%d-%H%M%S").timestamp() < cutoff:
            logger.info("Purging trash older than %d days: %s", days, path)
            shutil.rmtree(path)


def _uuid_sets(removed):
    """(UUIDs being removed, UUIDs that stay) across movies and episodes."""
    from apps.vod.models import Episode, Movie

    doomed = {i["uuid"].lower() for i in removed if i["kind"] == "movie"}
    live = {str(u).lower() for u in Movie.objects.values_list("uuid", flat=True).iterator()} - doomed
    gone_series = {i["id"] for i in removed if i["kind"] == "series"}
    for uuid, series_id in Episode.objects.values_list("uuid", "series_id").iterator():
        (doomed if series_id in gone_series else live).add(str(uuid).lower())
    return doomed, live


def _retired_path(data_dir):
    return os.path.join(data_dir, "retired.json")


def _load_retired(data_dir):
    """Titles removed by earlier runs, with the IDs written in their stubs.

    Their rows are gone, so this is the only way to recognize stubs left behind.
    """
    try:
        with open(_retired_path(data_dir), encoding="utf-8") as fh:
            entries = json.load(fh)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise PrunarrError(f"Cannot read {_retired_path(data_dir)}: {exc}. Nothing was changed.")
    cutoff = time.time() - RETIRED_DAYS * 86400
    return [e for e in entries if e["time"] >= cutoff]


def _title_ids(item):
    return set(_identities(item["kind"], dict(item, language="")))


def _remember_retired(data_dir, earlier, removed):
    from apps.vod.models import Episode

    episodes = {}
    gone = {i["id"] for i in removed if i["kind"] == "series"}
    for uuid, series_id in Episode.objects.values_list("uuid", "series_id").iterator():
        if series_id in gone:
            episodes.setdefault(series_id, []).append(str(uuid).lower())
    # One entry per title: a refresh can bring the same one back every day under a new ID.
    entries = {}
    now = int(time.time())
    for item in list(earlier) + removed:
        key = (item["kind"], item["name"], item["year"], item["tmdb_id"])
        if "uuids" in item:
            uuids, when = item["uuids"], item["time"]
        else:
            uuids, when = [item["uuid"].lower()] if item["kind"] == "movie" else episodes.get(item["id"], []), now
        old = entries.get(key, {}).get("uuids", [])
        merged = list(dict.fromkeys(old + uuids))[-max(5, 3 * len(uuids), len(old)):]
        entries[key] = {"time": when, "kind": item["kind"], "name": item["name"], "year": item["year"],
                        "tmdb_id": item["tmdb_id"], "uuids": merged}
    path = _retired_path(data_dir)
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(list(entries.values()), fh)
    os.replace(path + ".tmp", path)


def _stub_report(settings, removed, logger, progress, data_dir):
    out = ["", "Stub folders (matched by name; Apply opens them to confirm before moving anything):"]
    try:
        for kind, root in _roots(settings).items():
            items = [i for i in removed if i["kind"] == kind]
            progress.phase(60 if kind == "movie" else 78, 78 if kind == "movie" else 95,
                           f"Listing {kind} folders")
            found, missing = _candidate_folders(root, kind, items, logger, progress.step)
            out.append(f"  {root}: {len(found)} folders match; {len(missing)} of {len(items)} titles have no "
                       "folder (not generated yet, or named differently)")
        earlier = len(_load_retired(data_dir))
        if earlier:
            out.append(f"  Apply will also clear any stubs left over from {earlier} earlier removals")
    except Stopped:
        raise
    except (PrunarrError, OSError) as exc:
        out.append(f"  COULD NOT CHECK: {exc}")
    return out


# ---------------------------------------------------------------- apply

def _remove(settings, data_dir, state, removed, logger, progress):
    roots = _roots(settings)
    days = int(_number(settings.get("trash_retention_days", 14), "trash_retention_days"))
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    trash = {k: _trash_base(settings, r, roots) if days > 0 else None for k, r in roots.items()}

    # Fail before anything changes if the trash cannot be written.
    for base in set(filter(None, trash.values())):
        try:
            os.makedirs(os.path.join(base, stamp), exist_ok=True)
        except OSError as exc:
            raise PrunarrError(f"Cannot write the trash folder {base}: {exc}. Nothing was changed.")

    doomed, live = _uuid_sets(removed)
    earlier = _load_retired(data_dir)
    # Never treat the ID of a title that is in the catalog now as a leftover.
    doomed |= {u for entry in earlier for u in entry["uuids"]} - live
    targets = removed + earlier
    if removed:
        _remember_retired(data_dir, list(earlier), removed)

    # Written before anything changes, so there is always a record.
    runs = os.path.join(data_dir, "runs")
    os.makedirs(runs, exist_ok=True)
    manifest = os.path.join(runs, f"removed-{stamp}.json")
    with open(manifest, "w", encoding="utf-8") if removed else open(os.devnull, "w") as fh:
        json.dump([{k: i[k] for k in ("kind", "name", "year", "tmdb_id", "imdb_id", "stored_episodes", "reasons")}
                   for i in removed], fh, indent=1)

    memory = state.setdefault("episode_memory", {})
    for item in removed:
        if item["kind"] == "series" and item["episodes"]:
            for key in _identities("series", item):
                memory[key] = max(memory.get(key, 0), item["episodes"])
    _save_state(data_dir, state)

    stats = {"folders": 0, "files": 0, "errors": 0, "stopped": None}
    done = {"movie": 0, "series": 0}

    try:
        _remove_steps(settings, roots, trash, stamp, removed, targets, doomed, live, stats, done, logger, progress)
    except Stopped as exc:
        stats["stopped"] = str(exc)

    for base in set(filter(None, trash.values())):
        with contextlib.suppress(OSError):
            os.rmdir(os.path.join(base, stamp))  # only succeeds if nothing was moved
        if not stats["stopped"] and not stats["errors"]:
            _purge_trash(base, days, logger)
    return done, stats, manifest


def _remove_steps(settings, roots, trash, stamp, removed, targets, doomed, live, stats, done, logger, progress):
    """Every step is safe to stop between items: a later run picks up what is left."""
    from apps.vod.models import Movie, Series
    from django.db import transaction

    movie_ids = [i["id"] for i in removed if i["kind"] == "movie"]
    series_ids = [i["id"] for i in removed if i["kind"] == "series"]
    # Stubs first: if the database step then fails, vod2mlib simply rewrites them.
    scanned = set()
    for kind, root in roots.items():
        if root in scanned:
            continue
        scanned.add(root)
        low = 30 if kind == "movie" else 55
        candidates = None
        if (settings.get("stub_search") or "fast") != "full":
            progress.phase(low, low + 3, f"Listing {kind} folders")
            items = [i for i in targets if i["kind"] == kind or len(roots) != len(set(roots.values()))]
            candidates, missing = _candidate_folders(root, kind, items, logger, progress.step)
            missing = [i for i in missing if "id" in i]  # not the ones from earlier runs
            if missing:
                logger.info("%d %s titles have no folder under %s, for example: %s", len(missing), kind,
                            root, "; ".join(_label(i) for i in missing[:20]))
        progress.phase(low + 3, low + 20, f"Reading {kind} stub files")
        whole, single = _plan_stubs(root, doomed, live, logger, candidates, progress.step)
        logger.info("%s: %d folders and %d individual files to retire", root, len(whole), len(single))
        progress.phase(low + 20, low + 25, f"Moving {kind} stubs", len(whole) + len(single))
        moved = 0
        for paths, stat in ((whole, "folders"), (single, "files")):
            for path in paths:
                moved += 1
                progress.step(moved)
                try:
                    if _retire(path, root, kind, trash[kind], stamp, logger):
                        stats[stat] += 1
                        logger.info("Stub %s: %s", "moved to trash" if trash[kind] else "deleted", path)
                except OSError as exc:
                    stats["errors"] += 1
                    logger.error("Could not retire %s: %s", path, exc)

    if stats["errors"]:
        # Keep the rows so their stubs can still be recognized on the next run.
        logger.error("Some stubs could not be retired; no titles were removed from the database.")
        return
    progress.phase(80, 99, "Removing titles from the catalog", len(movie_ids) + len(series_ids))
    deleted = 0
    for kind, model, ids, size in (("movie", Movie, movie_ids, 500), ("series", Series, series_ids, 50)):
        by_id = {i["id"]: i for i in removed if i["kind"] == kind}
        for start in range(0, len(ids), size):
            chunk = ids[start:start + size]
            try:
                with transaction.atomic():
                    model.objects.filter(id__in=chunk).delete()
            except Exception as exc:  # e.g. a concurrent M3U refresh
                stats["errors"] += len(chunk)
                logger.error("Database delete failed for %d %s titles: %s", len(chunk), kind, exc)
                continue
            for row_id in chunk:
                logger.info("Removed %s", _label(by_id[row_id]))
            done[kind] += len(chunk)
            deleted += len(chunk)
            progress.step(deleted)


# ---------------------------------------------------------------- monitoring

def _stop_path(data_dir):
    return os.path.join(data_dir, "stop")


def _cutoff_time(settings, now=None, refresh=False):
    """When a scheduled run starting now must stop, or None if there is no cutoff."""
    text = str(settings.get("schedule_cutoff") or "").strip()
    if not text:
        return None
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", text)
    if not match:
        raise PrunarrError(f"Cutoff must be a 24-hour time such as 00:55, got {text!r}.")
    from zoneinfo import ZoneInfo
    try:
        zone = ZoneInfo(str(settings.get("schedule_timezone") or "").strip() or "America/New_York")
    except Exception:
        raise PrunarrError("Unknown schedule timezone.")
    now = now or datetime.now(zone)
    cutoff = now.replace(hour=int(match[1]), minute=int(match[2]), second=0, microsecond=0)
    if cutoff <= now:
        cutoff += timedelta(days=1)
    if refresh:
        # Refreshes come at any hour. Only the hours just after the cutoff belong to vod2mlib.
        if cutoff.timestamp() - now.timestamp() > (24 - AFTER_CUTOFF_HOURS) * 3600:
            raise Stopped(f"Skipped: within {AFTER_CUTOFF_HOURS} hours after the {text} cutoff, when vod2mlib may be running.")
        return cutoff.timestamp()
    if cutoff.timestamp() - now.timestamp() > 12 * 3600:
        raise Stopped(f"Scheduled run skipped: it started after the {text} cutoff.")
    return cutoff.timestamp()


@contextlib.contextmanager
def _tracked(settings, data_dir, logger, action, report, scheduled=False):
    """Hold the run lock and keep progress, timings and a log file for this run."""
    with _run_lock(data_dir):
        log_file = os.path.join(_report_dir(settings, data_dir, logger), "vod_prunarr.log")
        log = monitor.TeeLogger(logger, log_file)
        stop = _stop_path(data_dir)
        with contextlib.suppress(FileNotFoundError):
            os.remove(stop)
        deadline = None

        def guard():
            if os.path.exists(stop):
                raise Stopped("Stopped by the Stop button.")
            if deadline and time.time() >= deadline:
                raise Stopped(f"Stopped at the {settings.get('schedule_cutoff')} cutoff.")

        progress = monitor.Progress(data_dir, action, report, log, guard)
        try:
            if scheduled:
                deadline = _cutoff_time(settings, refresh=scheduled == "refresh")
            yield progress
        except Stopped as exc:
            progress.finish(f"{exc} Nothing was changed.")
            raise
        except Exception as exc:
            reason = str(exc) if isinstance(exc, PrunarrError) else f"{type(exc).__name__}: {exc}"
            progress.finish(f"Failed: {reason}")
            raise


# ---------------------------------------------------------------- after a provider refresh

def _vod_loading():
    from apps.m3u.models import M3UAccount
    from core.utils import is_task_lock_held

    return any(is_task_lock_held("refresh_vod_content", pk) for pk in M3UAccount.objects.values_list("id", flat=True))


def _wait_for_vod_load(logger):
    """The refresh event comes before movies and shows are loaded, so wait for that to end."""
    start = time.monotonic()
    while not _vod_loading():
        if time.monotonic() - start > VOD_START_WAIT:
            logger.info("No movie or show load started after the refresh; checking the catalog anyway.")
            return
        time.sleep(VOD_POLL)
    logger.info("Waiting for the provider's movies and shows to finish loading...")
    start, clear = time.monotonic(), 0
    while clear < 3:  # several accounts can load one after another
        if time.monotonic() - start > VOD_FINISH_WAIT:
            raise PrunarrError("Movies and shows were still loading after 2 hours; left for the next run.")
        time.sleep(VOD_POLL)
        clear = 0 if _vod_loading() else clear + 1


# ---------------------------------------------------------------- plugin

class Plugin:
    name = "VOD Prunarr"
    version = "1.8.3"
    description = ("Remove unwanted VOD movies and series by rule, along with their .strm files, "
                   "so media servers like Jellyfin stay fast.")

    fields = [{'id': '_about',
      'label': 'About',
      'type': 'info',
      'description': '1. Set rules and Save. 2. Run Preview. 3. Turn Dry run off. 4. Run Apply within 2 '
                     'hours. 5. Apply Schedule. Removed titles come back after a provider refresh, hence '
                     'the schedule.'},
     {'id': 'sec_check', 'label': 'Check a title', 'type': 'section', 'collapsed': False},
     {'id': 'check_title',
      'label': 'Title to check',
      'type': 'string',
      'default': '',
      'help_text': 'Type part of a title, Save, then run Check a title.',
      'section': 'sec_check'},
     {'id': 'sec_series', 'label': 'TV Shows', 'type': 'section', 'collapsed': False},
     {'id': 'series_exclude_name_patterns',
      'label': 'TV: exclude name patterns',
      'type': 'text',
      'default': '',
      'help_text': 'One plain text or regex per line, case-insensitive. Add a year to pick one remake: '
                   'Dark Shadows (1966)',
      'section': 'sec_series'},
     {'id': 'series_never_prune',
      'label': 'TV: never prune',
      'type': 'text',
      'default': '',
      'help_text': 'Same matching. Overrides every TV rule.',
      'section': 'sec_series'},
     {'id': 'series_keep_min_rating',
      'label': 'TV: always keep if rated at least (0 = off)',
      'type': 'number',
      'default': 0,
      'section': 'sec_series',
      'help_text': 'Out of 10, using the rating in Dispatcharr. Overrides every rule except exclude name '
                   'patterns.'},
     {'id': 'max_episodes_per_series',
      'label': 'Max episodes per series (0 = off)',
      'type': 'number',
      'default': 0,
      'section': 'sec_series',
      'help_text': 'TV shows above this many episodes are removed.'},
     {'id': 'series_min_year',
      'label': 'TV: minimum year (0 = off)',
      'type': 'number',
      'default': 0,
      'help_text': 'Titles with no known year are kept.',
      'section': 'sec_series'},
     {'id': 'series_min_rating',
      'label': 'TV: minimum rating (0 = off)',
      'type': 'number',
      'default': 0,
      'help_text': 'Titles with no rating, or rating 0, are kept.',
      'section': 'sec_series'},
     {'id': 'series_exclude_genres',
      'label': 'TV: exclude genres',
      'type': 'text',
      'default': '',
      'help_text': 'Comma or newline separated.',
      'section': 'sec_series'},
     {'id': 'series_exclude_categories',
      'label': 'Exclude categories',
      'type': 'text',
      'default': '',
      'help_text': 'One name or regex per line, matched against provider category names. Removes shows '
                   'only if every category they are listed in matches. Preview writes categories.csv with '
                   'the names.',
      'section': 'sec_series'},
     {'id': 'series_exclude_languages',
      'label': 'Exclude languages',
      'type': 'string',
      'default': '',
      'help_text': 'Comma-separated codes, e.g. fr, de. Uses the language Dispatcharr assigned from the '
                   'category; untagged titles are kept.',
      'section': 'sec_series'},
     {'id': 'sec_movies', 'label': 'Movies', 'type': 'section', 'collapsed': False},
     {'id': 'movies_exclude_name_patterns',
      'label': 'Movies: exclude name patterns',
      'type': 'text',
      'default': '',
      'help_text': 'One plain text or regex per line, case-insensitive. Add a year to pick one remake: The '
                   'Thing (1982)',
      'section': 'sec_movies'},
     {'id': 'movies_never_prune',
      'label': 'Movies: never prune',
      'type': 'text',
      'default': '',
      'help_text': 'Same matching. Overrides every Movies rule.',
      'section': 'sec_movies'},
     {'id': 'movies_keep_min_rating',
      'label': 'Movies: always keep if rated at least (0 = off)',
      'type': 'number',
      'default': 0,
      'section': 'sec_movies',
      'help_text': 'Out of 10, using the rating in Dispatcharr. Overrides every rule except exclude name '
                   'patterns. 7 keeps most classics.'},
     {'id': 'movies_min_year',
      'label': 'Movies: minimum year (0 = off)',
      'type': 'number',
      'default': 0,
      'help_text': 'Titles with no known year are kept.',
      'section': 'sec_movies'},
     {'id': 'movies_min_rating',
      'label': 'Movies: minimum rating (0 = off)',
      'type': 'number',
      'default': 0,
      'help_text': 'Titles with no rating, or rating 0, are kept.',
      'section': 'sec_movies'},
     {'id': 'movies_exclude_genres',
      'label': 'Movies: exclude genres',
      'type': 'text',
      'default': '',
      'help_text': 'Comma or newline separated.',
      'section': 'sec_movies'},
     {'id': 'movies_exclude_categories',
      'label': 'Exclude categories',
      'type': 'text',
      'default': '',
      'help_text': 'One name or regex per line, matched against provider category names. Removes movies '
                   'only if every category they are listed in matches. Preview writes categories.csv with '
                   'the names.',
      'section': 'sec_movies'},
     {'id': 'movies_exclude_languages',
      'label': 'Exclude languages',
      'type': 'string',
      'default': '',
      'help_text': 'Comma-separated codes, e.g. fr, de. Uses the language Dispatcharr assigned from the '
                   'category; untagged titles are kept.',
      'section': 'sec_movies'},
     {'id': 'sec_jellyfin', 'label': 'Jellyfin protection', 'type': 'section', 'collapsed': True},
     {'id': 'jellyfin_protect',
      'label': 'Keep watched and favorite titles',
      'type': 'boolean',
      'default': False,
      'help_text': 'Keeps anything any Jellyfin user has played, started or favorited. If Jellyfin cannot '
                   'be read, nothing is removed.',
      'section': 'sec_jellyfin'},
     {'id': 'jellyfin_url',
      'label': 'Jellyfin URL',
      'type': 'string',
      'default': '',
      'help_text': 'As seen from Dispatcharr, e.g. http://192.168.1.10:8096',
      'section': 'sec_jellyfin'},
     {'id': 'jellyfin_api_key',
      'label': 'Jellyfin API key',
      'type': 'string',
      'default': '',
      'help_text': "Jellyfin Dashboard > API Keys. Stored in Dispatcharr's plugin settings.",
      'section': 'sec_jellyfin',
      'input_type': 'password'},
     {'id': 'sec_ombi', 'label': 'Ombi requests', 'type': 'section', 'collapsed': True},
     {'id': 'ombi_protect',
      'label': 'Keep titles approved in Ombi',
      'type': 'boolean',
      'default': False,
      'help_text': 'Approved movie and TV requests override every rule, including the exclude lists. '
                   'Pending and denied requests do not. If Ombi cannot be read, nothing is removed.',
      'section': 'sec_ombi'},
     {'id': 'ombi_url',
      'label': 'Ombi URL',
      'type': 'string',
      'default': '',
      'help_text': 'As seen from Dispatcharr, e.g. http://192.168.1.10:3579. Include the base path if you '
                   'use one.',
      'section': 'sec_ombi'},
     {'id': 'ombi_api_key',
      'label': 'Ombi API key',
      'type': 'string',
      'default': '',
      'help_text': "Ombi > Settings > Configuration > General. Stored in Dispatcharr's plugin settings.",
      'section': 'sec_ombi',
      'input_type': 'password'},
     {'id': 'sec_general', 'label': 'General', 'type': 'section', 'collapsed': False},
     {'id': 'apply_to',
      'label': 'Apply to',
      'type': 'select',
      'default': 'both',
      'options': [{'value': 'movies', 'label': 'Movies'},
                  {'value': 'series', 'label': 'Series'},
                  {'value': 'both', 'label': 'Both'}],
      'section': 'sec_general'},
     {'id': 'dry_run_default',
      'label': 'Dry run',
      'type': 'boolean',
      'default': True,
      'help_text': 'While on, Apply (manual or scheduled) only reports.',
      'section': 'sec_general'},
     {'id': 'movies_root',
      'label': 'Movies root',
      'type': 'string',
      'default': '',
      'help_text': "Blank = use vod2mlib's setting.",
      'section': 'sec_general'},
     {'id': 'series_root',
      'label': 'Series root',
      'type': 'string',
      'default': '',
      'help_text': "Blank = use vod2mlib's setting.",
      'section': 'sec_general'},
     {'id': 'trash_retention_days',
      'label': 'Keep removed stubs (days)',
      'type': 'number',
      'default': 14,
      'help_text': '0 deletes stubs immediately.',
      'section': 'sec_general'},
     {'id': 'stub_search',
      'label': 'How to find stub files',
      'type': 'select',
      'default': 'fast',
      'section': 'sec_general',
      'help_text': 'Fast opens only folders named like a title being removed. Full opens every stub file: '
                   'use it once if folders were renamed; it can take hours.',
      'options': [{'value': 'fast', 'label': 'Fast: folders matched by name'},
                  {'value': 'full', 'label': 'Full: read every stub file'}]},
     {'id': 'trash_dir',
      'label': 'Trash folder',
      'type': 'string',
      'default': '',
      'help_text': 'Blank = .vod-prunarr-trash beside each root. Keep it outside your media libraries.',
      'section': 'sec_general'},
     {'id': 'report_dir',
      'label': 'Report folder',
      'type': 'string',
      'default': '',
      'help_text': 'Blank = vod-prunarr-reports beside the Movies root.',
      'section': 'sec_general'},
     {'id': 'safety_margin_percent',
      'label': 'Safety brake for scheduled runs (%)',
      'type': 'number',
      'default': 25,
      'help_text': 'An automatic run stops if it would remove more titles you have never removed before than '
                   'this share of all titles removed so far (at least 50 are allowed). 0 = off.',
      'section': 'sec_general'},
     {'id': 'sec_notify', 'label': 'Notifications', 'type': 'section', 'collapsed': True},
     {'id': 'notify_mode',
      'label': 'Send run summaries',
      'type': 'select',
      'default': 'off',
      'help_text': 'Needs the Newsflasharr plugin, which delivers to Discord, ntfy, email and more. Covers '
                   'Apply runs, refusals and failures.',
      'section': 'sec_notify',
      'options': [{'value': 'off', 'label': 'Off'},
                  {'value': 'scheduled', 'label': 'Scheduled runs only'},
                  {'value': 'all', 'label': 'Every Apply'}]},
     {'id': 'sec_schedule', 'label': 'Schedule', 'type': 'section', 'collapsed': False},
     {'id': 'schedule_cron',
      'label': 'Schedule (cron)',
      'type': 'string',
      'default': '30 0 * * *',
      'section': 'sec_schedule'},
     {'id': 'schedule_timezone',
      'label': 'Schedule timezone',
      'type': 'string',
      'default': 'America/New_York',
      'section': 'sec_schedule'},
     {'id': 'schedule_cutoff',
      'label': 'Scheduled run cutoff',
      'type': 'string',
      'default': '00:55',
      'section': 'sec_schedule',
      'help_text': '24-hour time in the timezone above. A scheduled run stops safely at this time so it '
                   'cannot overlap vod2mlib. Blank = no cutoff.'},
     {'id': 'run_after_refresh',
      'label': 'Run after provider refresh',
      'type': 'boolean',
      'default': False,
      'section': 'sec_schedule',
      'help_text': 'Waits for movies and shows to finish loading, then removes titles the refresh brought '
                   'back. Same checks as scheduled runs. Keep the schedule as a backup.'}]

    actions = [
        {"id": "status", "label": "Progress", "button_label": "Progress",
         "description": "What is running and how long is left, or how the last run went."},
        {"id": "stop", "label": "Stop", "button_label": "Stop",
         "description": "Safely stop the run in progress. Work already done is kept."},
        {"id": "preview", "label": "Preview", "description": "Read-only report of what would be removed.",
         "async": True, "button_label": "Preview"},
        {"id": "check", "label": "Check a title", "button_label": "Check",
         "description": "Would the titles matching 'Title to check' be kept or removed, and why?"},
        {"id": "apply", "label": "Apply", "description": "Remove matching titles and retire their stubs.",
         "async": True, "button_label": "Apply", "button_color": "red",
         "confirm": {"required": True, "title": "Remove the previewed titles?",
                     "message": "Check the title count from your last Preview. With Dry run off, this removes "
                                "those titles from the VOD catalog and moves their stubs to the trash."}},
        {"id": "after_refresh", "label": "After provider refresh", "button_label": "Status",
         "events": ["m3u_refresh"],
         "description": "Runs by itself after a provider refresh, if turned on under Schedule."},
        {"id": "schedule_status", "label": "Schedule status", "button_label": "Status"},
        {"id": "apply_schedule", "label": "Apply schedule", "button_label": "Schedule"},
        {"id": "remove_schedule", "label": "Remove schedule", "button_label": "Unschedule"},
    ]

    def run(self, action, params, context):
        logger = context.get("logger") or logging.getLogger("apps.plugins.loader")
        settings = self._with_defaults(context.get("settings") or {})
        data_dir = context.get("data_dir") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "_data")
        progress = context.get("report_progress") or (lambda *a, **k: None)
        logger.info("VOD Prunarr v%s: %s", self.version, action)
        try:
            os.makedirs(data_dir, exist_ok=True)
            _copy_earlier_data(data_dir, logger)
            if action == "after_refresh":
                return self._after_refresh(settings, params or {}, data_dir, logger, progress)
            if action == "stop":
                return self._stop(data_dir, logger)
            if action == "status":
                return self._status(data_dir, logger)
            if action == "check":
                return self._check(settings, data_dir, logger)
            if action == "preview":
                return self._preview(settings, data_dir, logger, progress)
            if action == "apply":
                return self._apply(settings, data_dir, logger, progress, scheduled=False)
            if action == "apply_schedule":
                return self._apply_schedule(settings, data_dir, logger)
            if action == "remove_schedule":
                return self._remove_schedule(logger)
            if action == "schedule_status":
                return self._schedule_status(logger)
            return {"status": "error", "message": f"Unknown action: {action}"}
        except PrunarrError as exc:
            logger.error("%s", exc)
            return {"status": "error", "message": str(exc)}

    def _with_defaults(self, settings):
        merged = {f["id"]: f["default"] for f in self.fields if "default" in f}
        merged.update(settings)
        return merged

    def _preview(self, settings, data_dir, logger, progress):
        with _tracked(settings, data_dir, logger, "preview", progress) as progress:
            logger = progress.log
            rules = Rules(settings)
            state = _load_state(data_dir)
            watched = None
            if settings.get("jellyfin_protect"):
                progress.phase(1, 9, "Reading Jellyfin")
                watched = _watched(settings, state, logger, progress)
            if settings.get("ombi_protect"):
                progress.phase(9, 10, "Reading Ombi")
            approved = _approved(settings, state, logger)
            progress.phase(10, 55, "Checking titles against your rules")
            inventory = {"categories": Counter(), "languages": Counter()}
            removed, protected, totals, sizes = _evaluate(rules, state, logger, watched, inventory, progress, approved)
            report = _build_report(rules, removed, protected, totals, sizes, watched, inventory, approved)
            for line in report:
                logger.info("%s", line)
            # Write the lists now: checking the stub files can take a long time.
            folder = _report_dir(settings, data_dir, logger)
            report_file = _write_reports(folder, report, removed, protected)
            _write_categories(folder, rules, inventory)
            progress.phase(55, 60, f"Lists saved to {folder}")
            stubs = _stub_report(settings, removed, logger, progress, data_dir)
            for line in stubs:
                logger.info("%s", line)
            report += stubs
            _write_reports(folder, report, removed, protected)
            state["preview"] = {"time": time.time(), "boot": _boot_id(), "rules": _rules_hash(settings),
                                "uuids": [i["uuid"] for i in removed]}
            _save_state(data_dir, state)
            movies, series, episodes = _summary(removed)
            progress.finish(f"Would remove {movies} movies, {series} series, {episodes} episodes.")
            return {"status": "ok",
                    "message": f"Preview: would remove {len(removed)} titles ({movies} movies, {series} series, "
                               f"{episodes} episodes). Spreadsheet: {report_file}",
                    "titles": len(removed), "report": report}

    def _after_refresh(self, settings, params, data_dir, logger, progress):
        if not settings.get("run_after_refresh"):
            return {"status": "ok", "message": "Off. Turn on 'Run after provider refresh' under Schedule."}
        if params.get("event") != "m3u_refresh":
            return {"status": "ok", "message": "On. This runs by itself after each provider refresh."}
        if not _load_state(data_dir).get("manual_apply_rules"):
            return {"status": "ok", "message": "Skipped: run Preview and Apply by hand once first."}
        try:
            # One waiter is enough when several accounts refresh together.
            with _run_lock(data_dir, "refresh.lock", wait=0):
                progress(1, "Waiting for movies and shows to finish loading")
                _wait_for_vod_load(logger)
        except Busy:
            return {"status": "ok", "message": "Skipped: already waiting for another refresh."}
        for attempt in range(BUSY_TRIES):
            settings = self._live_settings(settings)  # may have changed while waiting
            if not settings.get("run_after_refresh"):
                return {"status": "ok", "message": "Turned off while waiting."}
            try:
                return self._apply(settings, data_dir, logger, progress, scheduled="refresh")
            except Stopped as exc:
                return {"status": "ok", "message": str(exc)}
            except Busy:
                if attempt == BUSY_TRIES - 1:
                    raise
                time.sleep(BUSY_WAIT)

    def _live_settings(self, fallback):
        from apps.plugins.models import PluginConfig
        cfg = PluginConfig.objects.filter(key=_plugin_key()).first()
        return self._with_defaults(cfg.settings or {}) if cfg else fallback

    @staticmethod
    def _running(data_dir):
        try:
            with _run_lock(data_dir, wait=0):
                return False
        except PrunarrError:
            return True

    def _stop(self, data_dir, logger):
        if not self._running(data_dir):
            return {"status": "ok", "message": "Nothing is running."}
        with open(_stop_path(data_dir), "w"):
            pass
        message = ("Stopping after the current item. If it is waiting for Jellyfin, that request has to "
                   "finish first. Use Progress to see the outcome.")
        logger.info("%s", message)
        return {"status": "ok", "message": message}

    def _status(self, data_dir, logger):
        """What is running now and how far along, or how the last run went."""
        running = self._running(data_dir)
        message = monitor.status_text(data_dir, running)
        logger.info("%s", message)
        return {"status": "ok", "message": message, "running": running}

    def _check(self, settings, data_dir, logger):
        """Say what would happen to titles containing the typed text. Changes nothing."""
        from apps.vod.models import Movie, Series

        query = str(settings.get("check_title") or "").strip()
        if len(query) < 2:
            raise PrunarrError("Type at least 2 characters in 'Title to check', Save, then run Check.")
        rules, state = Rules(settings), _load_state(data_dir)
        watched = None
        if settings.get("jellyfin_protect"):
            # Uses the list read by the last Preview, to keep this quick.
            watched = {k: set(v) for k, v in (state.get("watched") or {}).items()}
        approved = {k: set(v) for k, v in (state.get("approved") or {}).items()} if settings.get("ombi_protect") else None
        counts, lines, total = _episode_counts(), [], 0
        for kind, model in (("series", Series), ("movie", Movie)):
            matches = model.objects.filter(name__icontains=query).order_by("name")
            total += matches.count()
            shown = list(matches.values(*FIELDS)[:CHECK_LIMIT])
            categories = _category_map(kind, [r["id"] for r in shown])
            for row in shown:
                episodes = _size(kind, row, counts, state.get("episode_memory", {}))
                reasons, _pattern, keep = rules.match(
                    kind, row["name"], row["year"], row["rating"], row["genre"], episodes,
                    categories.get(row["id"], ()), row.get("language"))
                why = ", ".join(RULE_LABELS[r] for r in reasons)
                if kind not in rules.kinds:
                    verdict = "KEEP (Apply to excludes this type)"
                elif not reasons:
                    verdict = "KEEP (no rule matches)"
                elif keep:
                    verdict = f"KEEP (Never prune; otherwise {why})"
                elif _is_watched(watched, kind, row):
                    verdict = f"KEEP (watched; otherwise {why})"
                elif _is_approved(approved, kind, row):
                    verdict = f"KEEP (approved in Ombi; otherwise {why})"
                elif "name" not in reasons and rules.well_rated(kind, row["rating"]):
                    verdict = f"KEEP (rated {row['rating']}; otherwise {why})"
                else:
                    verdict = f"REMOVE ({why})"
                listed = ", ".join(sorted(c for c in categories.get(row["id"], ()) if c))
                where = f" [in: {listed}]" if listed else ""
                lines.append(f"{_label(dict(row, kind=kind, episodes=episodes))}{where}: {verdict}")
        for line in lines:
            logger.info("%s", line)
        note = " Watch history not read yet; run Preview first." if (
            settings.get("jellyfin_protect") and "watched" not in state) else ""
        if settings.get("ombi_protect") and "approved" not in state:
            note += " Ombi requests not read yet; run Preview first."
        more = f" (showing {CHECK_LIMIT} per type)" if total > len(lines) else ""
        message = f"{total} titles contain '{query}'{more}.{note} " + " | ".join(lines)
        return {"status": "ok", "message": message, "results": lines}

    def _apply(self, settings, data_dir, logger, progress, scheduled):
        """Run Apply and report the outcome to Newsflasharr, including refusals and failures."""
        removed = []
        try:
            result = self._apply_run(settings, data_dir, logger, progress, scheduled, removed)
        except Busy:
            raise
        except Exception as exc:
            reason = str(exc) if isinstance(exc, PrunarrError) else f"{type(exc).__name__}; see the Dispatcharr log"
            _notify(settings, logger, "VOD Prunarr did not run", [reason], "warning", scheduled)
            raise
        titles = [_label(i) for i in removed[:NOTIFY_TITLES]]
        if len(removed) > NOTIFY_TITLES:
            titles.append(f"... and {len(removed) - NOTIFY_TITLES} more")
        # A nightly run with nothing to remove is not worth a message.
        if removed or result["status"] != "ok":
            _notify(settings, logger, "VOD Prunarr run summary", [result["message"]] + titles,
                    "info" if result["status"] == "ok" else "warning", scheduled)
        return result

    def _apply_run(self, settings, data_dir, logger, progress, scheduled, found):
        with _tracked(settings, data_dir, logger, "apply", progress, scheduled) as progress:
            logger = progress.log
            rules = Rules(settings)
            state = _load_state(data_dir)
            digest = _rules_hash(settings)
            preview = state.get("preview")
            if scheduled:
                if state.get("manual_apply_rules") != digest:
                    raise PrunarrError("Scheduled run skipped: run Preview and Apply by hand once "
                                       "with the current rules first.")
            elif (not preview or preview.get("rules") != digest or preview.get("boot") != _boot_id()
                    or time.time() - preview.get("time", 0) > PREVIEW_VALID_SECONDS):
                raise PrunarrError("Apply refused: run Preview first (same rules, within the last 2 hours, "
                                   "no container restart since).")

            watched = None
            if settings.get("jellyfin_protect"):
                progress.phase(1, 9, "Reading Jellyfin")
                watched = _watched(settings, state, logger, progress)
            if settings.get("ombi_protect"):
                progress.phase(9, 10, "Reading Ombi")
            approved = _approved(settings, state, logger)
            progress.phase(10, 30, "Checking titles against your rules")
            removed = _evaluate(rules, state, logger, watched, progress=progress, approved=approved)[0]
            found.extend(removed)
            movies, series, episodes = _summary(removed)
            counts = f"{len(removed)} titles ({movies} movies, {series} series, {episodes} episodes)"
            if not scheduled and not set(i["uuid"] for i in removed) <= set(preview["uuids"]):
                raise PrunarrError(f"Apply refused: the catalog changed since Preview and {counts} now match, "
                                   "including titles you have not seen. Run Preview again.")
            if scheduled:
                # Titles removed before are expected back after a refresh, so only new ones count.
                earlier = _load_retired(data_dir)
                known = {key for entry in earlier for key in _title_ids(entry)}
                new = sum(not (_title_ids(i) & known) for i in removed)
                percent = _number(settings.get("safety_margin_percent", 25), "safety_margin_percent")
                limit = max(BRAKE_FLOOR, int(len(earlier) * percent / 100))
                logger.info("%d titles to remove, %d of them never removed before (limit %d)", len(removed), new, limit)
                if percent > 0 and new > limit:
                    raise PrunarrError(
                        f"Safety brake: this run would remove {counts}, and {new} of them have never been removed "
                        f"before (limit {limit}). Run Preview and Apply by hand.")
            if settings.get("dry_run_default", True):
                for item in removed:
                    logger.info("DRY RUN, would remove %s", _label(item))
                progress.finish(f"Dry run: would remove {counts}.")
                return {"status": "ok", "message": f"Dry run: would remove {counts}. Nothing changed."}

            if not scheduled:
                state.pop("preview", None)  # one preview, one apply
            if removed or _load_retired(data_dir):
                done, stats, manifest = _remove(settings, data_dir, state, removed, logger, progress)
            else:
                done, stats, manifest = {"movie": 0, "series": 0}, {"folders": 0, "files": 0, "errors": 0, "stopped": None}, None
            if not scheduled and not stats["errors"] and not stats["stopped"]:
                state["manual_apply_rules"] = digest
            _save_state(data_dir, state)
            message = (f"Removed {done['movie']} movies and {done['series']} series; retired "
                       f"{stats['folders']} stub folders and {stats['files']} files; {stats['errors']} errors.")
            if stats["stopped"]:
                message = f"{stats['stopped']} Before that: {message} " + (
                    "The next scheduled run continues." if scheduled else "Run Preview and Apply again to continue.")
            progress.finish(message)
            return {"status": "partial" if stats["errors"] or stats["stopped"] else "ok",
                    "message": message, "manifest": manifest if removed else None}

    # -------------------------------------------------------- schedule

    def _apply_schedule(self, settings, data_dir, logger):
        from django_celery_beat.models import CrontabSchedule, PeriodicTask

        cron = str(settings.get("schedule_cron") or "30 0 * * *").split()
        if len(cron) != 5:
            raise PrunarrError("Schedule must have 5 cron fields: minute hour day month weekday.")
        tz = str(settings.get("schedule_timezone") or "").strip() or "America/New_York"
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(tz)
        except Exception:
            raise PrunarrError(f"Unknown timezone {tz!r}. Use an IANA name such as America/New_York.")
        with contextlib.suppress(Stopped):
            _cutoff_time(settings)  # rejects a badly typed time
        schedule, _ = CrontabSchedule.objects.get_or_create(
            minute=cron[0], hour=cron[1], day_of_month=cron[2], month_of_year=cron[3],
            day_of_week=cron[4], timezone=tz)
        _task, created = PeriodicTask.objects.update_or_create(
            name=SCHEDULE_TASK_NAME,
            defaults={"crontab": schedule, "task": SCHEDULED_TASK_CELERY_NAME, "queue": "dvr",
                      "kwargs": json.dumps({"data_dir": data_dir}), "enabled": True,
                      "description": f"Scheduled prune for {self.name} v{self.version}"})
        message = f"{'Created' if created else 'Updated'} schedule '{' '.join(cron)}' ({tz})."
        if cron[0].isdigit() and cron[1].isdigit():
            start = datetime.now(ZoneInfo(tz)).replace(hour=int(cron[1]), minute=int(cron[0]), second=0)
            try:
                _cutoff_time(settings, start)
            except Stopped:
                message += (f" WARNING: runs will be skipped, because this start time is after the "
                            f"{settings.get('schedule_cutoff')} cutoff. Change the cutoff or leave it blank.")
        if settings.get("dry_run_default", True):
            message += " Dry run is on, so scheduled runs only report."
        elif _load_state(data_dir).get("manual_apply_rules") != _rules_hash(settings):
            message += " Scheduled runs are skipped until you run Apply by hand with these rules."
        logger.info("%s", message)
        return {"status": "ok", "message": message}

    def _remove_schedule(self, logger):
        from django_celery_beat.models import PeriodicTask
        deleted, _ = PeriodicTask.objects.filter(name=SCHEDULE_TASK_NAME).delete()
        logger.info("Removed %d scheduled task(s)", deleted)
        return {"status": "ok", "message": f"Removed {deleted} scheduled task(s)."}

    def _schedule_status(self, logger):
        from django_celery_beat.models import PeriodicTask
        task = PeriodicTask.objects.filter(name=SCHEDULE_TASK_NAME).first()
        if not task:
            message = "No schedule registered."
        else:
            c = task.crontab
            message = (f"Schedule {'enabled' if task.enabled else 'disabled'}: "
                       f"'{c.minute} {c.hour} {c.day_of_month} {c.month_of_year} {c.day_of_week}' ({c.timezone}), "
                       f"last run {task.last_run_at or 'never'}, total runs {task.total_run_count}")
        logger.info("%s", message)
        return {"status": "ok", "message": message, "scheduled": bool(task)}


def _schedule_logger():
    """The dvr worker drops INFO records, so write straight to stderr (as vod2mlib does).

    The name keeps scheduled runs visible to `grep plugins.loader`.
    """
    logger = logging.getLogger("apps.plugins.loader.vod_prunarr")
    if not any(getattr(h, "_prunarr", False) for h in logger.handlers):
        handler = logging.StreamHandler(sys.__stderr__)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        handler._prunarr = True
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


def _scheduled_prune():
    from apps.plugins.models import PluginConfig
    logger = _schedule_logger()
    cfg = PluginConfig.objects.filter(key=_plugin_key()).first()
    if not cfg or not cfg.enabled:
        logger.info("Plugin is disabled; scheduled run skipped.")
        return {"status": "ok", "message": "disabled"}
    plugin = Plugin()
    data_dir = _assigned_data_dir(cfg)
    try:
        os.makedirs(data_dir, exist_ok=True)
        _copy_earlier_data(data_dir, logger)
        return plugin._apply(plugin._with_defaults(cfg.settings or {}), data_dir, logger,
                             lambda *a, **k: None, scheduled=True)
    except PrunarrError as exc:
        logger.warning("%s", exc)
        return {"status": "error", "message": str(exc)}


try:
    from celery import shared_task
except ImportError:  # outside Dispatcharr (tests)
    shared_task = None

if shared_task:
    @shared_task(name=SCHEDULED_TASK_CELERY_NAME)
    def scheduled_prune(data_dir=None):
        # Schedules store the folder that was assigned when they were made. It can be out of
        # date after a reinstall, so it is not used.
        return _scheduled_prune()
