"""Exercise document downloads through authenticated MCP HTTP with synthetic TDLib data."""
import base64
import unittest
from unittest.mock import patch

import anyio
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, EmbeddedResource
from starlette.testclient import TestClient

from telegram_reader.__main__ import LivePolicyTools
from telegram_reader.server import create_http_app, create_server
from telegram_reader.tools import MAX_DOCUMENT_BYTES
import test_tools as fixtures
from test_server import Auth, CONFIG, LEGACY_VERSION
from test_tools import CHAT, FakeClient, grant, message


class DocumentWireTests(unittest.TestCase):
    def setUp(self):
        self.tdlib = FakeClient()
        self.policy = {"allowed_chats": {CHAT: grant()}}
        self.enterContext(patch("telegram_reader.__main__.load", return_value=self.policy))
        server = create_server(LivePolicyTools(self.tdlib, "unused"))
        self.app = create_http_app(CONFIG, server, Auth())
        self.client = None
        self.file = {"@type": "file", "id": 47, "size": 0, "local": {"can_be_downloaded": True}}
        self.filename = "Синтетический снимок №1.jpg"
        self.message = message(123, can_be_saved=True, content={
            "@type": "messageDocument", "document": {
                "@type": "document", "document": self.file,
                "file_name": self.filename, "mime_type": "image/jpeg",
            },
        })
        self.tdlib.responses.update(getMessage=self.message,
                                    cancelDownloadFile={"@type": "ok"}, deleteFile={"@type": "ok"})

    def rpc(self, method, params=None, *, token="good"):
        if self.client is None:
            self.client = self.enterContext(TestClient(self.app, base_url=CONFIG["public_url"]))
        request = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            request["params"] = params
        return self.client.post("/mcp", json=request, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": LEGACY_VERSION,
        })

    def download(self, chat_id=CHAT, **kwargs):
        return self.rpc("tools/call", {"name": "telegram_get_document",
                                       "arguments": {"chat_id": chat_id, "message_id": "123"}}, **kwargs)

    def result(self, response):
        self.assertEqual(response.status_code, 200)
        return CallToolResult.model_validate(response.json()["result"])

    def assert_tool_error(self, expected, **kwargs):
        result = self.result(self.download(**kwargs))
        self.assertTrue(result.is_error)
        self.assertEqual(result.structured_content["error"], expected)
        self.assertEqual([block.type for block in result.content], ["text"])

    def provide_bytes(self, data):
        self.file["size"] = len(data)
        self.tdlib.responses.update(
            downloadFile={**self.file, "local": {"is_downloading_completed": True}},
            readFilePart={"@type": "data", "data": base64.b64encode(data).decode("ascii")},
        )

    def test_original_jpeg_name_and_bytes(self):
        jpeg = base64.b64decode(fixtures.PhotoToolsTest.JPEG)
        # Add legal JPEG comment segments to the tiny image to reach 3 MiB.
        comment = b"\xff\xfe\xff\xfe" + b"x" * 65532
        payload = jpeg[:2] + comment * 48 + jpeg[2:]
        self.provide_bytes(payload)
        async def check_download():
            async with self.app.router.lifespan_context(self.app), httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app=self.app),
                    headers={"Authorization": "Bearer good"}) as http:
                for mode in ("legacy", "auto"):
                    transport = streamable_http_client(CONFIG["public_url"] + "/mcp", http_client=http)
                    async with Client(transport, mode=mode) as session:
                        catalog = await session.list_tools()
                        self.assertIn("telegram_get_document", [tool.name for tool in catalog.tools])
                        result = await session.call_tool("telegram_get_document", {
                            "chat_id": CHAT, "message_id": "123",
                        })
                    self.assertFalse(result.is_error)
                    self.assertEqual(result.structured_content["filename"], self.filename)
                    self.assertEqual(result.structured_content["size_bytes"], len(payload))
                    block = result.content[1]
                    self.assertIsInstance(block, EmbeddedResource)
                    self.assertEqual(block.resource.mime_type, "image/jpeg")
                    self.assertEqual(base64.b64decode(block.resource.blob, validate=True), payload)

        anyio.run(check_download)
        self.assertIn(("deleteFile", {"file_id": 47}), self.tdlib.calls)

    def test_denies_unauthorized_protected_expired_and_disappearing_content(self):
        self.assertEqual(self.download(token="bad").status_code, 401)
        self.assert_tool_error("chat_not_authorized", chat_id="1")
        self.assertEqual(self.tdlib.calls, [])
        for fields in ({"has_protected_content": True}, {"type": {"@type": "chatTypeSecret"}}):
            self.tdlib.responses["getChat"] = {"id": int(CHAT), "type": {"@type": "chatTypePrivate"}, **fields}
            self.assert_tool_error("chat_not_authorized")
        del self.tdlib.responses["getChat"]
        for fields in ({"can_be_saved": False}, {"date": 1}, {"auto_delete_in": 30},
                       {"ephemeral_content": {}}, {"self_destruct_type": {"@type": "messageSelfDestructTypeImmediately"}}):
            self.tdlib.responses["getMessage"] = {**self.message, **fields}
            self.assert_tool_error("message_not_available")
        self.policy["allowed_chats"][CHAT] = grant(expires_at="2000-01-01T00:00:00Z")
        self.assert_tool_error("chat_not_authorized")
        self.assertLessEqual({method for method, _ in self.tdlib.calls}, {"getChat", "getMessage"})

    def test_missing_oversized_and_failed_download(self):
        self.tdlib.responses["getMessage"] = message(123, can_be_saved=True)
        self.assert_tool_error("message_has_no_document")
        self.tdlib.responses["getMessage"] = self.message
        self.file["size"] = MAX_DOCUMENT_BYTES + 1
        self.assert_tool_error("document_too_large")
        self.assertNotIn("downloadFile", [method for method, _ in self.tdlib.calls])
        self.file["size"] = 0
        self.tdlib.responses["downloadFile"] = {
            **self.file, "local": {"downloaded_prefix_size": MAX_DOCUMENT_BYTES + 1},
        }
        self.assert_tool_error("document_too_large")
        self.tdlib.responses["downloadFile"] = {"@type": "error", "code": 400, "message": "PRIVATE"}
        self.assert_tool_error("document_unavailable")
        self.assertEqual([method for method, _ in self.tdlib.calls][-3:],
                         ["downloadFile", "cancelDownloadFile", "deleteFile"])

    def test_rechecks_access_before_export(self):
        self.provide_bytes(b"synthetic document")
        request = self.tdlib.request

        def protect_after_read(method, **params):
            response = request(method, **params)
            if method == "readFilePart":
                self.message["can_be_saved"] = False
            return response

        with patch.object(self.tdlib, "request", side_effect=protect_after_read):
            self.assert_tool_error("message_not_available")
