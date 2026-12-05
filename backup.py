"""Backup and restore CLI. Run backups with the same UID and vault lock as MCP."""

import argparse
import datetime as dt
import os
import re
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

from vault import RESERVED, INTERNAL, Vault

ARCHIVE = re.compile(r"memory-\d{8}T\d{6}Z-[a-zA-Z0-9_]+\.tar\.gz")


def archive_filter(info):
    parts = PurePosixPath(info.name).parts
    if any(part.casefold() in RESERVED - {INTERNAL}
           or part.casefold().startswith(".memory-mcp-") for part in parts):
        return None
    if parts in {(INTERNAL, "lock"), (INTERNAL,)}:
        return info if info.isdir() else None
    return info if info.isdir() or info.isfile() else None


def backup(source, destination):
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if destination.is_relative_to(source):
        raise ValueError("Backup directory must be outside the vault.")
    if not destination.is_dir():
        raise ValueError("Create the backup directory before running the job.")
    vault = Vault(source)
    with vault.lock():
        timestamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        fd, temporary_name = tempfile.mkstemp(prefix=f".memory-{timestamp}-", dir=destination)
        os.close(fd)
        temporary = Path(temporary_name)
        target = temporary.with_name(temporary.name[1:] + ".tar.gz")
        try:
            with tarfile.open(temporary, "w:gz") as archive:
                archive.add(source, arcname=".", filter=archive_filter)
            with temporary.open("rb+") as handle:
                os.fsync(handle.fileno())
            temporary.rename(target)
        finally:
            temporary.unlink(missing_ok=True)
        cutoff = dt.datetime.now(dt.timezone.utc).timestamp() - 30 * 86400
        for item in destination.iterdir():
            if (ARCHIVE.fullmatch(item.name) and not item.is_symlink()
                    and item.is_file() and item.stat().st_mtime < cutoff):
                item.unlink()
    return target


def restore(source, destination):
    source, destination = Path(source), Path(destination)
    # Require a new directory. A failed extraction never touches the live vault.
    with tarfile.open(source, "r:gz") as archive:
        for member in archive.getmembers():
            if not (member.isfile() or member.isdir()):
                raise ValueError("Backup must contain only files and directories.")
            if not (member.name == "." or archive_filter(member)):
                raise ValueError("Backup includes a reserved path.")
        destination.mkdir(mode=0o700)
        archive.extractall(destination, filter="data")
    return destination


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["backup", "restore"])
    parser.add_argument("source")
    parser.add_argument("destination")
    args = parser.parse_args()
    operation = backup if args.command == "backup" else restore
    print(operation(args.source, args.destination))
