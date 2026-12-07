import io
import tempfile
import unittest
from pathlib import Path

from fastmcp import Client

from recall import recall
from recall_store import add_seed, database, export_rows, restore_rows, scan
from server import make_tools
from vault import Vault


class RecallTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "vault"
        self.root.mkdir()
        self.db = self.root.parent / "recall.sqlite"
        self.vault = Vault(self.root)
        self.note = self.root / "Model.md"
        self.note.write_bytes("旧版を試す予定。\r\n新版の応答を確認。\r\n".encode())
        self.seed = {
            "schema_version": 1,
            "subjects": [{"subject_id": "agent", "kind": "system", "label": "エージェント"}],
            "claims": [
                self.claim("plan", "old", "planned", "旧版を試す予定。", "2026-12-05", "2026-12-05"),
                self.claim("observed", "new", "observed", "新版の応答を確認。", "2026-12-06", "2026-12-07",
                           relations=[{"prior_claim_id": "plan", "relation": "updates"}]),
            ],
        }

    def claim(self, identifier, value, status, quote, asserted_on, evidence_on, **extra):
        return {
            "claim_id": identifier, "subject_id": "agent", "field": "inference.model",
            "detail": {"model": value}, "status": status,
            "provenance": "direct_test" if status == "observed" else "owner_statement",
            "asserted_on": asserted_on,
            "evidence": [{"path": self.note.name, "quote": quote, "evidence_on": evidence_on}],
            **extra,
        }

    def ingest(self, seed=None):
        with database(self.db) as conn:
            versions, errors = scan(conn, self.vault)
            if seed:
                add_seed(conn, seed, versions)
            return errors

    def query(self, *args, **kwargs):
        return recall(self.db, "recall-test", *args, **kwargs)

    def test_seed_is_idempotent_and_history_keeps_original_bytes(self):
        self.ingest(self.seed)
        self.ingest(self.seed)
        first = self.query("エージェントの現行モデル", as_of="2026-12-07")
        self.assertEqual([item["claim_id"] for item in first["items"]], ["observed"])
        then = self.query("エージェントの現行モデル", as_of="2026-12-06", known_on="2026-12-06")
        self.assertEqual([item["claim_id"] for item in then["items"]], ["plan"])
        plan = self.query("エージェントの予定", period_from="2026-12-05", period_to="2026-12-06")
        self.assertEqual([item["claim_id"] for item in plan["items"]], ["plan"])
        self.note.write_text("追記後の版", encoding="utf-8")
        self.ingest()
        self.assertEqual(self.query("エージェントの現行モデル", as_of="2026-12-07"), first)
        with database(self.db, read_only=True) as conn:
            for table in ("source_versions", "claims", "claim_reviews"):
                self.assertEqual(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 2)

    def test_conflict_limit_and_absent_evidence(self):
        self.note.write_bytes(self.note.read_bytes() + "第三の応答も確認。".encode())
        self.seed["claims"].append(self.claim("conflicts", "third", "observed",
                                              "第三の応答も確認。", "2026-12-06", "2026-12-07"))
        self.ingest(self.seed)
        conflict = self.query("エージェントの現行モデル", as_of="2026-12-07")
        self.assertEqual(conflict["result"], "ambiguous")
        self.assertEqual(len(conflict["items"]), 2)
        limited = self.query("エージェントの現行モデル", as_of="2026-12-07",
                             max_items=1, max_excerpt_chars=1)
        self.assertTrue(limited["truncated"])
        self.assertEqual(len(limited["items"][0]["evidence"][0]["quote"]), 1)
        self.assertEqual(self.query("Unknownzz99")["result"], "no_evidence")

    def test_archive_round_trip_and_rename(self):
        self.ingest(self.seed)
        self.note.rename(self.root / "Renamed.md")
        self.ingest()
        archive = io.StringIO()
        with database(self.db, read_only=True) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM sources").fetchone()[0], 1)
            export_rows(conn, archive)
        copy = self.db.with_name("copy.sqlite")
        with database(copy) as conn:
            restore_rows(conn, io.StringIO(archive.getvalue()))
        replicated = io.StringIO()
        with database(copy, read_only=True) as conn:
            export_rows(conn, replicated)
        self.assertEqual(replicated.getvalue(), archive.getvalue())
        options = {"as_of": "2026-12-07"}
        query = "エージェントの現行モデル"
        self.assertEqual(recall(copy, "recall-test", query, **options), self.query(query, **options))

    def test_invalid_evidence_rolls_back_and_scan_failure_does_not_mark_missing(self):
        self.ingest(self.seed)
        self.note.unlink()
        damaged = self.root / "Damaged.md"
        damaged.write_bytes(b"\xff")
        self.assertEqual(self.ingest(), 1)
        with self.assertRaisesRegex(ValueError, "Missing Markdown"):
            self.ingest(self.seed)
        with database(self.db, read_only=True) as conn:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM source_observations WHERE state = 'missing'"
            ).fetchone()[0], 0)

    async def test_mcp_archived_fetch_and_configured_tool(self):
        self.ingest(self.seed)
        async with Client(make_tools(self.vault, recall_db=self.db)) as client:
            self.assertIn("recall", {tool.name for tool in await client.list_tools()})
            result = await client.call_tool("recall", {"query": "エージェントの現行モデル", "as_of": "2026-12-07"})
            proof = result.structured_content["items"][0]["evidence"][0]
            archived = await client.call_tool("fetch", {"id": "version:" + proof["version_id"]})
            self.assertEqual(archived.structured_content["text"].encode(), self.note.read_bytes())
            excerpt = await client.call_tool("fetch", {"id": "evidence:" + proof["evidence_id"]})
            self.assertEqual(excerpt.structured_content["text"], proof["quote"])
