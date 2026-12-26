import io
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastmcp import Client
from fastmcp.exceptions import ToolError

from backup import backup_recall
from recall import archived_text, collection_priority, recall
from recall_store import add_seed, database, export_rows, restore_rows, scan
from server import make_tools
from vault import Vault, VaultError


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

    def test_current_status_requires_the_asked_topic_in_dated_evidence(self):
        opinion = self.claim("opinion", "new", "opinion", "新版は使いやすい。", "2026-12-06", "2026-12-06")
        opinion["field"] = "inference.opinion"
        self.seed["claims"].append(opinion)
        self.note.write_bytes(self.note.read_bytes() + (
            "新版は使いやすい。\n"
            "# 2026-12-06 検証結果\n"
            "Beaconは設定済み。Beaconからの応答は未確認。別のサービスへの接続は確認済み。\n"
            "# 日付なし\n"
            "Signalboxからの応答は確認済み。\n"
        ).encode())
        self.ingest(self.seed)
        result = self.query("Beaconの応答は確認済みですか？")
        self.assertEqual(result["result"], "ok")
        self.assertEqual(len(result["items"]), 1)
        passage = result["items"][0]
        self.assertEqual(passage["recorded_status"], "unconfirmed")
        self.assertEqual(passage["asserted_on"], "2026-12-06")
        self.assertEqual(passage["evidence"][0]["quote"], "Beaconからの応答は未確認。")
        for query in ["架空機器の応答は確認済みですか？", "Signalboxの応答は確認済みですか？",
                      "エージェントの未知システムの応答は確認済みですか？"]:
            with self.subTest(query=query):
                self.assertEqual(self.query(query)["result"], "no_evidence")

    def test_month_day_uses_only_relevant_years_and_honors_explicit_bounds(self):
        query = "12月5日に、エージェントで何を試す予定だった？"
        self.ingest(self.seed)
        result = self.query(query)
        self.assertEqual(result["result"], "ok")
        self.assertEqual(result["resolved_date"], "2026-12-05")
        self.note.write_bytes(self.note.read_bytes() + "予備機を試す予定。".encode())
        self.seed["claims"].append(self.claim("earlier_plan", "backup", "planned",
                                              "予備機を試す予定。", "2025-12-05", "2025-12-05"))
        self.ingest(self.seed)
        result = self.query(query)
        self.assertEqual(result["result"], "ambiguous")
        self.assertEqual(result["candidate_dates"], ["2025-12-05", "2026-12-05"])
        self.assertNotIn("resolved_date", result)
        bound = self.query(query, as_of="2025-12-31")
        self.assertEqual(bound["resolved_date"], "2025-12-05")
        explicit = self.query(query, period_from="2026-12-05", period_to="2026-12-06")
        self.assertEqual(explicit["result"], "ok")
        self.assertEqual([item["claim_id"] for item in explicit["items"]], ["plan"])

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

    def test_raw_search_changes_with_vault_lifecycle_and_keeps_versions(self):
        self.note.write_text("recallmarkerold", encoding="utf-8")
        self.ingest()
        old = self.query("recallmarkerold", mode="history")["items"][0]["evidence"][0]
        self.note.write_text("recallmarkernew", encoding="utf-8")
        self.ingest()
        self.ingest()
        self.assertEqual(self.query("recallmarkerold", mode="history")["result"], "no_evidence")
        new = self.query("recallmarkernew", mode="history")["items"][0]["evidence"][0]
        moved = self.note.with_name("Moved.md")
        self.note.rename(moved)
        self.ingest()
        evidence = self.query("recallmarkernew", mode="history")["items"][0]["evidence"][0]
        self.assertEqual((evidence["path"], evidence["version_id"]), (moved.name, new["version_id"]))
        moved.unlink()
        self.ingest()
        self.ingest()
        self.assertEqual(self.query("recallmarkernew", mode="history")["result"], "no_evidence")
        with database(self.db, read_only=True) as conn:
            for table, count in (("sources", 1), ("source_versions", 2), ("source_observations", 5)):
                self.assertEqual(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0], count)
            self.assertEqual(conn.execute("SELECT body FROM source_versions WHERE version_id = ?",
                                          (old["version_id"],)).fetchone()[0], b"recallmarkerold")

    def test_collection_priority_keeps_entertainment_searchable_and_ranks_canonical_notes(self):
        self.assertEqual(collection_priority("AGENTS.md"), 0)
        self.assertEqual(collection_priority("./MEMORY.md"), 0)
        for path in ("Profile/profile.md", "Projects/project.md", "Automations/auto.md",
                     "System/system.md", "./System/config.md"):
            self.assertEqual(collection_priority(path), 0)
        for path in ("AI/note.md", "Reference/note.md", "Tasks/note.md", "Inbox/note.md",
                     "plain.md", None):
            self.assertEqual(collection_priority(path), 1)
        for path in ("Daily/2026-12-20.md", "Entertainment/film.md", "./Entertainment/film.md"):
            self.assertEqual(collection_priority(path), 2)

        entertainment = self.root / "Entertainment"
        entertainment.mkdir()
        (entertainment / "film.md").write_text("priorityentertainmentunique marker.\n", encoding="utf-8")
        self.ingest()
        only = self.query("priorityentertainmentunique", mode="history")
        self.assertEqual(only["result"], "ok")
        self.assertTrue(only["items"][0]["evidence"][0]["path"].startswith("Entertainment/"))

        profile = self.root / "Profile"
        profile.mkdir()
        (profile / "profile.md").write_text("prioritycollectionshared marker.\n", encoding="utf-8")
        (entertainment / "film2.md").write_text("prioritycollectionshared marker.\n", encoding="utf-8")
        daily = self.root / "Daily"
        daily.mkdir()
        (daily / "2026-12-20.md").write_text("prioritycollectionshared marker.\n", encoding="utf-8")
        self.ingest()
        ranked = self.query("prioritycollectionshared", mode="history", max_items=5)
        paths = [item["evidence"][0]["path"] for item in ranked["items"]]
        self.assertEqual(ranked["result"], "ok")
        self.assertEqual(paths[0], "Profile/profile.md")
        self.assertTrue({"Profile/profile.md", "Entertainment/film2.md",
                         "Daily/2026-12-20.md"}.issubset(set(paths)))

    def test_exclusions_and_read_failures_are_distinct_and_retryable(self):
        self.ingest(self.seed)
        (self.root / ".hermes.md").symlink_to(self.note.name)
        (self.root / "dangling.md").symlink_to("missing.md")
        (self.root / "linkdir").symlink_to(self.root, target_is_directory=True)
        self.assertEqual(self.ingest(), 0)
        good = self.note.read_bytes()
        failures = []
        stable_load = self.vault.load

        def change_during_read(path, **kwargs):
            data = stable_load(path, **kwargs)
            path.write_text("replacementmarker", encoding="utf-8")
            return data

        with patch.object(self.vault, "load", side_effect=change_during_read):
            with database(self.db) as conn:
                _, errors = scan(conn, self.vault, report_error=lambda path, error: failures.append((path, str(error))))
        self.assertEqual(errors, 1)
        self.assertEqual(failures, [(self.note.name, "Note changed during scan.")])
        with database(self.db, read_only=True) as conn:
            self.assertEqual(conn.execute("SELECT body FROM source_versions").fetchone()[0], good)
        self.assertEqual(self.ingest(), 0)
        self.assertEqual(self.query("replacementmarker", mode="history")["result"], "ok")

    def test_rename_missed_by_live_scan_does_not_mark_source_missing(self):
        self.ingest()
        moved = self.root / "Moved.md"
        original_load = self.vault.load

        def rename_during_load(path, **kwargs):
            data = original_load(path, **kwargs)
            path.rename(moved)
            return data

        with patch.object(self.vault, "load", side_effect=rename_during_load):
            self.assertGreater(self.ingest(), 0)
        with database(self.db, read_only=True) as conn:
            self.assertEqual(conn.execute("SELECT state FROM source_observations").fetchall()[0][0], "present")
        self.assertEqual(self.ingest(), 0)
        with database(self.db, read_only=True) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM sources").fetchone()[0], 1)

    def test_online_snapshot_includes_committed_wal_and_restores_claims(self):
        self.ingest()
        with sqlite3.connect(self.db, autocommit=True) as writer:
            writer.execute("PRAGMA journal_mode = WAL")
            self.ingest(self.seed)
            snapshot = backup_recall(self.db, self.root.parent)
        with database(snapshot, read_only=True) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "delete")
            self.assertEqual(conn.execute("SELECT count(*) FROM claims").fetchone()[0], 2)
        self.assertEqual(snapshot.stat().st_mode & 0o777, 0o600)

    def test_sync_does_not_create_or_initialize_an_unconfigured_database(self):
        with self.assertRaises(sqlite3.OperationalError), database(self.db, require_existing=True):
            self.fail("Sync opened a missing database")
        self.assertFalse(self.db.exists())
        self.db.touch()
        with self.assertRaisesRegex(ValueError, "Unsupported recall database version: 0"):
            with database(self.db, require_existing=True):
                self.fail("Sync initialized a blank database")
        self.assertEqual(self.db.stat().st_size, 0)

    def test_raw_fallback_respects_named_subject_sections(self):
        self.ingest(self.seed)
        self.note.write_text(
            "# エージェント\nOwnmarkerを記録。\n# 別プロジェクト\nOthermarkerを記録。\n", encoding="utf-8"
        )
        self.ingest()
        self.assertEqual(self.query("エージェント Ownmarker", mode="history")["result"], "ok")
        self.assertEqual(self.query("エージェント Othermarker", mode="history")["result"], "no_evidence")

    def test_owner_quote_preserves_reported_and_planned_status_for_the_named_subject(self):
        self.note.write_bytes(self.note.read_bytes() + "使用したと本人が申告。\n他案件のモデルを試した。\n".encode())
        reported = self.claim("report", "reported", "reported", "使用したと本人が申告。",
                              "2026-12-07", "2026-12-07")
        other = self.claim("other", "other", "reported", "他案件のモデルを試した。",
                           "2026-12-07", "2026-12-07")
        other["subject_id"] = "other"
        self.seed["subjects"].append({"subject_id": "other", "kind": "project", "label": "別案件"})
        self.seed["claims"].extend((reported, other))
        self.ingest(self.seed)
        result = self.query("エージェントのモデルについて本人の発言")
        self.assertEqual(result["result"], "ok")
        self.assertEqual([(item["claim_id"], item["status"], item["provenance"]) for item in result["items"]],
                         [("plan", "planned", "owner_statement"), ("report", "reported", "owner_statement")])
        result = self.query("エージェントのモデルの予定について本人の発言")
        self.assertEqual([item["claim_id"] for item in result["items"]], ["plan"])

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

    async def test_raw_match_fetches_exact_archived_byte_range(self):
        quote = "Beaconの応答を確認。"
        prefix = "別の記録。\r\n  "
        body = (prefix + quote + "\r\n" + quote).encode()
        self.note.write_bytes(body)
        self.ingest()
        async with Client(make_tools(self.vault, recall_db=self.db)) as client:
            recalled = await client.call_tool("recall", {"query": "Beacon", "mode": "history"})
            proof = recalled.data["items"][0]["evidence"][0]
            start, end = proof["start_byte"], proof["end_byte"]
            self.assertEqual((start, end), (len(prefix.encode()), len((prefix + quote).encode())))
            version = "version:" + proof["version_id"]
            lookup = f"{version}:{start}:{end}"
            whole = await client.call_tool("fetch", {"id": version})
            self.assertEqual(whole.data["text"].encode(), body)
            result = await client.call_tool("fetch", {"id": lookup})
            self.assertEqual(result.data["text"], proof["quote"])
            self.assertEqual(result.data["text"].encode(), body[start:end])
            metadata = await client.call_tool("fetch", {"id": lookup, "metadata_only": True})
            self.assertEqual(metadata.data, {key: value for key, value in result.data.items() if key != "text"})
            for key in ("version_id", "path", "revision", "recorded_at", "url"):
                self.assertEqual(metadata.data[key], whole.data[key])
            page = await client.call_tool("fetch", {"id": lookup, "offset": 6, "max_chars": 2})
            self.assertEqual((page.data["text"], page.data["next_offset"]), ("の応", 8))
            with self.assertRaisesRegex(ToolError, "UTF-8 character boundaries"):
                await client.call_tool("fetch", {"id": f"{version}:1:{end}"})

    def test_model_memory_citations_are_marked_and_excluded_notes_are_not_scanned(self):
        people = self.root / "AI/Muse/memory/people"
        groups = self.root / "AI/Muse/memory/groups"
        people.mkdir(parents=True)
        groups.mkdir(parents=True)
        (people / "ada.md").write_text("peoplemarkerを記録。\n", encoding="utf-8")
        (groups / "team.md").write_text("groupmarkerを記録。\n", encoding="utf-8")
        (self.root / "AI/Muse/memory/2026-12-15.md").write_text("dailymarkerを記録。\n", encoding="utf-8")
        (self.root / "AI/Skills").mkdir(parents=True)
        (self.root / "AI/Skills/tool.md").write_text("skillmarkerを記録。\n", encoding="utf-8")
        self.note.write_text("plainmarkerを記録。\n", encoding="utf-8")
        self.ingest()
        people_hit = self.query("peoplemarker", mode="history")
        self.assertEqual(people_hit["result"], "ok")
        evidence = people_hit["items"][0]["evidence"][0]
        self.assertEqual(evidence["path"], "AI/Muse/memory/people/ada.md")
        self.assertEqual(evidence["source_type"], "model_generated")
        self.assertEqual(evidence["source_note"], "モデル生成。本人の申告ではない。")
        group_hit = self.query("groupmarker", mode="history")
        self.assertEqual(group_hit["items"][0]["evidence"][0]["source_type"], "model_generated")
        plain = self.query("plainmarker", mode="history")
        self.assertEqual(plain["result"], "ok")
        self.assertNotIn("source_type", plain["items"][0]["evidence"][0])
        self.assertEqual(self.query("dailymarker", mode="history")["result"], "no_evidence")
        self.assertEqual(self.query("skillmarker", mode="history")["result"], "no_evidence")

    def test_excluded_notes_drop_out_even_when_another_note_is_unreadable(self):
        daily = self.root / "AI" / "Muse" / "memory" / "2026-12-15.md"
        daily.parent.mkdir(parents=True)
        daily.write_text("dailymarkerを記録。\n", encoding="utf-8")
        with patch("vault.scan_excluded", return_value=False):
            self.ingest()
        self.assertEqual(self.query("dailymarker", mode="history")["result"], "ok")
        (self.root / "Damaged.md").write_bytes(b"\xff")
        self.note.unlink()
        self.assertEqual(self.ingest(), 1)
        self.assertEqual(self.query("dailymarker", mode="history")["result"], "no_evidence")
        with database(self.db, read_only=True) as conn:
            rows = [tuple(row) for row in conn.execute(
                "SELECT path, state FROM source_observations ORDER BY observed_at, rowid"
            )]
        self.assertIn(("AI/Muse/memory/2026-12-15.md", "missing"), rows)
        self.assertNotIn(("Model.md", "missing"), rows)

    def test_invalid_archived_byte_ranges(self):
        self.ingest()
        with database(self.db, read_only=True) as conn:
            version_id = conn.execute("SELECT version_id FROM source_versions").fetchone()[0]
            for bounds in ("-1:6", "3:3", "6:3", "0:9999", "1:3", "0:2", "0:x", "0", "0:3:6"):
                with self.subTest(bounds=bounds), self.assertRaises(VaultError):
                    archived_text(conn, f"version:{version_id}:{bounds}", "recall-test", False, None, None)
