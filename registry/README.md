# Dispatcharr plugin directory entry

`vod-prunarr/` is the folder to submit to [Dispatcharr/Plugins](https://github.com/Dispatcharr/Plugins).
The directory downloads the release ZIP from this repository, so publish the release first.

1. Fork Dispatcharr/Plugins and create a branch.
2. Copy `vod-prunarr/` into `plugins/`, giving `plugins/vod-prunarr/plugin.json` and `logo.png`.
3. Open a pull request against `main` titled `[vod-prunarr] Add VOD Prunarr 1.8.2`. The account that opens it must be `kristopherkick`.
4. Use the text below as the description, then fix anything the validation comment reports.

For later versions, copy the updated `plugin.json` and title it `[vod-prunarr] Bump version to X.Y.Z`.

## Pull request description

> **New plugin: VOD Prunarr**
>
> Removes unwanted VOD movies and series from Dispatcharr by rule (name, year, rating, genre, category,
> language, episode count), along with the `.strm` files VOD to Media Library made for them. It is for people
> whose provider catalog is too big for Jellyfin or a similar server.
>
> - Preview is required before Apply, dry run is on by default, and removed `.strm` files go to a trash folder.
> - It deletes only VOD movie and series rows. It doesn't touch channels, Live TV, M3U accounts or categories.
> - Capabilities: `background_tasks` (long runs and the schedule), `filesystem_write` (the `.strm`, trash and
>   report folders) and `outbound_network` (read-only calls to the user's own Jellyfin and Ombi, both off by default).
> - No telemetry.
> - Uses the `m3u_refresh` event for an optional cleanup after provider refreshes.
> - Tested on Dispatcharr 0.35.0.
>
> Source: https://github.com/kristopherkick/vod-prunarr (MIT)
