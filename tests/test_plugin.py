"""Unit tests for metadata, config schema, formatters, and Main Star handlers."""

from __future__ import annotations

import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import yaml

if __package__:
    from ._bootstrap import ensure_plugin_package
else:
    from _bootstrap import ensure_plugin_package

ensure_plugin_package()

from astrbot_plugin_shitbotultra.formatters import (
    build_scoped_owner,
    format_bytes,
    format_duration,
    format_inventory,
    format_performance,
)
from astrbot_plugin_shitbotultra.sbu_client import SBUClientSettings, ShitBotUltraClient

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def _install_astrbot_stubs() -> None:
    if "astrbot.api.star" in sys.modules:
        return

    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    star_mod = types.ModuleType("astrbot.api.star")
    comp_mod = types.ModuleType("astrbot.api.message_components")

    class _DummyLogger:
        def info(self, *args, **kwargs): pass
        def warning(self, *args, **kwargs): pass
        def error(self, *args, **kwargs): pass
        def debug(self, *args, **kwargs): pass
        def exception(self, *args, **kwargs): pass

    class _Group:
        def __init__(self, name: str):
            self.name = name

        def __call__(self, fn):
            fn.command = self.command
            return fn

        def command(self, name: str):
            def deco(fn):
                return fn
            return deco

    class _Filter:
        def command_group(self, name: str):
            return _Group(name)

        def llm_tool(self, name: str = ""):
            def deco(fn):
                return fn
            return deco

    class MessageChain:
        def __init__(self, chain):
            self.chain = list(chain)

    class Plain:
        def __init__(self, text: str):
            self.text = text

    class Image:
        def __init__(self, data: bytes):
            self.data = data

        @classmethod
        def fromBytes(cls, data: bytes):
            return cls(data)

    class Star:
        def __init__(self, context):
            self.context = context

    class Context:
        pass

    class AstrMessageEvent:
        pass

    api.AstrBotConfig = dict
    api.logger = _DummyLogger()
    event_mod.filter = _Filter()
    event_mod.AstrMessageEvent = AstrMessageEvent
    event_mod.MessageChain = MessageChain
    star_mod.Context = Context
    star_mod.Star = Star
    comp_mod.Plain = Plain
    comp_mod.Image = Image

    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.star"] = star_mod
    sys.modules["astrbot.api.message_components"] = comp_mod


class FakeEvent:
    def __init__(
        self,
        *,
        message_str: str = "",
        sender_id: str = "user-1",
        platform_name: str = "aiocqhttp",
        umo: str = "qq_main:GroupMessage:999",
        admin: bool = False,
    ) -> None:
        self.message_str = message_str
        self._sender_id = sender_id
        self._platform_name = platform_name
        self.unified_msg_origin = umo
        self._admin = admin

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_platform_name(self) -> str:
        return self._platform_name

    def is_admin(self) -> bool:
        return self._admin

    def plain_result(self, text: str) -> dict:
        return {"kind": "plain", "text": text}

    def chain_result(self, chain: list) -> dict:
        return {"kind": "chain", "chain": chain}


