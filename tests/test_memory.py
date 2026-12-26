import base64
import hashlib
import json
import os
import re
import sys
import time
import tempfile
import unittest
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock, patch

import httpx
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken, OAuthProxy
from fastmcp.server.auth.providers.github import GitHubTokenVerifier
from mcp.shared.auth import OAuthToken
from mcp.server.auth.provider import RefreshToken, TokenError

from backup import backup, restore
from recall_store import database
from server import OwnerTokenVerifier, ResilientOAuthProxy, build_app, make_tools, positive_int_env
from vault import Vault, VaultError


class VaultTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "memory"
        self.root.mkdir()
        self.vault = Vault(self.root)

    def test_protected_note_keeps_original_bytes(self):
        path = "事実.md"
        original = b"\xef\xbb\xbf---\r\npolicy: 'append-only' # owner approved\r\n---\r\nOriginal\r\n"
        (self.root / path).write_bytes(original)
        rev = self.vault.read(path)["revision"]
        with self.assertRaises(VaultError):
            self.vault.write(path, "replacement", rev)
        with self.assertRaises(VaultError):
            self.vault.move(path, "elsewhere.md", rev)
        with self.assertRaises(VaultError):
            self.vault.trash(path, rev)
        self.assertTrue(self.vault.read(path)["append_only"])
        self.vault.append(path, "訂正 2026-12-05", rev)
        self.assertEqual((self.root / path).read_bytes(), original + "\n\n訂正 2026-12-05".encode())
        with self.assertRaises(VaultError):
            self.vault.append(path, "retry", rev)
        with self.assertRaises(VaultError):
            self.vault.write("new.md", "---\npolicy: append-only\n---")
        unfinished = self.root / "unfinished.md"
        unfinished.write_text("---\npolicy: append-only", encoding="utf-8")
        with self.assertRaises(VaultError):
            self.vault.append("unfinished.md", "---", self.vault.read("unfinished.md")["revision"])

    def test_note_lifecycle_and_collision(self):
        first = self.vault.write("notes/メモ.md", "Hello World")
        with self.assertRaises(VaultError):
            self.vault.write("notes/メモ.md", "overlap")
        rev = self.vault.write("notes/メモ.md", "Hello Again", first["revision"])["revision"]
        self.assertEqual(self.vault.search("aGaIn")["results"][0]["id"], "notes/メモ.md")
        with self.assertRaises(VaultError):
            self.vault.trash("notes/メモ.md", first["revision"])
        self.vault.move("notes/メモ.md", "projects/メモ.md", rev)
        deleted = self.vault.trash("projects/メモ.md", rev)["trash_id"]
        self.assertEqual(self.vault.search("Hello")["results"], [])
        blocker = self.vault.write("projects/メモ.md", "keep")["revision"]
        with self.assertRaises(VaultError):
            self.vault.restore(deleted)
        self.vault.trash("projects/メモ.md", blocker)
        self.assertEqual(self.vault.restore(deleted)["revision"], rev)
        self.assertEqual(self.vault.read("projects/メモ.md")["text"], "Hello Again")

    def test_restricted_paths(self):
        for path in ("../x.md", "/x.md", "C:/x.md", r"..\x.md", ".git/a.md",
                     "nested/.memory-mcp/a.md", ".trash/a.md", "file.json", "a//b.md"):
            with self.subTest(path=path), self.assertRaises(VaultError):
                self.vault.write(path, "content")
        self.vault.write(".obsidian/note.md", "Markdown")
        self.assertEqual(self.vault.read(".obsidian/note.md")["text"], "Markdown")

    def test_hard_link_is_rejected(self):
        outside = self.root.parent / "outside.md"
        outside.write_text("outside", encoding="utf-8")
        (self.root / "link.md").hardlink_to(outside)
        with self.assertRaises(VaultError):
            self.vault.read("link.md")
        self.assertEqual(self.vault.search("outside")["results"], [])

    def test_unrelated_hard_link_rejected_when_twin_configured(self):
        outside = self.root.parent / "outside.md"
        outside.write_text("outside-token", encoding="utf-8")
        (self.root / "link.md").hardlink_to(outside)
        twin = self.root.parent / "agents-twin.md"
        twin.write_text("twin", encoding="utf-8")
        with patch.dict(os.environ, {"OBSIDIAN_AGENTS_TWIN": str(twin)}):
            with self.assertRaises(VaultError):
                self.vault.read("link.md")
            self.assertEqual(self.vault.search("outside-token")["results"], [])

    def test_agents_hard_link_readable_writable_and_shared(self):
        twin = self.root.parent / "agents-twin.md"
        original = "shared-agents-token-LONG"
        twin.write_text(original, encoding="utf-8")
        note = self.root / "AGENTS.md"
        note.hardlink_to(twin)
        inode = note.lstat().st_ino
        with patch.dict(os.environ, {"OBSIDIAN_AGENTS_TWIN": str(twin)}):
            self.assertEqual(self.vault.read("AGENTS.md")["text"], original)
            found = self.vault.search("shared-agents-token")["results"]
            self.assertEqual(found[0]["id"], "AGENTS.md")
            updated = "short"
            self.vault.write("AGENTS.md", updated, self.vault.read("AGENTS.md")["revision"])
            self.assertEqual(note.read_text(encoding="utf-8"), updated)
            self.assertEqual(twin.read_text(encoding="utf-8"), updated)
            self.assertEqual(note.lstat().st_ino, inode)
            self.assertEqual(twin.lstat().st_ino, inode)
            self.assertEqual(note.lstat().st_dev, twin.lstat().st_dev)
            self.assertEqual(note.lstat().st_nlink, 2)
            self.vault.append("AGENTS.md", "tail", self.vault.read("AGENTS.md")["revision"])
            expected = "short\n\ntail"
            self.assertEqual(note.read_text(encoding="utf-8"), expected)
            self.assertEqual(twin.read_text(encoding="utf-8"), expected)
            self.assertEqual(self.vault.read("AGENTS.md")["text"], expected)
            self.assertEqual(note.lstat().st_ino, inode)
            self.assertEqual(twin.lstat().st_ino, inode)
            self.assertEqual(note.lstat().st_nlink, 2)

    def test_plain_agents_note_keeps_replace_write(self):
        written = self.vault.write("AGENTS.md", "first")
        note = self.root / "AGENTS.md"
        inode = note.lstat().st_ino
        with patch.dict(os.environ, {"OBSIDIAN_AGENTS_TWIN": str(self.root.parent / "missing-twin.md")}):
            self.vault.write("AGENTS.md", "second", written["revision"])
        self.assertEqual(note.read_text(encoding="utf-8"), "second")
        self.assertNotEqual(note.lstat().st_ino, inode)
        self.assertEqual(note.lstat().st_nlink, 1)

    def test_agents_hard_link_with_third_name_is_rejected(self):
        twin = self.root.parent / "agents-twin.md"
        twin.write_text("shared-agents-token", encoding="utf-8")
        (self.root / "AGENTS.md").hardlink_to(twin)
        (self.root.parent / "third.md").hardlink_to(twin)
        self.assertEqual((self.root / "AGENTS.md").lstat().st_nlink, 3)
        with patch.dict(os.environ, {"OBSIDIAN_AGENTS_TWIN": str(twin)}):
            with self.assertRaises(VaultError):
                self.vault.read("AGENTS.md")
            self.assertEqual(self.vault.search("shared-agents-token")["results"], [])

    def test_other_path_hardlinked_to_twin_is_rejected(self):
        for rel in ("OTHER.md", "agents.md", "Foo/AGENTS.md"):
            with self.subTest(rel=rel):
                twin = self.root.parent / ("twin-" + rel.replace("/", "-"))
                twin.write_text("shared-agents-token", encoding="utf-8")
                target = self.root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.hardlink_to(twin)
                with patch.dict(os.environ, {"OBSIDIAN_AGENTS_TWIN": str(twin)}):
                    with self.assertRaises(VaultError):
                        self.vault.read(rel)
                    self.assertEqual(self.vault.search("shared-agents-token")["results"], [])
                target.unlink()

    def test_agents_hard_link_rejected_without_twin_env(self):
        twin = self.root.parent / "agents-twin.md"
        twin.write_text("shared-agents-token", encoding="utf-8")
        (self.root / "AGENTS.md").hardlink_to(twin)
        with patch.dict(os.environ, {"OBSIDIAN_AGENTS_TWIN": ""}):
            with self.assertRaises(VaultError):
                self.vault.read("AGENTS.md")
        with patch.dict(os.environ, {"OBSIDIAN_AGENTS_TWIN": "agents-twin.md"}):
            with self.assertRaises(VaultError):
                self.vault.read("AGENTS.md")
        with patch.dict(os.environ):
            os.environ.pop("OBSIDIAN_AGENTS_TWIN", None)
            with self.assertRaises(VaultError):
                self.vault.read("AGENTS.md")
            self.assertEqual(self.vault.search("shared-agents-token")["results"], [])

    def test_agents_hard_link_rejected_when_twin_missing_or_different(self):
        twin = self.root.parent / "agents-twin.md"
        twin.write_text("shared-agents-token", encoding="utf-8")
        (self.root / "AGENTS.md").hardlink_to(twin)
        other = self.root.parent / "other.md"
        other.write_text("different-inode", encoding="utf-8")
        missing = self.root.parent / "missing-twin.md"
        for label, configured in (("missing", missing), ("different", other)):
            with self.subTest(twin=label):
                with patch.dict(os.environ, {"OBSIDIAN_AGENTS_TWIN": str(configured)}):
                    with self.assertRaises(VaultError):
                        self.vault.read("AGENTS.md")
                    self.assertEqual(self.vault.search("shared-agents-token")["results"], [])

    @unittest.skipUnless(os.name == "posix" or os.getenv("TEST_WINDOWS_SYMLINKS"), "Symlink permission required")
    def test_agents_symlink_is_rejected(self):
        twin = self.root.parent / "agents-twin.md"
        twin.write_text("shared-agents-token", encoding="utf-8")
        (self.root / "AGENTS.md").symlink_to(twin)
        with patch.dict(os.environ, {"OBSIDIAN_AGENTS_TWIN": str(twin)}):
            with self.assertRaises(VaultError):
                self.vault.read("AGENTS.md")
            self.assertEqual(self.vault.search("shared-agents-token")["results"], [])
        real = self.root.parent / "real-agents.md"
        real.write_text("shared-agents-token", encoding="utf-8")
        (self.root / "AGENTS.md").unlink()
        (self.root / "AGENTS.md").hardlink_to(real)
        alias = self.root.parent / "twin-symlink"
        alias.symlink_to(real)
        with patch.dict(os.environ, {"OBSIDIAN_AGENTS_TWIN": str(alias)}):
            with self.assertRaises(VaultError):
                self.vault.read("AGENTS.md")

    @unittest.skipUnless(os.name == "posix" or os.getenv("TEST_WINDOWS_SYMLINKS"), "Symlink permission required")
    def test_directory_and_file_symlinks_are_rejected(self):
        outside = self.root.parent
        (outside / "outside.md").write_text("outside", encoding="utf-8")
        (self.root / "external").symlink_to(outside, target_is_directory=True)
        (self.root / "link.md").symlink_to(outside / "outside.md")
        for path in ("external/outside.md", "link.md"):
            with self.assertRaises(VaultError):
                self.vault.read(path)
        self.assertEqual(self.vault.search("outside")["results"], [])

    def test_backup_and_restore_includes_trash_and_attachments(self):
        deleted = self.vault.trash("trash.md", self.vault.write("trash.md", "recover")["revision"])
        (self.root / "image.png").write_bytes(b"image")
        (self.root / ".obsidian").mkdir()
        (self.root / ".obsidian" / "app.json").write_text("{}", encoding="utf-8")
        backups = self.root.parent / "backups"
        backups.mkdir()
        old = backups / "memory-20200101T000000Z-old.tar.gz"
        old.touch()
        os.utime(old, (0, 0))
        archive = backup(self.root, backups)
        self.assertFalse(old.exists())
        restored = restore(archive, self.root.parent / "restored")
        self.assertEqual((restored / "image.png").read_bytes(), b"image")
        self.assertEqual((restored / ".obsidian" / "app.json").read_text(), "{}")
        restored_vault = Vault(restored)
        restored_vault.restore(deleted["trash_id"])
        self.assertEqual(restored_vault.read("trash.md")["text"], "recover")
        with self.assertRaises(FileExistsError):
            restore(archive, restored)


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    def resilient_proxy_for_test(self, grace=120):
        proxy = object.__new__(ResilientOAuthProxy)
        proxy.refresh_replay_grace_seconds = grace
        proxy.retry_attempts = 3
        proxy.retry_backoff_seconds = 0
        proxy.replay_cache_maxsize = 256
        proxy._replay_cache = OrderedDict()
        proxy._client_locks = OrderedDict()
        proxy._lock_cache_maxsize = 256
        proxy._sleep = AsyncMock()
        proxy._logger = __import__("logging").getLogger(__name__)
        return proxy

    async def test_refresh_replay_grace_and_client_isolation(self):
        proxy = self.resilient_proxy_for_test()
        client = SimpleNamespace(client_id="client-a")
        other = SimpleNamespace(client_id="client-b")
        issued = OAuthToken(access_token="new-access", refresh_token="new-refresh",
                            expires_in=7776000, scope="read:user")
        refresh = RefreshToken(token="old-refresh", client_id="client-a",
                               scopes=["read:user"], expires_at=2000000000)
        key = proxy._replay_key("client-a", "old-refresh")
        proxy._replay_cache[key] = {
            "client_id": "client-a", "token": issued,
            "scopes": ["read:user"], "expires_at": time.monotonic() + 120,
        }

        loaded = await proxy.load_refresh_token(client, "old-refresh")
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.scopes, ["read:user"])
        with patch.object(OAuthProxy, "exchange_refresh_token", new_callable=AsyncMock) as upstream_exchange:
            replayed = await proxy.exchange_refresh_token(client, refresh, ["read:user"])
        self.assertEqual(replayed.model_dump(), issued.model_dump())
        upstream_exchange.assert_not_awaited()
        replayed.access_token = "mutated"
        self.assertEqual(proxy._replay_cache[key]["token"].access_token, "new-access")

        with patch.object(OAuthProxy, "load_refresh_token", new_callable=AsyncMock,
                          return_value=None) as upstream_load:
            self.assertIsNone(await proxy.load_refresh_token(other, "old-refresh"))
            upstream_load.assert_awaited_once()

    async def test_refresh_replay_expires(self):
        proxy = self.resilient_proxy_for_test()
        client = SimpleNamespace(client_id="client-a")
        refresh = RefreshToken(token="old-refresh", client_id="client-a",
                               scopes=["read:user"], expires_at=2000000000)
        key = proxy._replay_key("client-a", "old-refresh")
        proxy._replay_cache[key] = {
            "client_id": "client-a", "token": OAuthToken(
                access_token="new-access", refresh_token="new-refresh",
                expires_in=7776000, scope="read:user",
            ), "scopes": ["read:user"], "expires_at": time.monotonic() - 1,
        }
        with patch.object(OAuthProxy, "load_refresh_token", new_callable=AsyncMock,
                          return_value=None) as upstream_load:
            self.assertIsNone(await proxy.load_refresh_token(client, "old-refresh"))
            upstream_load.assert_awaited_once()
        self.assertNotIn(key, proxy._replay_cache)

        sentinel = TokenError("invalid_grant", "expired replay must fall through")
        with patch.object(OAuthProxy, "exchange_refresh_token", new_callable=AsyncMock,
                          side_effect=sentinel) as upstream_exchange:
            with self.assertRaises(TokenError):
                await proxy.exchange_refresh_token(client, refresh, ["read:user"])
        upstream_exchange.assert_awaited_once()

    async def test_refresh_transient_retries_and_succeeds(self):
        proxy = self.resilient_proxy_for_test()
        client = SimpleNamespace(client_id="client-a")
        refresh = RefreshToken(token="old-refresh", client_id="client-a",
                               scopes=["read:user"], expires_at=2000000000)
        issued = OAuthToken(access_token="new-access", refresh_token="new-refresh",
                            expires_in=7776000, scope="read:user")
        request = httpx.Request("POST", "https://github.com/login/oauth/access_token")
        network_error = httpx.ConnectError("temporary", request=request)
        failed = TokenError("invalid_grant", "Upstream refresh failed")

        async def transient_then_success(*args, **kwargs):
            if transient_then_success.calls == 0:
                transient_then_success.calls += 1
                raise failed from network_error
            transient_then_success.calls += 1
            return issued
        transient_then_success.calls = 0
        with patch.object(OAuthProxy, "exchange_refresh_token", new_callable=AsyncMock,
                          side_effect=transient_then_success) as upstream:
            result = await proxy.exchange_refresh_token(client, refresh, ["read:user"])
        self.assertEqual(result.access_token, "new-access")
        self.assertEqual(upstream.await_count, 2)

    async def test_refresh_permanent_error_is_not_retried(self):
        proxy = self.resilient_proxy_for_test()
        client = SimpleNamespace(client_id="client-a")
        refresh = RefreshToken(token="old-refresh", client_id="client-a",
                               scopes=["read:user"], expires_at=2000000000)
        request = httpx.Request("POST", "https://github.com/login/oauth/access_token")
        response = httpx.Response(400, request=request)
        http_error = httpx.HTTPStatusError("invalid grant", request=request, response=response)
        failed = TokenError("invalid_grant", "Upstream refresh failed")

        async def permanent(*args, **kwargs):
            raise failed from http_error
        with patch.object(OAuthProxy, "exchange_refresh_token",
                          new_callable=AsyncMock, side_effect=permanent) as upstream:
            with self.assertRaises(TokenError):
                await proxy.exchange_refresh_token(client, refresh, ["read:user"])
        self.assertEqual(upstream.await_count, 1)

    async def test_refresh_http_5xx_retries_and_succeeds(self):
        proxy = self.resilient_proxy_for_test()
        client = SimpleNamespace(client_id="client-a")
        refresh = RefreshToken(token="old-refresh", client_id="client-a",
                               scopes=["read:user"], expires_at=2000000000)
        issued = OAuthToken(access_token="new-access", refresh_token="new-refresh",
                            expires_in=7776000, scope="read:user")
        request = httpx.Request("POST", "https://github.com/login/oauth/access_token")
        response = httpx.Response(503, request=request)
        http_error = httpx.HTTPStatusError("unavailable", request=request, response=response)
        failed = TokenError("invalid_grant", "Upstream refresh failed")

        async def transient_5xx_then_success(*args, **kwargs):
            if transient_5xx_then_success.calls == 0:
                transient_5xx_then_success.calls += 1
                raise failed from http_error
            return issued
        transient_5xx_then_success.calls = 0
        with patch.object(OAuthProxy, "exchange_refresh_token", new_callable=AsyncMock,
                          side_effect=transient_5xx_then_success) as upstream:
            result = await proxy.exchange_refresh_token(client, refresh, ["read:user"])
        self.assertEqual(result.access_token, "new-access")
        self.assertEqual(upstream.await_count, 2)

    async def test_refresh_retries_exhausted(self):
        proxy = self.resilient_proxy_for_test()
        client = SimpleNamespace(client_id="client-a")
        refresh = RefreshToken(token="old-refresh", client_id="client-a",
                               scopes=["read:user"], expires_at=2000000000)
        request = httpx.Request("POST", "https://github.com/login/oauth/access_token")
        network_error = httpx.ReadTimeout("timeout", request=request)
        failed = TokenError("invalid_grant", "Upstream refresh failed")

        async def exhausted(*args, **kwargs):
            raise failed from network_error
        with patch.object(OAuthProxy, "exchange_refresh_token", new_callable=AsyncMock,
                          side_effect=exhausted) as upstream:
            with self.assertRaises(TokenError):
                await proxy.exchange_refresh_token(client, refresh, ["read:user"])
        self.assertEqual(upstream.await_count, 3)

    def test_access_expiry_env_and_verifier_ttl(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(positive_int_env("MCP_ACCESS_TOKEN_EXPIRY_SECONDS", 7776000), 7776000)
        with patch.dict(os.environ, {"MCP_ACCESS_TOKEN_EXPIRY_SECONDS": "42"}, clear=True):
            self.assertEqual(positive_int_env("MCP_ACCESS_TOKEN_EXPIRY_SECONDS", 7776000), 42)
        with patch.dict(os.environ, {"MCP_ACCESS_TOKEN_EXPIRY_SECONDS": "0"}, clear=True):
            with self.assertRaisesRegex(ValueError, "MCP_ACCESS_TOKEN_EXPIRY_SECONDS"):
                positive_int_env("MCP_ACCESS_TOKEN_EXPIRY_SECONDS", 7776000)
        self.assertEqual(OwnerTokenVerifier("123")._cache._ttl, 300)

    def test_http_requires_github_oauth_credentials(self):
        for key in ("GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET"):
            with self.subTest(key=key), patch.dict(os.environ, {
                "GITHUB_CLIENT_ID": "fixture",
                "GITHUB_CLIENT_SECRET": "fixture",
                key: "  ",
            }, clear=True), self.assertRaisesRegex(ValueError, key):
                build_app()

    async def test_local_stdio_entry_point(self):
        with tempfile.TemporaryDirectory() as root:
            vault_path = Path(root) / "個人 メモ"
            vault_path.mkdir()
            (vault_path / "テスト.md").write_text("日本語", encoding="utf-8")
            script = Path(__file__).resolve().parents[1] / "server.py"
            transport = StdioTransport(
                command=sys.executable,
                args=[str(script), "--stdio", str(vault_path)],
                env={"OBSIDIAN_VAULT_NAME": ""},
            )
            async with Client(transport) as client:
                found = await client.call_tool("search", {"query": "日本語"})
                self.assertEqual(found.data["results"][0]["id"], "テスト.md")
                read = await client.call_tool("fetch", {"id": "テスト.md"})
                self.assertEqual(parse_qs(urlsplit(read.data["url"]).query)["vault"], [vault_path.name])
                await client.call_tool("write_note", {"path": "new.md", "text": "追記用"})
            self.assertEqual((vault_path / "new.md").read_text(encoding="utf-8"), "追記用")

    async def test_tools_over_mcp(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"OBSIDIAN_VAULT_NAME": "memory"}):
            async with Client(make_tools(Vault(root), None)) as client:
                self.assertEqual({tool.name for tool in await client.list_tools()}, {
                    "search", "fetch", "write_note", "append_note", "move_note",
                    "trash_note", "restore_note",
                })
                await client.call_tool("write_note", {"path": "test.md", "text": "日本語"})
                found = await client.call_tool("search", {"query": "日本"})
                self.assertEqual(found.data["results"][0]["id"], "test.md")
                read = await client.call_tool("fetch", {"id": "test.md"})
                self.assertEqual(read.data["text"], "日本語")
                metadata = await client.call_tool("fetch", {"id": "test.md", "metadata_only": True})
                self.assertNotIn("text", metadata.data)
                self.assertEqual(metadata.data["revision"], read.data["revision"])
                page = await client.call_tool("fetch", {"id": "test.md", "max_chars": 2})
                self.assertEqual((page.data["text"], page.data["next_offset"]), ("日本", 2))
                tail = await client.call_tool("fetch", {"id": "test.md", "offset": 2})
                self.assertEqual((tail.data["text"], tail.data["next_offset"]), ("語", None))
                excerpt = await client.call_tool("search", {"query": "日本", "include_snippets": True})
                self.assertNotIn("snippet", found.data["results"][0])
                self.assertEqual(excerpt.data["results"][0]["snippet"], "日本語")
                await client.call_tool("append_note", {
                    "path": "test.md", "text": "追記", "expected_revision": metadata.data["revision"],
                })
                with self.assertRaises(ToolError):
                    await client.call_tool("trash_note", {"path": "test.md", "expected_revision": "stale"})

    async def test_owner_check_rejects_other_github_users(self):
        auth = OwnerTokenVerifier("123")
        with patch.object(GitHubTokenVerifier, "verify_token", new_callable=AsyncMock) as upstream:
            upstream.return_value = AccessToken(token="fixture", client_id="fixture", scopes=["read:user"],
                                                claims={"sub": "456", "login": "similar-name"})
            self.assertIsNone(await auth.verify_token("fixture"))
            upstream.return_value.claims["sub"] = "123"
            self.assertIsNotNone(await auth.verify_token("fixture"))

    async def test_http_metadata_and_unauthenticated_requests(self):
        origin = "https://memory.example.net"
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {
            "VAULT_PATH": root, "PUBLIC_BASE_URL": origin,
            "MCP_RECALL_DB": str(Path(root) / "recall.sqlite"),
            "MCP_HTTP_STATELESS": "1", "MCP_HTTP_JSON_RESPONSE": "1",
            "MCP_HTTP_TRANSPORT": "http",
            "GITHUB_OWNER_ID": "123", "GITHUB_CLIENT_ID": "fixture",
            "GITHUB_CLIENT_SECRET": "fixture", "MCP_SIGNING_KEY": "a" * 64,
            "MCP_CLIENT_REDIRECT_URIS": json.dumps([
                "https://chatgpt.com/connector_platform_oauth_redirect",
                "https://chatgpt.com/connector/oauth/*",
                "https://claude.ai/api/mcp/auth_callback",
                "https://oauth-redirect.googleusercontent.com/r/*",
                "https://oauth-redirect.googleusercontent.com/a/*",
                "https://oauth-redirect-sandbox.googleusercontent.com/r/*",
                "https://oauth-redirect-sandbox.googleusercontent.com/a/*",
                "https://oauth-redirect-test.googleusercontent.com/r/*",
                "https://oauth-redirect-test.googleusercontent.com/a/*",
                "http://127.0.0.1:*",
                "https://vscode.dev/redirect",
                "https://insiders.vscode.dev/redirect",
            ]),
        }):
            from fastmcp import settings

            with database(Path(root) / "recall.sqlite"):
                pass
            with patch.object(settings, "home", Path(root) / "oauth"):
                app = build_app()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client:
                response = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                self.assertEqual(response.status_code, 401)
                self.assertIn("/.well-known/oauth-protected-resource/mcp", response.headers["www-authenticate"])
                response = await client.post("/mcp", headers={"Authorization": "Bearer invalid"})
                self.assertEqual(response.status_code, 401)
                protected = await client.get("/.well-known/oauth-protected-resource/mcp")
                self.assertEqual(protected.json()["resource"], origin + "/mcp")
                metadata = await client.get("/.well-known/oauth-authorization-server")
                self.assertIn("S256", metadata.json()["code_challenge_methods_supported"])
                registration = metadata.json()["registration_endpoint"]
                registration_options = {
                    "token_endpoint_auth_method": "none",
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                }
                for redirect_uri in (
                    "https://claude.ai/api/mcp/auth_callback",
                    "https://chatgpt.com/connector_platform_oauth_redirect",
                    "https://chatgpt.com/connector/oauth/test",
                ):
                    with self.subTest(redirect_uri=redirect_uri):
                        response = await client.post(registration, json={
                            **registration_options, "redirect_uris": [redirect_uri],
                        })
                        self.assertEqual(response.status_code, 201, response.text)
                google_redirects = [
                    f"https://oauth-redirect{suffix}.googleusercontent.com/{path}/user_bound_custom-mcp-fixture"
                    for path in ("r", "a") for suffix in ("", "-sandbox", "-test")
                ]
                google_registration = {
                    **registration_options,
                    "client_name": "Google",
                    "token_endpoint_auth_method": "client_secret_post",
                    "redirect_uris": google_redirects,
                }
                google = await client.post(registration, json=google_registration)
                self.assertEqual(google.status_code, 201, google.text)
                self.assertEqual(google.json()["redirect_uris"], google_redirects)
                mixed_redirects = await client.post(registration, json={
                    **google_registration, "redirect_uris": [*google_redirects, "https://example.org/cb"],
                })
                self.assertEqual(mixed_redirects.status_code, 400)
                self.assertEqual(mixed_redirects.json()["error"], "invalid_redirect_uri")
                for redirect_uri in (
                    "https://example.org/cb",
                    "https://claude.ai/api/mcp/other_callback",
                    "https://oauth-redirect.googleusercontent.com/other/test",
                    "https://vscode.dev/other_callback",
                    "http://127.0.0.1.example.org:33418/",
                ):
                    with self.subTest(redirect_uri=redirect_uri):
                        response = await client.post(registration, json={
                            **registration_options, "redirect_uris": [redirect_uri],
                        })
                        self.assertGreaterEqual(response.status_code, 400)
                invalid_host = await client.get("/.well-known/oauth-authorization-server", headers={"Host": "other.test"})
                self.assertEqual(invalid_host.status_code, 400)

                # VS Code registers these URLs together and can choose a different loopback port at runtime.
                vscode_redirects = [
                    "https://insiders.vscode.dev/redirect",
                    "https://vscode.dev/redirect",
                    "http://127.0.0.1/",
                    "http://127.0.0.1:33418/",
                ]
                allowed = await client.post(registration, json={
                    **registration_options, "application_type": "native", "redirect_uris": vscode_redirects,
                })
                self.assertEqual(allowed.status_code, 201, allowed.text)
                self.assertEqual(allowed.json()["redirect_uris"], vscode_redirects)
                client_id = allowed.json()["client_id"]
                # Complete the client-side PKCE flow with only GitHub's network calls mocked.
                callback = "http://127.0.0.1:51234/"
                proof = "local-test-code-verifier-" + "v" * 43
                challenge = base64.urlsafe_b64encode(hashlib.sha256(proof.encode()).digest())
                authorization = await client.get(metadata.json()["authorization_endpoint"], params={
                    "client_id": client_id, "redirect_uri": callback, "response_type": "code",
                    "state": "client-state", "scope": "read:user", "resource": origin + "/mcp",
                    "code_challenge": challenge.decode().rstrip("="), "code_challenge_method": "S256",
                })
                consent_url = authorization.headers["location"]
                consent = await client.get(consent_url)
                fields = dict(re.findall(r'name="(txn_id|csrf_token)" value="([^"]+)"', consent.text))
                approved = await client.post(consent_url, data={**fields, "action": "approve"})
                github_state = parse_qs(urlsplit(approved.headers["location"]).query)["state"][0]

                @asynccontextmanager
                async def mock_upstream(_):
                    yield SimpleNamespace(fetch_token=AsyncMock(return_value={
                        "access_token": "github-fixture", "token_type": "bearer", "scope": "read:user",
                    }))

                with patch.object(OAuthProxy, "_upstream_oauth_client", mock_upstream):
                    github_callback = await client.get("/auth/callback", params={
                        "code": "fixture", "state": github_state,
                    })
                self.assertEqual(github_callback.status_code, 302, github_callback.text)
                self.assertEqual(github_callback.headers["location"].split("?", 1)[0], callback)
                callback_params = parse_qs(urlsplit(github_callback.headers["location"]).query)
                self.assertEqual(callback_params["state"], ["client-state"])
                token = await client.post(metadata.json()["token_endpoint"], data={
                    "client_id": client_id, "redirect_uri": callback, "grant_type": "authorization_code",
                    "code": callback_params["code"][0], "code_verifier": proof, "resource": origin + "/mcp",
                })
                self.assertEqual(token.status_code, 200, token.text)
                access_token = token.json()["access_token"]
                headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json, text/event-stream"}
                call = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {
                    "name": "write_note", "arguments": {"path": "verified.md", "text": "日本語"},
                }}
                async with app.app.router.lifespan_context(app.app):
                    with patch.object(GitHubTokenVerifier, "verify_token", new_callable=AsyncMock) as upstream:
                        upstream.return_value = AccessToken(
                            token="github-fixture", client_id="123", scopes=["read:user"], claims={"sub": "999"},
                        )
                        denied = await client.post("/mcp", json=call, headers=headers)
                        self.assertEqual(denied.status_code, 401)
                        self.assertFalse((Path(root) / "verified.md").exists())
                        upstream.return_value.claims["sub"] = "123"
                        accepted = await client.post("/mcp", json=call, headers=headers)
                        self.assertEqual(accepted.status_code, 200, accepted.text)
                        self.assertEqual((Path(root) / "verified.md").read_text(encoding="utf-8"), "日本語")
                        tools = await client.post("/mcp", headers=headers, json={
                            "jsonrpc": "2.0", "id": 8, "method": "tools/list",
                        })
                        self.assertEqual(tools.status_code, 200, tools.text)
                        self.assertIn("recall", {tool["name"] for tool in tools.json()["result"]["tools"]})
                        recalled = await client.post("/mcp", headers=headers, json={
                            "jsonrpc": "2.0", "id": 9, "method": "tools/call",
                            "params": {"name": "recall", "arguments": {"query": "Beaconの応答は確認済みですか？"}},
                        })
                        self.assertEqual(recalled.status_code, 200, recalled.text)
                        self.assertEqual(recalled.json()["result"]["structuredContent"]["result"], "no_evidence")
