"""Integration tests for sbu_client and sbu_events against loopback mocks."""

from __future__ import annotations

import asyncio
import json
import unittest
from urllib.parse import parse_qs, urlsplit

import httpx
from websockets.asyncio.server import serve as ws_serve

if __package__:
    from ._bootstrap import ensure_plugin_package
else:
    from _bootstrap import ensure_plugin_package

ensure_plugin_package()

from astrbot_plugin_shitbotultra.sbu_client import (
    SBUClientSettings,
    SBUConfigError,
    SBUError,
    SBUUnknownResultError,
    ShitBotUltraClient,
)
from astrbot_plugin_shitbotultra.sbu_events import EventPushOptions, SBUEventSubscriber


class TestClientSettings(unittest.TestCase):
    def test_valid_settings_and_ws_url(self) -> None:
        settings = SBUClientSettings.from_mapping({
            "base_url": "https://sbu.example.com:8443/",
            "admin_token": "tok_secret_12345678",
            "client_name": "sbu-astrbot",
        })
        self.assertEqual(settings.base_url, "https://sbu.example.com:8443")
        self.assertEqual(
            settings.build_ws_url("tkt-abc", after=12),
            "wss://sbu.example.com:8443/api/v1/ws?sbu=sbu-astrbot&ticket=tkt-abc&after=12",
        )
        self.assertNotIn("tok_secret", settings.build_ws_url("tkt-abc"))

    def test_rejects_invalid_base_url_and_client_name(self) -> None:
        for bad_url in [
            "",
            "ftp://127.0.0.1:8080",
            "http://user:pass@127.0.0.1:8080",
            "http://127.0.0.1:8080/api/v1",
            "http://127.0.0.1:8080?x=1",
        ]:
            with self.assertRaises(SBUConfigError, msg=bad_url):
                SBUClientSettings.from_mapping({"base_url": bad_url})

        for bad_client in ["astrbot", "sbu bad", "sbu/" + "a" * 40]:
            with self.assertRaises(SBUConfigError, msg=bad_client):
                SBUClientSettings.from_mapping({"base_url": "http://127.0.0.1:8080", "client_name": bad_client})


