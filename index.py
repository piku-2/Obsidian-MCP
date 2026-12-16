"""Build a JSON index of the Markdown vault."""

import argparse
from collections import Counter
from datetime import UTC, datetime
import json
from pathlib import Path
import posixpath
import re
import unicodedata

from vault import Vault, VaultError, atomic_write, checked_type

HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+)$")
WIKILINK = re.compile(r"(!?)\[\[([^\[\]\r\n]+)\]\]")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})([^\r\n]*)")
INLINE_CODE = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)", re.S)
URL = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//)", re.I)
JSON_BLOCK = re.compile(r"^ {0,3}```json[ \t]*\r?\n(.*?)^ {0,3}```[ \t]*\r?$", re.M | re.S)


def visible_markdown(content):
    """Remove fenced and inline code while preserving line breaks."""
    def remove_inline_code(match):
        return re.sub(r"[^\r\n]+", "", match[0])

    visible = []
    prose = []
    fence = None
    for line in content.splitlines(keepends=True):
        marker = FENCE.match(line)
        if fence is not None:
            visible.append(re.sub(r"[^\r\n]+", "", line))
            if marker and marker[1].startswith(fence) and not marker[2].strip(" \t"):
                fence = None
        elif marker and (marker[1][0] == "~" or "`" not in marker[2]):
            visible.append(INLINE_CODE.sub(remove_inline_code, "".join(prose)))
            prose.clear()
            fence = marker[1]
            visible.append(re.sub(r"[^\r\n]+", "", line))
        else:
            prose.append(line)
    visible.append(INLINE_CODE.sub(remove_inline_code, "".join(prose)))
    return "".join(visible)


def note_key(path):
    return path[:-3] if path.lower().endswith(".md") else path


def link_key(path):
    return unicodedata.normalize("NFC", note_key(posixpath.normpath(path))).casefold()


def stale_routes(content, paths, collections):
    block = JSON_BLOCK.search(content or "")
    if not block:
        return None
    try:
        routes = json.loads(block[1])["routes"]
        if not isinstance(routes, list):
            return None
        missing = set()
        for route in routes:
            if not isinstance(route, dict):
                return None
            for field in ("sources", "prefixes"):
                entries = route.get(field, [])
                if not isinstance(entries, list) or not all(
                    isinstance(entry, str) and entry.strip() for entry in entries
                ):
                    return None
                for entry in entries:
                    exists = (note_key(entry) in paths if field == "sources"
                              else entry.rstrip("/") + "/" in collections)
                    if not exists:
                        missing.add(entry)
    except (ValueError, TypeError, KeyError, RecursionError):
        return None
    return [{"source": entry} for entry in sorted(missing)]


def scan_index(vault):
    notes = []
    links_to_check = {}
    paths = set()
    unreadable = set()
    memory = None
    collections = Counter()

    def record_error(path, _error):
        # An unreadable note can still be a valid link destination.
        try:
            if checked_type(vault.path(path)) == "file":
                paths.add(path)
                unreadable.add(path)
        except (VaultError, OSError, UnicodeError):
            pass

    for path, data, content in vault.markdown(record_error):
        paths.add(path)
        folder, separator, _ = path.partition("/")
        if separator:
            collections[folder + "/"] += 1
        if path == "MEMORY.md":
            memory = content
        visible = visible_markdown(content.removeprefix("\ufeff"))
        title = None
        headings = []
        for line in visible.splitlines():
            heading = HEADING.match(line)
            if heading and (name := heading[2].strip()):
                if heading[1] == "#" and title is None:
                    title = name
                if len(headings) < 200:
                    headings.append(name)
        links = set()
        for match in WIKILINK.finditer(visible):
            embed, target = match.groups()
            target = target.split("|", 1)[0].split("#", 1)[0].strip()
            target = target.rstrip("\\").strip()
            if target:
                links.add(target)
                if not embed and not URL.match(target):
                    links_to_check.setdefault(path, set()).add(target)
        notes.append({"path": path, "title": title or Path(path).stem,
                      "headings": headings, "links": sorted(links), "bytes": len(data)})
    for path in vault.excluded_markdown():
        paths.add(path)

    try:
        children = list(vault.root.iterdir())
    except OSError:
        children = []
    for child in children:
        try:
            if vault.path(child.name, directory=True).is_dir():
                collections.setdefault(child.name + "/", 0)
        except (VaultError, OSError, UnicodeError):
            continue

    link_paths = {link_key(path) for path in paths}
    basenames = {posixpath.basename(path) for path in link_paths}
    dangling = []
    for path, targets in sorted(links_to_check.items()):
        for target in sorted(targets):
            key = link_key(target)
            # A target that already contains a path must match that path.
            # Basename fallback stays only for path-less links such as [[Note]].
            basename_match = "/" not in target and posixpath.basename(key) in basenames
            if key not in link_paths and not basename_match:
                dangling.append({"from": path, "target": target})
    stale = stale_routes(memory, {note_key(path) for path in paths}, collections)
    return {
        "schema_version": 1, "generated_at": datetime.now(UTC).isoformat(timespec="microseconds"),
        "collections": [{"path": path, "notes": count} for path, count in sorted(collections.items())],
        "notes": sorted(notes, key=lambda note: note["path"]),
        "dangling_links": dangling, "stale_routes": stale,
        "totals": {"notes": len(notes), "collections": len(collections),
                   "dangling_links": len(dangling), "stale_routes": len(stale or []),
                   "unreadable": len(unreadable)},
    }


def build_index(vault_root) -> dict:
    """Return a snapshot of the vault index."""
    vault = Vault(vault_root)
    with vault.lock():
        return scan_index(vault)


def write_index(vault_root, path):
    """Build and atomically replace the JSON index."""
    vault = Vault(vault_root)
    with vault.lock():
        data = json.dumps(scan_index(vault), ensure_ascii=False) + "\n"
        atomic_write(Path(path), data.encode("utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build")
    build.add_argument("vault", type=Path)
    build.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        write_index(args.vault.expanduser(), args.out.expanduser())
    except (OSError, VaultError, UnicodeError):
        parser.exit(1, "Unable to build the vault index.\n")


if __name__ == "__main__":
    main()
