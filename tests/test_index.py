import json
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from fastmcp import Client
from fastmcp.exceptions import ToolError

from index import build_index, write_index
from server import make_tools
from vault import Vault


class IndexTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "vault"
        self.root.mkdir()
        (self.root / "Profile" / "Archive").mkdir(parents=True)
        (self.root / "Empty").mkdir()
        self.out = self.root.parent / "index.json"
        self.career = (
            "## Skills\n# Tâches\n### 日本語\n# Second title\n"
            "[[Profile]] [[Archive/Profile.md#Bio|here]] [[Missing|alias]] [[Missing]] "
            "[[Damaged]] [[#Skills]] ![[photo.png]] [[https://example.org]]\n"
        ).encode()
        (self.root / "Profile" / "Career.md").write_bytes(self.career)
        (self.root / "Profile" / "Archive" / "Profile.md").write_text("## Bio\n", encoding="utf-8")
        (self.root / "Damaged.md").write_bytes(b"\xff")
        self.memory = self.root / "MEMORY.md"
        self.memory.write_text(
            '# Memory\n```json\n{"routes": [{"sources": ["Profile/Career", "Profile/OLD.md"],'
            ' "prefixes": ["Profile/", "Empty", "Gone/"]}]}\n```\n', encoding="utf-8",
        )

    def test_index_schema_and_links(self):
        result = build_index(self.root)
        self.assertEqual(result["schema_version"], 1)
        stamp = datetime.fromisoformat(result["generated_at"])
        self.assertEqual(stamp.tzinfo, UTC)
        self.assertEqual(result["generated_at"], stamp.isoformat(timespec="microseconds"))
        self.assertEqual(result["collections"], [{"path": "Empty/", "notes": 0}, {"path": "Profile/", "notes": 2}])
        self.assertEqual([note["path"] for note in result["notes"]],
                         ["MEMORY.md", "Profile/Archive/Profile.md", "Profile/Career.md"])
        self.assertEqual(result["notes"][1]["title"], "Profile")
        self.assertEqual(result["notes"][2], {
            "path": "Profile/Career.md", "title": "Tâches", "headings": ["Skills", "Tâches", "日本語", "Second title"],
            "links": ["Archive/Profile.md", "Damaged", "Missing", "Profile", "https://example.org", "photo.png"],
            "bytes": len(self.career),
        })
        self.assertEqual(result["dangling_links"], [
            {"from": "Profile/Career.md", "target": "Archive/Profile.md"},
            {"from": "Profile/Career.md", "target": "Missing"},
        ])
        self.assertEqual(result["stale_routes"], [{"source": "Gone/"}, {"source": "Profile/OLD.md"}])
        self.assertEqual(result["totals"], {
            "notes": 3, "collections": 2, "dangling_links": 2, "stale_routes": 2, "unreadable": 1,
        })

    def test_table_wikilink_with_escaped_pipe(self):
        (self.root / "Profile" / "Deep.md").write_text("# Deep\n", encoding="utf-8")
        (self.root / "Profile" / "Career.md").write_text(
            "| Note |\n| --- |\n| [[Profile/Deep\\|alias]] |\n", encoding="utf-8",
        )
        result = build_index(self.root)
        career = next(note for note in result["notes"] if note["path"] == "Profile/Career.md")
        self.assertEqual(career["links"], ["Profile/Deep"])
        self.assertEqual(result["dangling_links"], [])

    def test_index_ignores_code(self):
        (self.root / "Profile" / "Career.md").write_text(
            "```json\n# Fenced title\n[[JSON example]]\n```\n"
            "# Career\n"
            "`[[Inline example]]` and `` `[[Double backtick example]]` ``\n"
            "~~~\n## Fenced heading\n[[Tilde example]]\n~~~\n"
            "```\n[[Plain fenced example]]\n```\n"
            "## Bio\n[[Profile/Archive/Profile.md#Bio|here]]\n",
            encoding="utf-8",
        )
        result = build_index(self.root)
        career = next(note for note in result["notes"] if note["path"] == "Profile/Career.md")
        self.assertEqual(career["title"], "Career")
        self.assertEqual(career["headings"], ["Career", "Bio"])
        self.assertEqual(career["links"], ["Profile/Archive/Profile.md"])
        self.assertEqual(result["dangling_links"], [])

    def test_malformed_routes_and_atomic_write(self):
        for content in ('```json\n{\n```\n', '```json\n{"routes": [{"sources": "missing"}]}\n```\n',
                        '```json\n{"routes": []}\n'):
            with self.subTest(content=content):
                self.memory.write_text(content, encoding="utf-8")
                write_index(self.root, self.out)
                result = json.loads(self.out.read_text(encoding="utf-8"))
                self.assertIsNone(result["stale_routes"])
                self.assertEqual(result["totals"]["stale_routes"], 0)
        self.assertEqual(list(self.out.parent.glob(".memory-mcp-*")), [])

    def test_cli_build_ingest_and_sync(self):
        scripts = Path(__file__).resolve().parents[1]
        (self.root / "Damaged.md").unlink()
        db = self.out.with_name("recall.sqlite")
        subprocess.run([sys.executable, str(scripts / "index.py"), "build", str(self.root),
                        "--out", str(self.out)], check=True, capture_output=True)
        self.assertTrue(self.out.is_file())
        for command in ("ingest", "sync"):
            with self.subTest(command=command):
                self.out.unlink()
                process = subprocess.run([sys.executable, str(scripts / "recall_store.py"), "--db", str(db),
                                          command, str(self.root)], check=True, capture_output=True)
                self.assertEqual(json.loads(process.stdout), {"scanned_notes": 3, "scan_errors": 0})
                self.assertEqual(json.loads(self.out.read_text(encoding="utf-8"))["totals"]["notes"], 3)

    async def test_mcp_index_summary_filters_and_errors(self):
        write_index(self.root, self.out)
        async with Client(make_tools(Vault(self.root), index_path=self.out)) as client:
            tool = next(tool for tool in await client.list_tools() if tool.name == "index")
            self.assertTrue(tool.annotations.readOnlyHint)
            self.assertFalse(tool.annotations.openWorldHint)
            summary = await client.call_tool("index", {})
            self.assertEqual(set(summary.data), {"generated_at", "collections", "totals", "dangling_links",
                                                 "stale_routes"})
            filtered = await client.call_tool("index", {"query": "SKILLS", "collection": "Profile/"})
            self.assertEqual(filtered.data, {
                "notes": [{"path": "Profile/Career.md", "title": "Tâches",
                           "headings": ["Skills", "Tâches", "日本語", "Second title"]}],
                "truncated": False,
            })
            page = await client.call_tool("index", {"collection": "Profile", "limit": 1})
            self.assertTrue(page.data["truncated"])
            self.assertEqual(page.data["notes"][0]["path"], "Profile/Archive/Profile.md")
            with self.assertRaisesRegex(ToolError, "Provide a limit"):
                await client.call_tool("index", {"limit": 0})
            self.out.unlink()
            with self.assertRaisesRegex(ToolError, "Vault index is unavailable."):
                await client.call_tool("index", {})

    def test_path_links_do_not_match_by_basename_only(self):
        (self.root / "Notes").mkdir()
        (self.root / "Notes" / "Same.md").write_text("# Same\n", encoding="utf-8")
        (self.root / "Elsewhere.md").write_text(
            "[[Same]] [[Notes/Same.md]] [[Other/Same.md]]\n", encoding="utf-8",
        )
        result = build_index(self.root)
        dangling = [item["target"] for item in result["dangling_links"] if item["from"] == "Elsewhere.md"]
        self.assertEqual(dangling, ["Other/Same.md"])

    def test_unreadable_notes_are_counted_and_not_indexed(self):
        (self.root / "Huge.md").write_bytes(b"a" * (1024 * 1024 + 1))
        result = build_index(self.root)
        self.assertEqual(result["totals"]["unreadable"], 2)
        self.assertNotIn("Huge.md", [note["path"] for note in result["notes"]])
        self.assertNotIn("Damaged.md", [note["path"] for note in result["notes"]])
        self.assertFalse(any(item["target"] == "Huge" for item in result["dangling_links"]))

    def test_scan_exclusions_skip_search_and_index_but_not_fetch(self):
        files = {
            "AI/Skills/tool.md": "skillmarker unique",
            "AI/skill-backups/old.md": "backupmarker unique",
            "AI/Muse/memory/2026-12-15.md": "dailymarker unique",
            "AI/Muse/memory/20notes.md": "prefixmarker unique",
            "AI/Muse/dreams/night.md": "dreammarker unique",
            "AI/Muse/PROACTIVE_PREFERENCES.md": "prefmarker unique",
            "AI/Muse/HEARTBEAT.md": "beatmarker unique",
            "AI/Muse/memory/people/ada.md": "peoplemarker unique",
            "AI/Muse/memory/groups/team.md": "groupmarker unique",
            "AI/Muse/memory/people/2026-12-15.md": "nesteddatemarker unique",
            "AI/Muse/memory/not-a-daily.md": "keptmarker unique",
            "AI/Muse/MEMORY.md": "musememorymarker unique",
            "Visible.md": "[[AI/Muse/HEARTBEAT]] [[HEARTBEAT]] [[AI/Skills/tool]]\n",
        }
        for path, text in files.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        vault = Vault(self.root)
        for token in ("skillmarker", "backupmarker", "dailymarker", "prefixmarker",
                      "dreammarker", "prefmarker", "beatmarker"):
            self.assertEqual(vault.search(token)["results"], [])
        for token, path in (
            ("peoplemarker", "AI/Muse/memory/people/ada.md"),
            ("groupmarker", "AI/Muse/memory/groups/team.md"),
            ("nesteddatemarker", "AI/Muse/memory/people/2026-12-15.md"),
            ("keptmarker", "AI/Muse/memory/not-a-daily.md"),
            ("musememorymarker", "AI/Muse/MEMORY.md"),
        ):
            self.assertEqual([item["id"] for item in vault.search(token)["results"]], [path])
        self.assertEqual(vault.read("AI/Muse/HEARTBEAT.md")["text"], "beatmarker unique")
        self.assertEqual(vault.read("AI/Skills/tool.md")["text"], "skillmarker unique")
        result = build_index(self.root)
        indexed = {note["path"] for note in result["notes"]}
        for path in (
            "AI/Skills/tool.md", "AI/skill-backups/old.md", "AI/Muse/memory/2026-12-15.md",
            "AI/Muse/memory/20notes.md", "AI/Muse/dreams/night.md",
            "AI/Muse/PROACTIVE_PREFERENCES.md", "AI/Muse/HEARTBEAT.md",
        ):
            self.assertNotIn(path, indexed)
        for path in (
            "AI/Muse/memory/people/ada.md", "AI/Muse/memory/groups/team.md",
            "AI/Muse/memory/people/2026-12-15.md", "AI/Muse/memory/not-a-daily.md",
            "AI/Muse/MEMORY.md", "Visible.md",
        ):
            self.assertIn(path, indexed)
        self.assertFalse(any(item["from"] == "Visible.md" for item in result["dangling_links"]))
