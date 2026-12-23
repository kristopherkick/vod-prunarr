# Changelog

Versions follow [semantic versioning](https://semver.org/).

## 1.8.3

- Private data always stays in the folder Dispatcharr assigns to the plugin. Data from an install under the other
  folder name is copied there once; before, the plugin kept using the other folder.
- Scheduled runs also use the assigned folder, even if the schedule was made before a reinstall.

## 1.8.2

First public release.

- Rules for name, year, rating, genre, category, language and episode count, separate for TV and movies
- Never prune lists and a "keep if rated at least" setting
- Optional protection for titles watched in Jellyfin or approved in Ombi
- Preview with spreadsheet reports, and a Check a title action
- Nightly schedule with a cutoff time, and an optional run after each provider refresh
- Safety brake, dry run, Stop, progress reporting and a trash folder for removed `.strm` files
- Existing data is kept when moving from a ZIP install to the Dispatcharr plugin directory
