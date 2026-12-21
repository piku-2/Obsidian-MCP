"""Markdown vault operations shared by MCP and the backup job."""

import hashlib
import json
import os
import re
import stat
import tempfile
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path

import yaml

INTERNAL = ".memory-mcp"
RESERVED = {INTERNAL, ".git", ".trash"}
MAX_BYTES = 1024 * 1024
# Scan policy is server code, not a vault setting. Direct reads by path stay allowed.
SCAN_EXCLUDED_FILES = {"AI/Muse/PROACTIVE_PREFERENCES.md", "AI/Muse/HEARTBEAT.md"}
SCAN_EXCLUDED_TREES = ("AI/Skills", "AI/skill-backups", "AI/Muse/dreams")
LOCAL_LOCK = threading.RLock()
FRONTMATTER = re.compile(r"\A(?:\ufeff)?---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.M | re.S)
OPENING = re.compile(r"\A(?:\ufeff)?---[ \t]*(?:\r?\n|\Z)")


class VaultError(Exception):
    pass


def scan_excluded(path):
    """Vault-relative POSIX path omitted from search, index, and recall scans.

    Daily logs are only AI/Muse/memory/20*.md. Notes under people/ and groups/
    stay in the scan.
    """
    if path in SCAN_EXCLUDED_FILES:
        return True
    if any(path == tree or path.startswith(tree + "/") for tree in SCAN_EXCLUDED_TREES):
        return True
    parent, _, name = path.rpartition("/")
    return parent == "AI/Muse/memory" and name.startswith("20") and name.lower().endswith(".md")


def _agents_twin_match(info, relpath):
    # Vault root only. Foo/AGENTS.md and any other nlink stay forbidden.
    if relpath != "AGENTS.md" or info.st_nlink != 2:
        return False
    if getattr(info, "st_file_attributes", 0) & 0x400 or stat.S_ISLNK(info.st_mode):
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    twin = os.environ.get("OBSIDIAN_AGENTS_TWIN", "")
    if not twin or not os.path.isabs(twin):
        return False
    try:
        other = os.lstat(twin)
    except OSError:
        return False
    if getattr(other, "st_file_attributes", 0) & 0x400 or stat.S_ISLNK(other.st_mode):
        return False
    if not stat.S_ISREG(other.st_mode):
        return False
    return other.st_dev == info.st_dev and other.st_ino == info.st_ino


def excluded_type(info, relpath=None):
    # Directories legitimately have nlink >= 2. Do not treat that as a link.
    return (getattr(info, "st_file_attributes", 0) & 0x400
            or stat.S_ISLNK(info.st_mode)
            or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
            or stat.S_ISREG(info.st_mode) and info.st_nlink != 1
            and not _agents_twin_match(info, relpath))


def checked_type(path, relpath=None):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if getattr(info, "st_file_attributes", 0) & 0x400:
        raise VaultError("Reparse points are forbidden.")
    if stat.S_ISDIR(info.st_mode):
        return "directory"
    if stat.S_ISREG(info.st_mode) and (info.st_nlink == 1 or _agents_twin_match(info, relpath)):
        return "file"
    raise VaultError("Links and special files are forbidden.")


def append_only(content):
    if not OPENING.match(content):
        return False
    match = FRONTMATTER.match(content)
    if not match:
        return True
    try:
        properties = yaml.compose(match[1], Loader=yaml.SafeLoader)
        if properties is None:
            return False
        if not isinstance(properties, yaml.MappingNode):
            return True
        for key, value in properties.value:
            if not isinstance(key, yaml.ScalarNode) or key.value == "<<":
                return True
            if key.value.casefold() == "policy":
                if not isinstance(value, yaml.ScalarNode):
                    return True
                if value.value.strip().casefold() == "append-only":
                    return True
    except (yaml.YAMLError, RecursionError):
        return True
    return False


def revision(data):
    return hashlib.sha256(data).hexdigest()


def file_stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def atomic_write(path, data):
    fd, temporary = tempfile.mkstemp(prefix=".memory-mcp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _write_shared_agents(path, data):
    # os.replace would leave the other hardlink name on the old inode.
    flags = os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        if not _agents_twin_match(os.fstat(fd), "AGENTS.md"):
            raise VaultError("Links and special files are forbidden.")
        os.lseek(fd, 0, os.SEEK_SET)
        view = memoryview(data)
        offset = 0
        while offset < len(view):
            written = os.write(fd, view[offset:])
            if written <= 0:
                raise VaultError("Could not write note.")
            offset += written
        os.ftruncate(fd, len(data))
        os.fsync(fd)
    finally:
        os.close(fd)


def _store(path, data, relpath):
    try:
        info = path.lstat()
    except FileNotFoundError:
        info = None
    if info is not None and _agents_twin_match(info, relpath):
        _write_shared_agents(path, data)
    else:
        atomic_write(path, data)


class Vault:
    def __init__(self, root):
        self.root = Path(root).absolute()
        if checked_type(self.root) != "directory":
            raise VaultError("The configured vault directory must exist.")
        self.state = self.root / INTERNAL
        if checked_type(self.state) is None:
            self.state.mkdir(mode=0o700, exist_ok=True)
        if checked_type(self.state) != "directory":
            raise VaultError("Invalid vault state directory.")

    @contextmanager
    def lock(self):
        with LOCAL_LOCK:
            lock_path = self.state / "lock"
            checked_type(lock_path)
            with lock_path.open("ab") as handle:
                if os.name == "posix":
                    import fcntl

                    fcntl.flock(handle, fcntl.LOCK_EX)
                yield

    def path(self, name, create_parent=False, directory=False):
        parts = name.split("/")
        if len(name) > 1024 or len(parts) > 32 or any(
            not part or part in {".", ".."} or part.casefold() in RESERVED
            or part.casefold().startswith(".memory-mcp-")
            or part.rstrip(" .") != part or len(part.encode("utf-8")) > 255
            or any(char in '\\:<>"|?*' or ord(char) < 32 for char in part)
            for part in parts
        ):
            raise VaultError("Use a vault-relative path with safe '/'-separated names.")
        if not directory and not parts[-1].lower().endswith(".md"):
            raise VaultError("Only Markdown notes (.md) are supported.")
        current = self.root
        for part in parts[:-1]:
            current = current / part
            kind = checked_type(current)
            if kind is None and create_parent:
                current.mkdir(mode=0o700)
                kind = "directory"
            if kind != "directory":
                raise VaultError("Parent directory is missing or invalid.")
        target = current / parts[-1]
        kind = checked_type(target, name)
        if kind not in {None, "directory" if directory else "file"}:
            raise VaultError("Unexpected path type.")
        return target

    @staticmethod
    def load(path, *, stable=None, relpath=None):
        if checked_type(path, relpath) != "file":
            raise VaultError("Note not found.")
        def open_note(name, flags):
            return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))

        with open(path, "rb", opener=open_note) as handle:
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode) or excluded_type(opened, relpath):
                raise VaultError("Links and special files are forbidden.")
            if stable is not None and file_stamp(opened) != file_stamp(stable):
                raise VaultError("Note changed during scan.")
            data = handle.read(MAX_BYTES + 1)
            if stable is not None and file_stamp(os.fstat(handle.fileno())) != file_stamp(stable):
                raise VaultError("Note changed during scan.")
        if len(data) > MAX_BYTES:
            raise VaultError("Note exceeds 1 MiB.")
        try:
            return data, data.decode("utf-8")
        except UnicodeDecodeError as error:
            raise VaultError("Note must be UTF-8.") from error

    @staticmethod
    def guard(data, content, expected_revision):
        if revision(data) != expected_revision:
            raise VaultError("Note changed. Read its current revision and retry.")
        if append_only(content):
            raise VaultError("This note is append-only.")

    def read(self, path, metadata_only=False, offset=None, max_chars=None):
        if offset is not None and offset < 0:
            raise VaultError("Offset must be nonnegative.")
        if max_chars is not None and not 1 <= max_chars <= 4000:
            raise VaultError("Provide max_chars from 1 to 4000.")
        if metadata_only and (offset is not None or max_chars is not None):
            raise VaultError("Metadata-only reads do not accept a text range.")
        with self.lock():
            data, content = self.load(self.path(path), relpath=path)
            result = {"id": path, "title": Path(path).name,
                      "revision": revision(data), "append_only": append_only(content)}
            if metadata_only:
                return result
            if offset is None and max_chars is None:
                result["text"] = content
                return result
            start = offset or 0
            end = start + (max_chars or 4000)
            result.update(text=content[start:end], next_offset=end if end < len(content) else None)
            return result

    def write(self, path, text, expected_revision=None):
        with self.lock():
            data = text.encode("utf-8")
            if len(data) > MAX_BYTES:
                raise VaultError("Note exceeds 1 MiB.")
            if append_only(text):
                raise VaultError("Only the vault owner can set an append-only policy on disk.")
            target = self.path(path, create_parent=expected_revision is None)
            if expected_revision is None:
                if checked_type(target, path) is not None:
                    raise VaultError("Note already exists. Read its current revision.")
            else:
                self.guard(*self.load(target, relpath=path), expected_revision)
            _store(target, data, path)
            return {"path": path, "revision": revision(data)}

    def append(self, path, text, expected_revision):
        with self.lock():
            target = self.path(path)
            data, content = self.load(target, relpath=path)
            if revision(data) != expected_revision:
                raise VaultError("Note changed. Read its current revision and retry.")
            if not text.strip():
                raise VaultError("Provide content to append.")
            # Always start a new Markdown paragraph without changing existing bytes.
            addition = ("\n\n" + text).encode("utf-8")
            updated = data + addition
            if len(updated) > MAX_BYTES:
                raise VaultError("Note exceeds 1 MiB.")
            if append_only(content + addition.decode("utf-8")) != append_only(content):
                raise VaultError("Append would change the protection policy.")
            # An unclosed header must be fixed by the owner before it can accept appends.
            if OPENING.match(content) and not FRONTMATTER.match(content):
                raise VaultError("The frontmatter is unclosed. Ask the vault owner to fix it.")
            _store(target, updated, path)
            return {"path": path, "revision": revision(updated)}

    def search(self, query, limit=20, include_snippets=False):
        query = query.strip().casefold()
        if not query or len(query) > 256 or not 1 <= limit <= 50:
            raise VaultError("Provide 1–256 characters and a limit from 1 to 50.")
        results = []
        with self.lock():
            for path, _, content in self.markdown():
                folded = content.casefold()
                match = folded.find(query)
                if query in path.casefold() or match >= 0:
                    result = {"id": path, "title": Path(path).name}
                    if include_snippets and match >= 0:
                        if len(folded) != len(content):
                            # Case folding can expand characters, such as ß to ss.
                            folded_offset = 0
                            for index, char in enumerate(content):
                                folded_offset += len(char.casefold())
                                if folded_offset > match:
                                    match = index
                                    break
                        start = max(0, match - 40)
                        result["snippet"] = content[start:start + 160]
                    results.append(result)
                    if len(results) == limit:
                        return {"results": results}
        return {"results": results}

    def markdown(self, on_error=None):
        """Yield validated Markdown in search order. The caller owns locking."""
        directories = {}

        def record_directory(node):
            try:
                info = node.lstat()
                if not stat.S_ISDIR(info.st_mode) or excluded_type(info):
                    return False
                if on_error is not None:
                    directories[node] = file_stamp(info)
                return True
            except OSError as error:
                if on_error is not None:
                    on_error(node.relative_to(self.root).as_posix(), error)
                return False

        def walk_error(error):
            if on_error is not None:
                on_error(Path(error.filename).relative_to(self.root).as_posix(), error)

        if on_error is not None and not record_directory(self.root):
            on_error(".", VaultError("Vault root became unavailable during scan."))
            return
        for folder, dirs, names in os.walk(self.root, followlinks=False, onerror=walk_error):
            dirs[:] = sorted(
                name for name in dirs
                if name.casefold() not in RESERVED
                and not name.casefold().startswith(".memory-mcp-")
                and not scan_excluded((Path(folder) / name).relative_to(self.root).as_posix())
                and record_directory(Path(folder) / name)
            )
            for name in sorted(names):
                if not name.lower().endswith(".md"):
                    continue
                node = Path(folder) / name
                path = node.relative_to(self.root).as_posix()
                if scan_excluded(path):
                    continue
                try:
                    info = node.lstat()
                    if excluded_type(info, path) or name.casefold().startswith(".memory-mcp-"):
                        continue
                    data, content = self.load(self.path(path), stable=info if on_error else None, relpath=path)
                    if on_error and file_stamp(self.path(path).lstat()) != file_stamp(info):
                        raise VaultError("Note changed during scan.")
                except (VaultError, OSError, UnicodeError) as error:
                    if on_error is not None:
                        on_error(path, error)
                    continue
                yield path, data, content

        # LiveSync edits the tree outside the MCP lock. Do not infer deletions
        # from a directory listing that may have missed a concurrent rename.
        for node, before in directories.items():
            path = node.relative_to(self.root).as_posix()
            try:
                if file_stamp(node.lstat()) != before:
                    raise VaultError("Directory changed during scan.")
            except (VaultError, OSError) as error:
                on_error(path, error)

    def excluded_markdown(self):
        """Regular Markdown paths omitted from scans. Bodies are not read.

        Index uses these only as link destinations, so an existing excluded note
        is not reported as a broken link and still does not appear as a note.
        """
        found = []

        def walk_error(_error):
            return None

        for folder, dirs, names in os.walk(self.root, followlinks=False, onerror=walk_error):
            kept = []
            for name in dirs:
                if name.casefold() in RESERVED or name.casefold().startswith(".memory-mcp-"):
                    continue
                node = Path(folder) / name
                try:
                    info = node.lstat()
                except OSError:
                    continue
                if excluded_type(info) or not stat.S_ISDIR(info.st_mode):
                    continue
                kept.append(name)
            dirs[:] = sorted(kept)
            for name in names:
                if not name.lower().endswith(".md") or name.casefold().startswith(".memory-mcp-"):
                    continue
                node = Path(folder) / name
                path = node.relative_to(self.root).as_posix()
                if not scan_excluded(path):
                    continue
                try:
                    info = node.lstat()
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode) and not excluded_type(info, path):
                    found.append(path)
        return found

    def move(self, path, destination, expected_revision):
        with self.lock():
            source = self.path(path)
            self.guard(*self.load(source, relpath=path), expected_revision)
            target = self.path(destination, create_parent=True)
            if checked_type(target, destination) is not None:
                raise VaultError("Destination already exists.")
            source.rename(target)
            return {"path": destination, "revision": expected_revision}

    def trash(self, path, expected_revision):
        with self.lock():
            source = self.path(path)
            self.guard(*self.load(source, relpath=path), expected_revision)
            trash_id = uuid.uuid4().hex
            entry = self.state / trash_id
            entry.mkdir(mode=0o700)
            atomic_write(entry / "origin.json", json.dumps(path).encode("utf-8"))
            source.rename(entry / "note.md")
            return {"path": path, "trash_id": trash_id, "revision": expected_revision}

    def restore(self, trash_id):
        if not re.fullmatch(r"[a-f0-9]{32}", trash_id):
            raise VaultError("Invalid trash ID.")
        with self.lock():
            entry = self.state / trash_id
            if checked_type(entry) != "directory":
                raise VaultError("Trash entry not found.")
            data, _ = self.load(entry / "note.md")
            _, origin = self.load(entry / "origin.json")
            path = json.loads(origin)
            target = self.path(path, create_parent=True)
            if checked_type(target, path) is not None:
                raise VaultError("Original path is occupied.")
            (entry / "note.md").rename(target)
            return {"path": path, "revision": revision(data)}
