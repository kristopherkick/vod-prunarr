"""Check the plugin and build dist/vod-prunarr.zip.

python scripts/build.py           check and build
python scripts/build.py --sync    first copy version, fields and actions from plugin.py to plugin.json
python scripts/build.py --tag v1.8.2    also require the version to match a release tag
"""
import argparse
import importlib
import json
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "vod_prunarr"
REGISTRY = ROOT / "registry" / "vod-prunarr" / "plugin.json"
REQUIRED = ("name", "version", "manifest_version", "description", "author", "license", "repo_url")
SHARED = ("name", "version", "manifest_version", "author", "license", "repo_url", "min_dispatcharr_version")


def fail(message):
    sys.exit(f"ERROR: {message}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sync", action="store_true")
    parser.add_argument("--tag")
    args = parser.parse_args()

    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))
    plugin = importlib.import_module("vod_prunarr.plugin").Plugin
    path = PLUGIN / "plugin.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))

    if args.sync:
        manifest.update(version=plugin.version, description=plugin.description,
                        fields=plugin.fields, actions=plugin.actions)
        registry.update(version=plugin.version, description=plugin.description)
        for target, data in ((path, manifest), (REGISTRY, registry)):
            target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")

    for key in REQUIRED:
        if manifest.get(key) in (None, ""):
            fail(f"plugin.json has no {key}")
    if not re.fullmatch(r"\d+\.\d+\.\d+", manifest["version"]):
        fail("version must look like 1.2.3")
    for key in ("version", "description", "fields", "actions"):
        if manifest[key] != json.loads(json.dumps(getattr(plugin, key))):
            fail(f"{key} differs between plugin.py and plugin.json. Run with --sync.")
    for key in SHARED:
        if manifest.get(key) != registry.get(key):
            fail(f"{key} differs between plugin.json and the registry plugin.json")
    if args.tag and args.tag != f"v{manifest['version']}":
        fail(f"tag {args.tag} does not match version {manifest['version']}")

    files = sorted(f for f in PLUGIN.iterdir() if f.is_file() and f.suffix in (".py", ".json", ".png"))
    files += [ROOT / name for name in ("README.md", "LICENSE", "THIRD_PARTY_NOTICES.md")]
    target = ROOT / "dist" / "vod-prunarr.zip"
    target.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for file in files:
            archive.write(file, f"vod_prunarr/{file.name}")
    print(f"Built {target.relative_to(ROOT)} (version {manifest['version']}, {len(files)} files)")


if __name__ == "__main__":
    main()
