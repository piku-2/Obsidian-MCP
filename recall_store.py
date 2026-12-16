"""SQLite storage and local administration for recall."""

import argparse
import base64
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
import uuid

from index import write_index
from vault import Vault, VaultError, revision, scan_excluded

SCHEMA_VERSION = 1
SCHEMA = Path(__file__).with_name("recall_schema.sql")
TABLE_KEYS = {
    "sources": "source_id",
    "source_versions": "version_id",
    "source_observations": "observed_at, observation_id",
    "subjects": "subject_id",
    "aliases": "subject_id, alias",
    "claims": "claim_id",
    "evidence": "evidence_id",
    "claim_evidence": "claim_id, evidence_id",
    "claim_relations": "claim_id, prior_claim_id",
    "claim_reviews": "recorded_at, review_id",
}
LATEST = """
    SELECT * FROM (
        SELECT o.*, row_number() OVER (PARTITION BY path ORDER BY observed_at DESC, rowid DESC) AS rank
          FROM source_observations AS o
    ) WHERE rank = 1 AND state = 'present'
"""


def timestamp():
    return datetime.now(UTC).isoformat(timespec="microseconds")


def calendar_date(value):
    if value is not None and date.fromisoformat(value).isoformat() != value:
        raise ValueError("Use YYYY-MM-DD for dates.")
    return value


@contextmanager
def database(path, *, read_only=False, require_existing=False):
    target = Path(path).expanduser().resolve()
    if read_only:
        conn = sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)
    elif require_existing:
        conn = sqlite3.connect(target.as_uri() + "?mode=rw", uri=True, isolation_level=None)
    else:
        conn = sqlite3.connect(target, isolation_level=None)
    with closing(conn):
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        if not read_only:
            # Serialize initial creation along with every later write.
            conn.execute("BEGIN IMMEDIATE")
        else:
            conn.execute("BEGIN")
        with conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == 0 and not (read_only or require_existing):
                sql = SCHEMA.read_text(encoding="utf-8")
                statement = ""
                for line in sql.splitlines(keepends=True):
                    statement += line
                    if sqlite3.complete_statement(statement):
                        if statement.strip() not in {"BEGIN;", "COMMIT;"}:
                            conn.execute(statement)
                        statement = ""
                version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version != SCHEMA_VERSION:
                raise ValueError(f"Unsupported recall database version: {version}")
            yield conn


def insert(conn, table, row, *, ignore=False):
    operation = "INSERT OR IGNORE" if ignore else "INSERT"
    keys = ", ".join('"' + key.replace('"', '""') + '"' for key in row)
    markers = ", ".join("?" for _ in row)
    conn.execute(f"{operation} INTO {table} ({keys}) VALUES ({markers})", tuple(row.values()))


def observe(conn, source_id, version_id, path, now):
    insert(conn, "source_observations", {
        "observation_id": uuid.uuid4().hex, "source_id": source_id,
        "version_id": version_id, "path": path, "observed_at": now,
        "state": "present" if version_id else "missing",
    })


