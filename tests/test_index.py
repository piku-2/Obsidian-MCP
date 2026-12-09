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
        self.assertEqual(result["dangling_links"], [{"from": "Profile/Career.md", "target": "Missing"}])
        self.assertEqual(result["stale_routes"], [{"source": "Gone/"}, {"source": "Profile/OLD.md"}])
        self.assertEqual(result["totals"], {"notes": 3, "collections": 2, "dangling_links": 1, "stale_routes": 2})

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
            "## Bio\n[[Archive/Profile.md#Bio|here]]\n",
            encoding="utf-8",
        )
        result = build_index(self.root)
        career = next(note for note in result["notes"] if note["path"] == "Profile/Career.md")
        self.assertEqual(career["title"], "Career")
        self.assertEqual(career["headings"], ["Career", "Bio"])
        self.assertEqual(career["links"], ["Archive/Profile.md"])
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