class TestShitBotUltraClient(unittest.IsolatedAsyncioTestCase):
    async def test_headers_exact_payloads_and_image_download(self) -> None:
        seen: list[tuple[str, str, dict[str, str], dict | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode()) if request.content else None
            seen.append((request.method, request.url.raw_path.decode(), dict(request.headers), body))
            assert request.headers.get("x-sbu-client") == "sbu-astrbot"
            assert request.headers.get("authorization") == "Bearer test-token-123456"

            path = request.url.path
            if path == "/api/v1/bindings" and request.method == "POST":
                assert set(body.keys()) == {"network_id", "player", "owner"}
                assert set(body["player"].keys()) == {"name", "identity_mode"}
                assert set(body["owner"].keys()) == {"platform", "scope", "id"}
                return httpx.Response(201, json={**body, "created_at": "2026-12-26T00:00:00Z"})
            if path == "/api/v1/rendering/providers/core.online":
                return httpx.Response(200, json={"network_id": "main", "players": []})
            if path == "/api/v1/renders":
                assert set(body.keys()) == {"template_id", "data", "locale"}
                return httpx.Response(201, json={"resource_id": "res-1", "mime": "image/png"})
            if path == "/api/v1/renders/resources/res-1":
                return httpx.Response(200, content=b"\x89PNG\r\n\x1a\n", headers={"content-type": "image/png"})
            if path == "/api/v1/ws/ticket":
                assert body == {}
                return httpx.Response(200, json={"ticket": "ticket-xyz", "expires_in": 30})
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "not found"}})

        settings = SBUClientSettings(base_url="http://127.0.0.1:8080", admin_token="test-token-123456")
        client = ShitBotUltraClient(settings, transport=httpx.MockTransport(handler))
        try:
            rec = await client.add_binding(
                network_id="main",
                player_name="Steve",
                identity_mode="offline",
                owner_platform="astrbot.aiocqhttp",
                owner_scope="qq_main",
                owner_id="12345",
            )
            self.assertEqual(rec["player"]["name"], "Steve")

            img, mime, meta = await client.render_provider_image(
                provider_id="core.online",
                template_id="baizhou.online",
                params={"network_id": "main"},
            )
            self.assertTrue(img.startswith(b"\x89PNG"))
            self.assertEqual(mime, "image/png")
            self.assertEqual(meta["resource_id"], "res-1")

            ticket = await client.issue_ws_ticket()
            self.assertEqual(ticket, "ticket-xyz")
        finally:
            await client.aclose()

        self.assertEqual(len(seen), 5)

    async def test_node_action_result_unknown_is_never_retried(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(
                504,
                json={"error": {"code": "RESULT_UNKNOWN", "message": "node timed out"}},
            )

        settings = SBUClientSettings(base_url="http://127.0.0.1:8080", admin_token="tok-12345678")
        client = ShitBotUltraClient(settings, transport=httpx.MockTransport(handler))
        try:
            with self.assertRaises(SBUUnknownResultError):
                await client.execute_node_action("survival", "player.kick", {"player": {"name": "Steve", "identity_mode": "offline"}, "reason": "test"})
        finally:
            await client.aclose()

        self.assertEqual(calls, 1)

    async def test_redirect_refused(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"location": "https://evil.example/steal"})

        settings = SBUClientSettings(base_url="http://127.0.0.1:8080", admin_token="tok-12345678")
        client = ShitBotUltraClient(settings, transport=httpx.MockTransport(handler))
        try:
            with self.assertRaises(SBUError) as ctx:
                await client.get_status()
            self.assertEqual(ctx.exception.code, "REDIRECT_REFUSED")
        finally:
            await client.aclose()

    async def test_render_size_limit_enforced(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"x" * (70 * 1024), headers={"content-type": "image/png"})

        settings = SBUClientSettings(
            base_url="http://127.0.0.1:8080",
            max_render_bytes=64 * 1024,
        )
        client = ShitBotUltraClient(settings, transport=httpx.MockTransport(handler))
        try:
            with self.assertRaises(SBUError) as ctx:
                await client.download_render_resource("res-big")
            self.assertEqual(ctx.exception.code, "RESPONSE_TOO_LARGE")
        finally:
            await client.aclose()

    async def test_path_segments_are_escaped(self) -> None:
        captured: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request.url.raw_path.decode())
            return httpx.Response(200, json={"removed": True})

        settings = SBUClientSettings(base_url="http://127.0.0.1:8080")
        client = ShitBotUltraClient(settings, transport=httpx.MockTransport(handler))
        try:
            await client.remove_binding("main/sub", "Steve?a=1")
        finally:
            await client.aclose()

        self.assertEqual(captured, ["/api/v1/bindings/main%2Fsub/Steve%3Fa%3D1"])

    async def test_node_action_timeout_is_never_retried(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            raise httpx.ReadTimeout("timed out", request=request)

        settings = SBUClientSettings(base_url="http://127.0.0.1:8080", admin_token="tok-12345678")
        client = ShitBotUltraClient(settings, transport=httpx.MockTransport(handler))
        try:
            with self.assertRaises(SBUUnknownResultError):
                await client.execute_node_action("survival", "command.execute", {"command": "save-all", "actor_id": "astrbot:1"})
        finally:
            await client.aclose()

        self.assertEqual(calls, 1)

    async def test_error_mapping_and_invalid_json_and_mime(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/status":
                return httpx.Response(200, content=b"{invalid json")
            if request.url.path == "/api/v1/renders/resources/bad-mime":
                return httpx.Response(200, content=b"<html>nope</html>", headers={"content-type": "text/html"})
            if request.url.path == "/api/v1/ws/ticket":
                return httpx.Response(200, json={})
            if request.url.path == "/api/v1/groups/missing":
                return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "group missing"}})
            return httpx.Response(500)

        client = ShitBotUltraClient(SBUClientSettings(base_url="http://127.0.0.1:8080"), transport=httpx.MockTransport(handler))
        try:
            with self.assertRaises(SBUError) as bad_json:
                await client.get_status()
            self.assertEqual(bad_json.exception.code, "INVALID_RESPONSE")

            with self.assertRaises(SBUError) as bad_mime:
                await client.download_render_resource("bad-mime")
            self.assertEqual(bad_mime.exception.code, "INVALID_RESPONSE")

            with self.assertRaises(SBUError) as missing_ticket:
                await client.issue_ws_ticket()
            self.assertEqual(missing_ticket.exception.code, "INVALID_RESPONSE")

            with self.assertRaises(SBUError) as not_found:
                await client.get_group("missing")
            self.assertEqual(not_found.exception.code, "NOT_FOUND")
            self.assertEqual(not_found.exception.status_code, 404)

            with self.assertRaises(SBUError) as bad_owner:
                await client.add_binding(
                    network_id="main",
                    player_name="Steve",
                    identity_mode="offline",
                    owner_platform="astrbot.qq",
                )
            self.assertEqual(bad_owner.exception.code, "INVALID_INPUT")
        finally:
            await client.aclose()