def scan(conn, vault, *, report_error=None):
    errors = []

    def record_error(path, error):
        errors.append(path)
        if report_error is not None:
            report_error(path, error)

    current = {row["path"]: row for row in conn.execute(f"""
        SELECT o.*, v.sha256 FROM ({LATEST}) AS o JOIN source_versions AS v USING (version_id)
    """)}
    with vault.lock():
        files = {path: (revision(data), data) for path, data, _ in vault.markdown(record_error)}
    now = timestamp()
    missing = current.keys() - files.keys()
    incoming = files.keys() - current.keys()
    old_hashes = defaultdict(list)
    for path in missing:
        old_hashes[current[path]["sha256"]].append(path)
    new_hashes = Counter(files[path][0] for path in incoming)
    versions = {}
    for path, (digest, body) in files.items():
        previous = current.get(path)
        if previous is not None and previous["sha256"] == digest:
            versions[path] = (previous["version_id"], body)
            continue
        matches = old_hashes[digest]
        # Retry possible renames once the tree can be scanned in full.
        if previous is None and errors and matches:
            continue
        if previous is None and not errors and len(matches) == new_hashes[digest] == 1:
            previous = current[matches[0]]
        if previous is None:
            source_id = uuid.uuid4().hex
            insert(conn, "sources", {"source_id": source_id, "kind": "vault_markdown", "created_at": now})
        else:
            source_id = previous["source_id"]
        version = conn.execute(
            "SELECT version_id FROM source_versions WHERE source_id = ? AND sha256 = ?", (source_id, digest),
        ).fetchone()
        if version:
            version_id = version["version_id"]
        else:
            version_id = uuid.uuid4().hex
            insert(conn, "source_versions", {
                "version_id": version_id, "source_id": source_id, "sha256": digest,
                "body": body, "media_type": "text/markdown", "recorded_at": now,
            })
        if previous is None or previous["path"] != path or previous["version_id"] != version_id:
            observe(conn, source_id, version_id, path, now)
        versions[path] = (version_id, body)
    # A partial scan must not treat unseen notes as deleted. Excluded notes are
    # omitted on purpose, so drop them even when some other note could not be read.
    absent = missing if not errors else {path for path in missing if scan_excluded(path)}
    for path in sorted(absent):
        observe(conn, current[path]["source_id"], None, path, now)
    return versions, len(errors)


def evidence_entry(versions, entry):
    path = entry["path"]
    quote = entry["quote"].encode("utf-8")
    if path not in versions or not quote:
        raise ValueError(f"Missing Markdown or quote for {path}")
    version_id, body = versions[path]
    start = body.find(quote)
    if start < 0 or body.find(quote, start + 1) >= 0:
        raise ValueError(f"Quote could not be located uniquely in {path}")
    end = start + len(quote)
    # Both delimiters must fall on UTF-8 boundaries.
    body[:start].decode("utf-8")
    body[:end].decode("utf-8")
    return version_id, start, end, calendar_date(entry.get("evidence_on"))