class TestMetadataAndSchema(unittest.TestCase):
    def test_metadata_yaml_fields(self) -> None:
        data = yaml.safe_load((PLUGIN_ROOT / "metadata.yaml").read_text(encoding="utf-8"))
        self.assertEqual(data["name"], "astrbot_plugin_shitbotultra")
        self.assertTrue(data["name"].startswith("astrbot_plugin_"))
        for key in ("display_name", "short_desc", "desc", "version", "author", "repo", "astrbot_version"):
            self.assertTrue(data.get(key), key)

    def test_conf_schema_valid_and_safe_defaults(self) -> None:
        schema = json.loads((PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertIs(schema["enable_write_actions"]["default"], False)
        self.assertIs(schema["enable_admin_commands"]["default"], False)
        self.assertIs(schema["enable_event_push"]["default"], False)
        self.assertIs(schema["enable_llm_tools"]["default"], True)
        self.assertEqual(schema["client_name"]["default"], "sbu-astrbot")
        self.assertEqual(schema["admin_token"]["default"], "")
        self.assertEqual(schema["online_template_id"]["default"], "baizhou.online")
        self.assertEqual(schema["inventory_template_id"]["default"], "ultra.inventory")
        for key, item in schema.items():
            self.assertIn(item["type"], ("string", "int", "bool", "list", "float", "text"), key)
            self.assertIn("default", item, key)


class TestFormatters(unittest.TestCase):
    def test_scoped_owner_isolation(self) -> None:
        plat, scope, uid = build_scoped_owner(
            platform_prefix="astrbot",
            platform_name="qq official",
            scope="qq_main",
            sender_id="OPENID_ABC",
        )
        self.assertEqual((plat, scope, uid), ("astrbot.qq_official", "qq_main", "OPENID_ABC"))
        self.assertNotEqual(plat, "qq.official")

    def test_duration_bytes_inventory_and_perf(self) -> None:
        self.assertEqual(format_duration(90061), "1d 1h 1m 1s")
        self.assertEqual(format_bytes(1024 * 1024), "1.0 MiB")
        inv = format_inventory({
            "player": {"name": "Steve"},
            "captured_at": "2026-12-26T10:00:00Z",
            "data": {"items": [{"slot": 0, "id": "minecraft:diamond", "count": 3}, {}]},
        })
        self.assertIn("minecraft:diamond x3", inv)
        perf = format_performance("survival", {
            "tps": 20.0,
            "tps_5m": 19.95,
            "tps_15m": 19.9,
            "mspt": 12.3,
            "online_players": 4,
            "max_players": 20,
            "used_memory_bytes": 2 * 1024**3,
            "max_memory_bytes": 4 * 1024**3,
            "cpu_percent": 18.5,
        })
        self.assertIn("TPS: 20.00", perf)
        self.assertIn("CPU: 18.5%", perf)


class TestMainPlugin(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        _install_astrbot_stubs()
        from astrbot_plugin_shitbotultra.main import Main
        self.Main = Main

    def _make_plugin(self, config: dict, handler) -> object:
        ctx = types.SimpleNamespace(send_message=AsyncMock())
        plugin = self.Main(ctx, config)
        plugin.client = ShitBotUltraClient(
            SBUClientSettings.from_mapping(config),
            transport=httpx.MockTransport(handler),
        )
        return plugin

    async def test_write_and_admin_guards(self) -> None:
        called = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal called
            called = True
            return httpx.Response(200, json={})

        plugin = self._make_plugin({"base_url": "http://127.0.0.1:8080"}, handler)
        try:
            ev = FakeEvent(admin=True)
            out = [r async for r in plugin.cmd_bind(ev, "Steve")]
            self.assertIn("enable_write_actions", out[0]["text"])
            out2 = [r async for r in plugin.cmd_console(ev, "list")]
            self.assertIn("enable_admin_commands", out2[0]["text"])
            self.assertFalse(called)
        finally:
            await plugin.terminate()

    async def test_render_fallback_and_scoped_bind_and_llm_tool(self) -> None:
        captured_bind = {}
        captured_say = {}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/groups":
                return httpx.Response(200, json={
                    "items": [{
                        "id": "main",
                        "name": "主服",
                        "identity_mode": "offline",
                        "whitelist_enabled": True,
                        "blacklist_count": 0,
                        "counts": {"online": 1, "bound": 1},
                        "nodes": [{
                            "id": "survival",
                            "server_id": "survival",
                            "connected": True,
                            "allowed_actions": ["chat.send", "command.execute"],
                            "capabilities": ["chat.send", "command.execute"],
                            "telemetry": {"tps": 19.8, "online_players": 1, "max_players": 20},
                        }],
                    }],
                })
            if request.url.path == "/api/v1/rendering/providers/core.online":
                return httpx.Response(200, json={"network_id": "main", "players": [{"player": {"name": "Steve"}, "online": True, "node_id": "survival", "total_seconds": 60}]})
            if request.url.path == "/api/v1/renders":
                return httpx.Response(503, json={"error": {"code": "RENDERER_UNAVAILABLE", "message": "no browser"}})
            if request.url.path == "/api/v1/bindings" and request.method == "POST":
                captured_bind.update(json.loads(request.content.decode()))
                return httpx.Response(201, json=captured_bind)
            if request.url.path == "/api/v1/nodes/survival/actions":
                captured_say.update(json.loads(request.content.decode()))
                return httpx.Response(200, json={"result": {"ok": True}})
            return httpx.Response(404)

        plugin = self._make_plugin(
            {
                "base_url": "http://127.0.0.1:8080",
                "enable_write_actions": True,
                "enable_admin_commands": False,
                "admin_user_ids": ["qq_main:USER_42"],
            },
            handler,
        )
        try:
            # Non-admin rejected
            non_admin = FakeEvent(sender_id="STRANGER", admin=False)
            denied = [r async for r in plugin.cmd_bind(non_admin, "Steve")]
            self.assertIn("权限不足", denied[0]["text"])

            # Scoped admin allowed
            scoped_admin = FakeEvent(sender_id="USER_42", platform_name="qq_official", umo="qq_main:GroupMessage:123", admin=False)
            bound = [r async for r in plugin.cmd_bind(scoped_admin, "Steve")]
            self.assertIn("绑定成功", bound[0]["text"])
            self.assertEqual(captured_bind["owner"], {
                "platform": "astrbot.qq_official",
                "scope": "qq_main",
                "id": "USER_42",
            })

            # Multi-word say preserves spaces
            say_ev = FakeEvent(message_str="/sbu say hello world from astrbot", sender_id="USER_42", umo="qq_main:GroupMessage:123")
            said = [r async for r in plugin.cmd_say(say_ev, "hello")]
            self.assertIn("已向节点 survival 发送消息", said[0]["text"])
            self.assertEqual(captured_say["payload"]["text"], "hello world from astrbot")

            # Render falls back cleanly to plain text when browser is unavailable
            rendered = [r async for r in plugin.cmd_render(say_ev, "online")]
            self.assertIn("已回退文本", rendered[0]["text"])
            self.assertIn("Steve", rendered[0]["text"])

            # LLM tool falls back to node telemetry when tps.read is absent
            tps_text = await plugin.tool_get_server_tps(say_ev)
            self.assertIn("TPS: 19.80", tps_text)
        finally:
            await plugin.terminate()

    async def test_read_commands_admin_actions_render_image_and_llm_tools(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api/v1/status":
                return httpx.Response(200, json={"version": "1.0.0", "state": "running"})
            if path == "/api/v1/dashboard":
                return httpx.Response(200, json={
                    "connected_nodes": 1,
                    "nodes": 1,
                    "connected_adapters": 1,
                    "enabled_adapters": 1,
                    "adapters": 1,
                    "counts": {"online": 1, "bound": 1, "whitelist_only": 0, "players": 2},
                    "networks": [{"id": "main", "identity_mode": "offline", "counts": {"online": 1}, "connected": 1, "nodes": 1}],
                })
            if path == "/api/v1/groups":
                return httpx.Response(200, json={
                    "items": [{
                        "id": "main",
                        "name": "主服",
                        "identity_mode": "offline",
                        "whitelist_enabled": True,
                        "blacklist_count": 1,
                        "counts": {"online": 1, "bound": 1},
                        "nodes": [{
                            "id": "survival",
                            "server_id": "survival",
                            "connected": True,
                            "allowed_actions": ["tps.read", "chat.send", "player.kick", "command.execute"],
                            "capabilities": ["tps.read", "chat.send", "player.kick", "command.execute"],
                        }],
                    }],
                })
            if path == "/api/v1/players":
                return httpx.Response(200, json={"items": [{"player": {"name": "Steve"}, "online": True, "node_id": "survival", "total_seconds": 125}]})
            if path == "/api/v1/bindings" and request.method == "GET":
                return httpx.Response(200, json={"items": [{"player": {"name": "Steve", "identity_mode": "offline"}, "owner": {"platform": "astrbot.aiocqhttp", "scope": "qq_main", "id": "USER_42"}}]})
            if path == "/api/v1/bindings/main/Steve" and request.method == "DELETE":
                return httpx.Response(200, json={"removed": True})
            if path == "/api/v1/groups/main/blacklist" and request.method == "GET":
                return httpx.Response(200, json={"items": [{"player_name": "Griefer", "reason": "spam"}]})
            if path == "/api/v1/groups/main/blacklist" and request.method == "POST":
                return httpx.Response(201, json={"ok": True})
            if path == "/api/v1/groups/main/blacklist/Griefer" and request.method == "DELETE":
                return httpx.Response(200, json={"removed": True})
            if path == "/api/v1/inventory":
                return httpx.Response(200, json={"player": {"name": "Steve"}, "captured_at": "2026-12-31T10:00:00Z", "data": {"items": [{"slot": 0, "id": "minecraft:bread", "count": 5}]}})
            if path == "/api/v1/nodes/survival/actions":
                body = json.loads(request.content.decode())
                if body["type"] == "tps.read":
                    return httpx.Response(200, json={"result": {"tps": 20.0, "mspt": 8.4, "online_players": 1, "max_players": 20}})
                return httpx.Response(200, json={"result": {"ok": True}})
            if path.startswith("/api/v1/rendering/providers/"):
                return httpx.Response(200, json={"network_id": "main", "player": {"name": "Steve"}, "servers": [{"node_id": "survival", "tps": 20.0}]})
            if path == "/api/v1/renders":
                return httpx.Response(201, json={"resource_id": "img-1"})
            if path == "/api/v1/renders/resources/img-1":
                return httpx.Response(200, content=b"\x89PNG\r\n\x1a\n", headers={"content-type": "image/png"})
            return httpx.Response(404)

        plugin = self._make_plugin(
            {
                "base_url": "http://127.0.0.1:8080",
                "enable_write_actions": True,
                "enable_admin_commands": True,
                "enable_llm_tools": True,
            },
            handler,
        )
        try:
            ev = FakeEvent(sender_id="ADMIN", admin=True, message_str="/sbu kick Steve bad behavior")
            self.assertIn("ShitBotUltra", [r async for r in plugin.cmd_help(ev)][0]["text"])
            self.assertIn("qq_main:GroupMessage:999", [r async for r in plugin.cmd_umo(ev)][0]["text"])
            self.assertIn("1.0.0", [r async for r in plugin.cmd_status(ev)][0]["text"])
            self.assertIn("主服", [r async for r in plugin.cmd_groups(ev)][0]["text"])
            self.assertIn("Steve", [r async for r in plugin.cmd_online(ev)][0]["text"])
            self.assertIn("Steve", [r async for r in plugin.cmd_players(ev)][0]["text"])
            self.assertIn("Steve", [r async for r in plugin.cmd_bindings(ev)][0]["text"])
            self.assertIn("minecraft:bread x5", [r async for r in plugin.cmd_inventory(ev, "Steve")][0]["text"])
            self.assertIn("TPS: 20.00", [r async for r in plugin.cmd_tps(ev)][0]["text"])

            # Render returns image chain when Core rendering succeeds
            img_out = [r async for r in plugin.cmd_render(ev, "profile", "Steve")][0]
            self.assertEqual(img_out["kind"], "chain")
            self.assertTrue(img_out["chain"][0].data.startswith(b"\x89PNG"))

            self.assertIn("已解绑", [r async for r in plugin.cmd_unbind(ev, "Steve")][0]["text"])
            self.assertIn("Griefer", [r async for r in plugin.cmd_blacklist(ev, "list")][0]["text"])
            self.assertIn("已加入黑名单", [r async for r in plugin.cmd_blacklist(FakeEvent(admin=True, message_str="/sbu blacklist add Griefer griefing"), "add", "Griefer", "griefing")][0]["text"])
            self.assertIn("已移出黑名单", [r async for r in plugin.cmd_blacklist(ev, "remove", "Griefer")][0]["text"])
            self.assertIn("踢出请求", [r async for r in plugin.cmd_kick(ev, "Steve", "bad")][0]["text"])
            self.assertIn("执行命令", [r async for r in plugin.cmd_console(FakeEvent(admin=True, message_str="/sbu cmd /list"), "/list")][0]["text"])

            # All read-only LLM tools work
            self.assertIn("1.0.0", await plugin.tool_get_status(ev))
            self.assertIn("主服", await plugin.tool_list_groups(ev))
            self.assertIn("Steve", await plugin.tool_list_online_players(ev))
            self.assertIn("Steve", await plugin.tool_list_bindings(ev))
            self.assertIn("minecraft:bread x5", await plugin.tool_get_inventory(ev, "Steve"))

            # Disabled LLM tools refuse queries cleanly
            plugin.config["enable_llm_tools"] = False
            self.assertIn("禁用", await plugin.tool_get_status(ev))
            self.assertIn("禁用", await plugin.tool_list_groups(ev))
            self.assertIn("禁用", await plugin.tool_list_online_players(ev))
            self.assertIn("禁用", await plugin.tool_list_bindings(ev))
            self.assertIn("禁用", await plugin.tool_get_inventory(ev, "Steve"))
            self.assertIn("禁用", await plugin.tool_get_server_tps(ev))
        finally:
            await plugin.terminate()


if __name__ == "__main__":
    unittest.main()