class TestSBUEventSubscriber(unittest.IsolatedAsyncioTestCase):
    async def test_ws_ticket_cursor_telemetry_and_player_diff(self) -> None:
        ws_queries: list[dict[str, list[str]]] = []
        ws_auth_headers: list[str | None] = []
        player_stage = [
            [{"player": {"name": "Steve"}, "online": True}],
            [{"player": {"name": "Steve"}, "online": True}, {"player": {"name": "Alex"}, "online": True}],
            [{"player": {"name": "Alex"}, "online": True}],
        ]
        stage_idx = 0
        done = asyncio.Event()
        notifications: list[str] = []

        async def ws_handler(websocket) -> None:
            parsed = urlsplit(websocket.request.path)
            ws_queries.append(parse_qs(parsed.query))
            ws_auth_headers.append(websocket.request.headers.get("Authorization"))
            assert websocket.request.headers.get("X-SBU-Client") == "sbu-astrbot"

            await websocket.send(json.dumps({"id": 0, "type": "connected", "data": {"protocol": "ws-v1"}}))
            await websocket.send(json.dumps({
                "id": 0,
                "type": "telemetry",
                "data": {"nodes": [{"id": "survival", "telemetry": {"tps": 19.9}}]},
            }))
            await websocket.send(json.dumps({"id": 10, "type": "node.connected", "data": {"node_id": "survival"}}))
            await websocket.send(json.dumps({"id": 11, "type": "players.changed", "data": {"network_id": "main"}}))
            await websocket.send(json.dumps({"id": 12, "type": "players.changed", "data": {"network_id": "main"}}))
            await websocket.send(json.dumps({"id": 13, "type": "bindings.changed", "data": {"network_id": "main"}}))
            await websocket.wait_closed()

        def http_handler(request: httpx.Request) -> httpx.Response:
            nonlocal stage_idx
            if request.url.path == "/api/v1/ws/ticket":
                return httpx.Response(200, json={"ticket": "one-shot-ticket", "expires_in": 30})
            if request.url.path == "/api/v1/groups":
                return httpx.Response(200, json={"items": [{"id": "main", "identity_mode": "offline", "nodes": []}]})
            if request.url.path == "/api/v1/players":
                items = player_stage[min(stage_idx, len(player_stage) - 1)]
                stage_idx += 1
                return httpx.Response(200, json={"items": items})
            return httpx.Response(404)

        async def on_notify(text: str) -> None:
            notifications.append(text)
            if len(notifications) >= 3:
                done.set()

        async with ws_serve(ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            settings = SBUClientSettings(
                base_url=f"http://127.0.0.1:{port}",
                admin_token="secret-should-not-leak-in-ws",
            )
            client = ShitBotUltraClient(settings, transport=httpx.MockTransport(http_handler))
            sub = SBUEventSubscriber(
                client,
                EventPushOptions(enabled=True, notify_binding_events=False),
                on_notify,
            )
            sub.start()
            try:
                await asyncio.wait_for(done.wait(), timeout=5.0)
                await asyncio.sleep(0.05)
                self.assertEqual(sub.last_event_id, 13)
                self.assertEqual(sub.latest_node_telemetry["survival"]["tps"], 19.9)
            finally:
                await sub.stop()
                await client.aclose()

        self.assertEqual(ws_queries[0]["sbu"], ["sbu-astrbot"])
        self.assertEqual(ws_queries[0]["ticket"], ["one-shot-ticket"])
        self.assertIsNone(ws_auth_headers[0])
        self.assertEqual(
            notifications,
            [
                "[SBU] 游戏节点已连接：survival",
                "[main] 玩家 Alex 加入了游戏",
                "[main] 玩家 Steve 离开了游戏",
            ],
        )

    async def test_subscriber_compat_alerts_reset_and_error_events(self) -> None:
        received: list[str] = []

        def http_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/groups":
                return httpx.Response(200, json={"items": [{"id": "main", "identity_mode": "offline", "nodes": []}]})
            if request.url.path == "/api/v1/players":
                return httpx.Response(200, json={"items": [{"player": {"name": "Steve"}, "online": True}]})
            return httpx.Response(404)

        async def on_notify(text: str) -> None:
            received.append(text)

        client = ShitBotUltraClient(SBUClientSettings(base_url="http://127.0.0.1:8080"), transport=httpx.MockTransport(http_handler))
        sub = SBUEventSubscriber(
            client,
            EventPushOptions(
                enabled=True,
                notify_node_events=True,
                notify_player_events=True,
                notify_binding_events=True,
                notify_blacklist_events=True,
                notify_error_events=True,
            ),
            on_notify,
        )
        try:
            await sub._handle_frame({"id": 1, "type": "node.incompatible", "data": {"node_id": "surv", "compatibility": {"message": "please update"}}})
            await sub._handle_frame({"id": 2, "type": "node.outdated", "data": {"node_id": "surv", "compatibility": {"message": "0.3.0 available"}}})
            await sub._handle_frame({"id": 3, "type": "node.disconnected", "data": {"node_id": "surv"}})
            await sub._handle_frame({"id": 4, "type": "bindings.changed", "data": {"network_id": "main"}})
            await sub._handle_frame({"id": 5, "type": "blacklist.changed", "data": {"network_id": "main"}})
            await sub._handle_frame({"id": 6, "type": "adapter.error", "data": {"connection_id": "qq-main"}})
            await sub._handle_frame({"id": 7, "type": "delivery.failed", "data": {"node_id": "surv", "error_code": "NODE_OFFLINE"}})
            await sub._handle_frame({"id": 8, "type": "kick.unconfirmed", "data": {"node_id": "surv"}})
            await sub._handle_frame({"id": 9, "type": "render.failed", "data": {"template_id": "baizhou.online"}})
            await sub._handle_frame({"id": 10, "type": "reset", "data": {}})
            # Ephemeral id=0 frames must never regress or advance cursor.
            await sub._handle_frame({"id": 0, "type": "pong", "data": {}})
            await sub._handle_frame({"id": 0, "type": "telemetry", "data": {"nodes": [{"id": "surv", "telemetry": {"tps": 20.0}}]}})
            self.assertEqual(sub.last_event_id, 10)
            self.assertEqual(sub.latest_node_telemetry["surv"]["tps"], 20.0)
            self.assertEqual(sub._online_snapshots["main"], {"Steve"})
        finally:
            await client.aclose()

        self.assertEqual(len(received), 9)
        self.assertIn("版本不兼容", received[0])
        self.assertIn("版本可更新", received[1])
        self.assertIn("已断开", received[2])
        self.assertIn("绑定/白名单", received[3])
        self.assertIn("黑名单", received[4])
        self.assertIn("适配器异常", received[5])
        self.assertIn("投递失败", received[6])
        self.assertIn("未获节点确认", received[7])
        self.assertIn("渲染失败", received[8])


if __name__ == "__main__":
    unittest.main()