def add_seed(conn, seed, versions):
    if seed.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("Unsupported recall seed version.")
    now = timestamp()
    for subject in seed["subjects"]:
        row = {key: subject[key] for key in ("subject_id", "kind", "label")}
        prior = conn.execute("SELECT * FROM subjects WHERE subject_id = ?", (row["subject_id"],)).fetchone()
        if prior and dict(prior) != row:
            raise ValueError(f"Subject already has a different definition: {row['subject_id']}")
        if not prior:
            insert(conn, "subjects", row)
        for alias in subject.get("aliases", []):
            insert(conn, "aliases", {"subject_id": row["subject_id"], "alias": alias}, ignore=True)

    for claim in seed["claims"]:
        claim_id = claim["claim_id"]
        row = {key: claim[key] for key in ("claim_id", "subject_id", "field", "status", "provenance")}
        row["detail"] = json.dumps(claim["detail"], ensure_ascii=False, sort_keys=True)
        for key in ("asserted_on", "effective_from", "effective_to"):
            row[key] = calendar_date(claim.get(key))
        entries = [evidence_entry(versions, reference) for reference in claim["evidence"]]
        if not entries:
            raise ValueError(f"Claim lacks verified evidence: {claim_id}")
        prior = conn.execute("SELECT * FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()
        if prior and any(prior[key] != value for key, value in row.items()):
            raise ValueError(f"Use a new ID for a changed claim: {claim_id}")
        if prior:
            old_evidence = {
                (r["evidence_on"], bytes(r["quote"]))
                for r in conn.execute("""
                    SELECT e.evidence_on, substr(v.body, e.start_byte + 1, e.end_byte - e.start_byte) AS quote
                      FROM claim_evidence JOIN evidence AS e USING (evidence_id)
                      JOIN source_versions AS v USING (version_id) WHERE claim_id = ?
                """, (claim_id,))
            }
            new_evidence = {(day, versions[ref["path"]][1][start:end])
                            for ref, (_, start, end, day) in zip(claim["evidence"], entries)}
            if old_evidence != new_evidence:
                raise ValueError(f"Use a new ID for a claim with changed evidence: {claim_id}")
            continue
        insert(conn, "claims", {**row, "recorded_at": now})
        for version_id, start, end, evidence_on in entries:
            evidence = conn.execute("""
                SELECT evidence_id, evidence_on FROM evidence
                 WHERE version_id = ? AND start_byte = ? AND end_byte = ?
            """, (version_id, start, end)).fetchone()
            if evidence and evidence["evidence_on"] != evidence_on:
                raise ValueError(f"Inconsistent evidence date for {claim_id}")
            evidence_id = evidence["evidence_id"] if evidence else uuid.uuid4().hex
            if not evidence:
                insert(conn, "evidence", {
                    "evidence_id": evidence_id, "version_id": version_id,
                    "start_byte": start, "end_byte": end, "evidence_on": evidence_on,
                })
            insert(conn, "claim_evidence", {"claim_id": claim_id, "evidence_id": evidence_id}, ignore=True)
        insert(conn, "claim_reviews", {
            "review_id": uuid.uuid4().hex, "claim_id": claim_id, "decision": "accepted",
            "authority": "verified_import", "recorded_at": now, "reason": "Verified seed import",
        })

    for claim in seed["claims"]:
        for link in claim.get("relations", []):
            row = {"claim_id": claim["claim_id"], "prior_claim_id": link["prior_claim_id"],
                   "relation": link["relation"]}
            existing = conn.execute(
                "SELECT relation FROM claim_relations WHERE claim_id = ? AND prior_claim_id = ?",
                (row["claim_id"], row["prior_claim_id"]),
            ).fetchone()
            if existing and existing["relation"] != row["relation"]:
                raise ValueError("A claim relation cannot change.")
            if not existing:
                insert(conn, "claim_relations", row)
    validate_relations(conn)


def validate_relations(conn):
    invalid = conn.execute("""
        SELECT r.claim_id FROM claim_relations AS r
          JOIN claims AS c ON c.claim_id = r.claim_id
          JOIN claims AS p ON p.claim_id = r.prior_claim_id
         WHERE c.subject_id <> p.subject_id OR c.field <> p.field
            OR NOT EXISTS (SELECT 1 FROM claim_evidence WHERE claim_id = c.claim_id)
            OR NOT EXISTS (SELECT 1 FROM claim_evidence WHERE claim_id = p.claim_id)
    """).fetchone()
    if invalid:
        raise ValueError(f"Incompatible claim relation: {invalid[0]}")
    cycle = conn.execute("""
        WITH RECURSIVE predecessors(claim_id, prior_claim_id) AS (
            SELECT claim_id, prior_claim_id FROM claim_relations
            UNION
            SELECT p.claim_id, r.prior_claim_id
              FROM predecessors AS p JOIN claim_relations AS r ON p.prior_claim_id = r.claim_id
        )
        SELECT claim_id FROM predecessors WHERE claim_id = prior_claim_id
    """).fetchone()
    if cycle:
        raise ValueError(f"Circular claim relation: {cycle[0]}")


def export_rows(conn, output):
    print(json.dumps({"schema_version": SCHEMA_VERSION}), file=output)
    for table, order in TABLE_KEYS.items():
        for item in conn.execute(f"SELECT * FROM {table} ORDER BY {order}"):
            row = dict(item)
            if table == "source_versions":
                row["body"] = base64.b64encode(row["body"]).decode("ascii")
            print(json.dumps({"table": table, "row": row}, ensure_ascii=False), file=output)


def restore_rows(conn, archive):
    if json.loads(next(archive, "{}")) != {"schema_version": SCHEMA_VERSION}:
        raise ValueError("Unsupported recall archive version.")
    if any(conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in TABLE_KEYS):
        raise ValueError("Restore requires an empty database.")
    for line in archive:
        record = json.loads(line)
        table, row = record["table"], record["row"]
        if table not in TABLE_KEYS:
            raise ValueError("Unknown archive table.")
        if table == "source_versions":
            row["body"] = base64.b64decode(row["body"], validate=True)
            row["body"].decode("utf-8")
            if revision(row["body"]) != row["sha256"]:
                raise ValueError("Source hash mismatch.")
        insert(conn, table, row)
    for item in conn.execute("""
        SELECT body, start_byte, end_byte FROM evidence JOIN source_versions USING (version_id)
    """):
        item["body"][:item["start_byte"]].decode("utf-8")
        item["body"][:item["end_byte"]].decode("utf-8")
    validate_relations(conn)


def markdown_json(path):
    """Read JSON, including the fenced form used for Vault handoff notes."""
    raw = Path(path).read_text(encoding="utf-8-sig")
    if Path(path).suffix.lower() == ".md":
        if "```json\n" not in raw:
            raise ValueError("Markdown must contain a fenced JSON block.")
        raw = raw.split("```json\n", 1)[1].split("```", 1)[0]
    return json.loads(raw)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    ingest = commands.add_parser("ingest")
    ingest.add_argument("vault", type=Path)
    ingest.add_argument("--seed", type=Path, help="Owner-reviewed claims and exact quotations.")
    sync = commands.add_parser("sync", help="Refresh Markdown in an existing recall database.")
    sync.add_argument("vault", type=Path)
    export = commands.add_parser("export")
    export.add_argument("archive", type=Path)
    restore = commands.add_parser("restore")
    restore.add_argument("archive", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.command in {"ingest", "sync"}:
            root = args.vault.expanduser().resolve()
            db = args.db.expanduser()
            db_target = db.resolve()
            if db_target.is_relative_to(root):
                raise ValueError("Place the recall database outside the Vault.")
            repository = Path(__file__).resolve().parent
            if db_target.is_relative_to(repository):
                raise ValueError("Place the recall database outside the repository.")
            index_path = db.parent.resolve() / "index.json"
            if db.name == index_path.name or index_path == db_target:
                raise ValueError("The recall database cannot occupy the vault index path.")
            if index_path.is_relative_to(root) or index_path.is_relative_to(repository):
                raise ValueError("Place the vault index outside the Vault and repository.")
            if args.command == "ingest" and args.seed and args.seed.resolve() == index_path:
                raise ValueError("The recall seed cannot occupy the vault index path.")
            vault = Vault(root)
            with database(db, require_existing=args.command == "sync") as conn:
                versions, errors = scan(conn, vault, report_error=log_scan_error)
                if args.command == "ingest" and args.seed:
                    seed = markdown_json(args.seed)
                    add_seed(conn, seed, versions)
            print(json.dumps({"scanned_notes": len(versions), "scan_errors": errors}))
            try:
                write_index(root, index_path)
            except (OSError, VaultError, UnicodeError):
                parser.exit(1, "Unable to write the vault index.\n")
            if errors:
                parser.exit(1)
        elif args.command == "export":
            with database(args.db, read_only=True) as conn, args.archive.open("x", encoding="utf-8") as output:
                export_rows(conn, output)
        else:
            with database(args.db) as conn, args.archive.open(encoding="utf-8") as archive:
                restore_rows(conn, archive)
    except (OSError, sqlite3.Error, VaultError, ValueError, TypeError, KeyError) as error:
        parser.exit(1, f"{error}\n")


def log_scan_error(path, error):
    # Filesystem failures need only strerror; never log note contents.
    message = error.strerror if isinstance(error, OSError) else (
        "Invalid Unicode in path." if isinstance(error, UnicodeError) else str(error)
    )
    print(json.dumps({"path": path, "exception": type(error).__name__, "message": message}), file=sys.stderr)


if __name__ == "__main__":
    main()
