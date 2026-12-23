<p align="center">
  <img src="vod_prunarr/logo.png" width="128" alt="VOD Prunarr icon">
</p>

# VOD Prunarr

A [Dispatcharr](https://github.com/Dispatcharr/Dispatcharr) plugin that removes the VOD movies and series
you don't want, by rule, along with their `.strm` files. It keeps media servers like Jellyfin fast when a
provider's catalog is far bigger than anyone will watch.

- **Rules** for name, year, rating, genre, category, language and episode count, set separately for TV and movies
- **Keep lists** that always win, plus optional protection for titles approved in Ombi or watched in Jellyfin
- **Preview first**: see every title that would go before anything is removed
- **Automatic**: runs nightly, after each provider refresh, or both
- **Recoverable**: removed `.strm` files wait in a trash folder for 14 days

It works alongside [VOD to Media Library](https://github.com/R3XCHRIS/VOD2MLIB) (vod2mlib), which writes the
`.strm` files. VOD Prunarr cleans the catalog first, so vod2mlib never writes files for titles you removed.

> [!IMPORTANT]
> **Apply** deletes titles from Dispatcharr's VOD catalog. A provider refresh can bring them back, but
> always read the Preview first. Dry run is on until you turn it off.

## Requirements

- Dispatcharr 0.34.0 or newer (used in production on 0.35.0)
- vod2mlib, if you want `.strm` files cleaned up too
- Optional: Jellyfin, Ombi, and the Newsflasharr plugin for notifications

## Install

1. Download `vod-prunarr.zip` from the [latest release](https://github.com/kristopherkick/vod-prunarr/releases/latest).
2. In Dispatcharr, open **Plugins**, choose **Install Plugin** and upload the ZIP.
3. Enable the plugin and review the permissions it asks for.

## Quick start

1. Set your rules under **TV Shows** and **Movies**, then **Save**.
2. Run **Preview**. The report is in the run history and the report folder.
3. Add anything you want to keep to **Never prune**, save, and run Preview again.
4. Turn off **Dry run**, save, and run **Apply** within 2 hours of the Preview.
5. Run **Apply schedule**, and turn on **Run after provider refresh** if you like.

## Rules

TV Shows and Movies each have their own copy of these settings.

| Setting | Default | What it does |
|---|---|---|
| Exclude name patterns | empty | Removes matching titles. One plain text or regex per line, any case. Add a year to pick one remake: `Dark Shadows (1966)` |
| Never prune | empty | Always keeps matching titles. Overrides every rule |
| Always keep if rated at least | 0 (off) | Keeps well-rated titles. Overrides every rule except exclude name patterns |
| Max episodes per series (TV only) | 0 (off) | Removes series with more episodes than this |
| Minimum year / Minimum rating | 0 (off) | Removes titles below this. Titles with no year or rating are kept |
| Exclude genres | empty | Comma or newline separated |
| Exclude categories | empty | Removes a title only if **every** category it is listed in matches |
| Exclude languages | empty | Codes such as `fr, de`. Titles with no language are kept |

When a title matches several settings, the first of these that applies decides:

1. **Never prune**, watched in Jellyfin, or approved in Ombi: kept
2. **Exclude name patterns**: removed
3. **Always keep if rated at least**: kept
4. Any other rule: removed

## Other settings

| Setting | Default | What it does |
|---|---|---|
| Apply to | Both | Movies, series or both |
| Dry run | on | Apply only reports |
| Movies root / Series root | blank | Where the `.strm` folders are. Blank uses vod2mlib's settings |
| Keep removed stubs (days) | 14 | How long the trash is kept. 0 deletes immediately |
| How to find stub files | Fast | **Fast** opens only folders named like a removed title. **Full** opens every `.strm` file, which can take hours |
| Trash folder | blank | Blank uses `.vod-prunarr-trash` beside each root |
| Report folder | blank | Blank uses `vod-prunarr-reports` beside the Movies root |
| Safety brake (%) | 25 | Stops an automatic run that would remove too many titles you have never removed before (at least 50 are allowed). 0 turns it off |
| Send run summaries | Off | Sends Apply results through [Newsflasharr](https://github.com/PiratesIRC/Dispatcharr-Newsflasharr-Plugin) |
| Schedule (cron) and timezone | `30 0 * * *`, `America/New_York` | Set it to run before vod2mlib |
| Scheduled run cutoff | `00:55` | A scheduled run stops safely at this time, so it can't overlap vod2mlib |
| Run after provider refresh | off | Cleans up once a refresh has finished loading movies and shows |

## Actions

| Action | What it does |
|---|---|
| Progress | Shows what is running and how long is left, or how the last run went |
| Stop | Ends a run safely. Work already done is kept |
| Preview | Reports what would be removed. Changes nothing in the catalog or library |
| Check a title | Says whether a title would be kept or removed, and why |
| Apply | Removes the previewed titles and moves their files to the trash |
| After provider refresh | Shows whether the refresh trigger is on |
| Schedule status / Apply schedule / Remove schedule | Manage the nightly run |

## Safety

- **Apply** needs a Preview with the same rules from the last 2 hours, with no container restart since. If titles you haven't seen now match, it refuses.
- Automatic runs only start after you have run Apply by hand with the current rules. Changing a rule pauses them until you do that again.
- A `.strm` file is moved only if the ID inside it belongs to a removed title. Folders shared with a kept title lose only the removed files.
- Links and paths outside the movie and series folders are refused.
- If Jellyfin or Ombi protection is on and can't be read, nothing is removed.
- It never touches channels, Live TV, M3U accounts, categories or vod2mlib.

## Jellyfin and Ombi

Both are off by default.

- **Jellyfin** keeps anything any user has played, started or favorited. Create a key under Dashboard > API Keys.
- **Ombi** keeps approved or available requests. Pending and denied requests don't count.

Titles are matched by TMDB or IMDb ID, or by name.

## Reports and logs

These are written to the report folder:

- `preview.csv`: every title that would be removed or was kept, and why
- `preview_report.txt`: totals, the largest titles, and what different episode limits would remove
- `categories.csv`: your provider's category names, for writing category rules
- `vod_prunarr.log`: progress and results

For the container log, run `docker logs Dispatcharr 2>&1 | grep plugins.loader`.

## Privacy and network use

The plugin has no telemetry. It contacts only the Jellyfin and Ombi addresses you enter, only when those
options are on, and only to read. Their API keys are stored in Dispatcharr's plugin settings, where
Dispatcharr administrators can see them, and are never written to reports or logs. Run summaries are handed
to Newsflasharr only if you turn them on.

## Getting titles back

1. Add the titles to **Never prune** and save.
2. Refresh the M3U account so the provider lists them again.
3. Let vod2mlib recreate the files.

Files in the trash can also be moved back by hand, but they only play while the title still has the same ID
in Dispatcharr. A title that was removed and re-added gets a new one.

## Uninstall

1. Run **Remove schedule**.
2. Delete the plugin on the Plugins page.
3. Delete the trash and report folders if you no longer need them.

## Development

The plugin is in `vod_prunarr/` and uses only the Python standard library and what Dispatcharr provides.

```bash
python scripts/build.py            # checks the manifest and writes dist/vod-prunarr.zip
```

Settings and actions are defined in `plugin.py`. After changing them, run `python scripts/build.py --sync` to
update `plugin.json`. The tests run against checkouts of Dispatcharr and vod2mlib; see
[`tests/run_tests.py`](tests/run_tests.py).

To release, update the version in `plugin.py`, run the sync, add a changelog entry, then push a tag such as
`v1.8.3`. GitHub Actions tests it, builds the ZIP and creates the release.

## License

[MIT](LICENSE). Parts come from other MIT-licensed projects, listed in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). Not affiliated with Dispatcharr, Jellyfin or Ombi.
