"""AstrBot plugin connecting to ShitBotUltra Core Management API (Plan A)."""

from __future__ import annotations

import re
from typing import Any

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star

from .formatters import (
    build_scoped_owner,
    format_bindings,
    format_blacklist,
    format_dashboard,
    format_groups,
    format_help,
    format_inventory,
    format_performance,
    format_players,
    format_profile,
)
from .sbu_client import (
    DEFAULT_ADMIN_TOKEN,
    SBUClientSettings,
    SBUConfigError,
    SBUError,
    SBUUnknownResultError,
    ShitBotUltraClient,
)
from .sbu_events import EventPushOptions, SBUEventSubscriber


class Main(Star):
    """ShitBotUltra Core integration plugin for AstrBot."""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config: dict[str, Any] = dict(config) if config is not None else {}
        self.client: ShitBotUltraClient | None = None
        self.subscriber: SBUEventSubscriber | None = None
        self._init_error: str | None = None

        try:
            settings = SBUClientSettings.from_mapping(self.config)
            self.client = ShitBotUltraClient(settings)
            if settings.admin_token == DEFAULT_ADMIN_TOKEN:
                logger.warning(
                    "[sbu] admin_token is set to the insecure default 'admin123'; "
                    "non-loopback requests will be rejected by ShitBotUltra Core."
                )
        except SBUConfigError as exc:
            self._init_error = exc.message
            logger.error("[sbu] Invalid plugin configuration: %s", exc.message)

    async def initialize(self) -> None:
        if self.client is None:
            return
        try:
            status = await self.client.get_status()
            logger.info(
                "[sbu] Connected to ShitBotUltra Core (%s)",
                status.get("version") or status.get("core_version") or "unknown",
            )
        except SBUError as exc:
            logger.warning("[sbu] Initial Core status check failed: %s", exc.message)

        push_opts = EventPushOptions.from_mapping(self.config)
        targets = self._notify_targets()
        if push_opts.enabled and targets:
            self.subscriber = SBUEventSubscriber(
                self.client,
                push_opts,
                self._dispatch_notification,
                logger=logger,
            )
            self.subscriber.start()
            logger.info("[sbu] Started WebSocket event subscriber for %d target(s)", len(targets))
        elif push_opts.enabled:
            logger.warning("[sbu] enable_event_push is true, but notify_targets is empty; skipping WS subscription.")

    async def terminate(self) -> None:
        if self.subscriber is not None:
            await self.subscriber.stop()
            self.subscriber = None
        if self.client is not None:
            await self.client.aclose()
            self.client = None

    # --- Internal helpers ---

    def _require_client(self) -> ShitBotUltraClient:
        if self.client is None:
            raise SBUConfigError(self._init_error or "ShitBotUltra 插件尚未正确初始化，请检查配置。")
        return self.client

    def _notify_targets(self) -> list[str]:
        raw = self.config.get("notify_targets")
        if not isinstance(raw, list):
            return []
        return [str(item).strip() for item in raw if str(item).strip()]

    async def _dispatch_notification(self, text: str) -> None:
        targets = self._notify_targets()
        if not targets:
            return
        chain = MessageChain([Comp.Plain(text)])
        for umo in targets:
            try:
                await self.context.send_message(umo, chain)
            except Exception as exc:
                logger.warning("[sbu] Failed to send notification to %s: %s", umo, exc)

    def _event_identity(self, event: AstrMessageEvent) -> tuple[str, str, str]:
        prefix = str(self.config.get("owner_platform_prefix", "astrbot") or "astrbot")
        platform_name = ""
        scope = ""
        try:
            platform_name = str(event.get_platform_name() or "")
        except Exception:
            platform_name = ""
        try:
            umo = str(event.unified_msg_origin or "")
            if ":" in umo:
                scope = umo.split(":", 1)[0]
        except Exception:
            scope = ""
        if not scope:
            scope = platform_name or "default"
        sender_id = str(event.get_sender_id() or "")
        return build_scoped_owner(
            platform_prefix=prefix,
            platform_name=platform_name or "default",
            scope=scope,
            sender_id=sender_id,
        )

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        try:
            if event.is_admin():
                return True
        except Exception:
            pass
        raw_admins = self.config.get("admin_user_ids")
        if not isinstance(raw_admins, list) or not raw_admins:
            return False
        try:
            _, scope, sender_id = self._event_identity(event)
        except ValueError:
            return False
        scoped_key = f"{scope}:{sender_id}"
        allowed = {str(x).strip() for x in raw_admins if str(x).strip()}
        return scoped_key in allowed

    def _extract_tail(self, event: AstrMessageEvent, subcommand: str, skip_tokens: int = 0) -> str:
        raw = str(getattr(event, "message_str", "") or "").strip()
        pattern = rf"^(?:[/!.]?\s*)?sbu\s+{re.escape(subcommand)}(?:\s+|$)(.*)$"
        match = re.match(pattern, raw, flags=re.IGNORECASE | re.DOTALL)
        if not match:
            return ""
        rest = match.group(1).strip()
        for _ in range(skip_tokens):
            parts = rest.split(None, 1)
            if len(parts) < 2:
                return ""
            rest = parts[1].strip()
        return rest

    async def _resolve_group(self, client: ShitBotUltraClient, network_id: str = "") -> dict[str, Any]:
        target = (network_id or str(self.config.get("default_network_id", "") or "")).strip()
        groups = await client.list_groups()
        if not groups:
            raise SBUError("ShitBotUltra 当前没有配置任何服务器群组。", code="NOT_FOUND")
        if target:
            for grp in groups:
                if grp.get("id") == target:
                    return grp
            raise SBUError(f"未找到服务器群组：{target}", code="NOT_FOUND")
        return groups[0]

    async def _resolve_node_and_group(
        self,
        client: ShitBotUltraClient,
        node_id: str = "",
        network_id: str = "",
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        target_node = (node_id or str(self.config.get("default_node_id", "") or "")).strip()
        groups = await client.list_groups()
        if not groups:
            raise SBUError("ShitBotUltra 当前没有配置任何服务器群组。", code="NOT_FOUND")
        if target_node:
            for grp in groups:
                for node in grp.get("nodes") or []:
                    if node.get("id") == target_node:
                        return grp, node
            raise SBUError(f"未找到游戏节点：{target_node}", code="NOT_FOUND")

        target_net = (network_id or str(self.config.get("default_network_id", "") or "")).strip()
        chosen_grp: dict[str, Any] | None = None
        if target_net:
            for grp in groups:
                if grp.get("id") == target_net:
                    chosen_grp = grp
                    break
            if chosen_grp is None:
                raise SBUError(f"未找到服务器群组：{target_net}", code="NOT_FOUND")
        else:
            chosen_grp = groups[0]

        nodes = chosen_grp.get("nodes") or []
        if not nodes:
            raise SBUError(f"群组 {chosen_grp.get('id')} 下没有可用游戏节点。", code="NOT_FOUND")
        for node in nodes:
            if node.get("connected"):
                return chosen_grp, node
        return chosen_grp, nodes[0]

    async def _fetch_tps_text(self, client: ShitBotUltraClient, node_id: str = "") -> str:
        _, node = await self._resolve_node_and_group(client, node_id=node_id)
        nid = str(node.get("id") or "")
        allowed = set(node.get("allowed_actions") or [])
        caps = set(node.get("capabilities") or [])
        if node.get("connected") and "tps.read" in allowed and "tps.read" in caps:
            try:
                res = await client.execute_node_action(nid, "tps.read", {})
                result = res.get("result")
                if isinstance(result, dict):
                    return format_performance(nid, result)
            except SBUError as exc:
                logger.debug("[sbu] tps.read failed for %s (%s); falling back to cached telemetry", nid, exc.code)
        telemetry = node.get("telemetry")
        if not isinstance(telemetry, dict) and self.subscriber is not None:
            telemetry = self.subscriber.latest_node_telemetry.get(nid)
        if isinstance(telemetry, dict):
            return format_performance(nid, telemetry) + "\n（来源：最近一次遥测缓存）"
        state = "在线" if node.get("connected") else "离线"
        return f"节点 {nid} 当前{state}，暂无可用的 TPS/性能遥测数据。"

    # --- Commands: /sbu ... ---

    @filter.command_group("sbu")
    def sbu(self) -> None:
        """ShitBotUltra 群服联动指令组。"""

    @sbu.command("help")
    async def cmd_help(self, event: AstrMessageEvent):
        """查看 ShitBotUltra 插件指令帮助。"""
        yield event.plain_result(format_help())

    @sbu.command("umo")
    async def cmd_umo(self, event: AstrMessageEvent):
        """查看当前会话的 unified_msg_origin（用于配置事件推送）。"""
        yield event.plain_result(f"当前会话 UMO：\n{event.unified_msg_origin}")

    @sbu.command("status")
    async def cmd_status(self, event: AstrMessageEvent):
        """查看 ShitBotUltra Core 状态与概览。"""
        try:
            client = self._require_client()
            status = await client.get_status()
            dashboard = await client.get_dashboard()
            yield event.plain_result(format_dashboard(status, dashboard))
        except SBUError as exc:
            yield event.plain_result(f"查询失败（{exc.code}）：{exc.message}")

    @sbu.command("groups")
    async def cmd_groups(self, event: AstrMessageEvent):
        """列出服务器群组与节点状态。"""
        try:
            client = self._require_client()
            groups = await client.list_groups()
            yield event.plain_result(format_groups(groups))
        except SBUError as exc:
            yield event.plain_result(f"查询失败（{exc.code}）：{exc.message}")

    @sbu.command("online")
    async def cmd_online(self, event: AstrMessageEvent, network_id: str = ""):
        """查看当前在线玩家。"""
        try:
            client = self._require_client()
            grp = await self._resolve_group(client, network_id)
            gid = str(grp["id"])
            players = await client.list_players(gid, online=True, limit=100)
            yield event.plain_result(format_players(gid, players, online_only=True))
        except SBUError as exc:
            yield event.plain_result(f"查询失败（{exc.code}）：{exc.message}")

    @sbu.command("players")
    async def cmd_players(self, event: AstrMessageEvent, network_id: str = ""):
        """查看玩家历史记录。"""
        try:
            client = self._require_client()
            grp = await self._resolve_group(client, network_id)
            gid = str(grp["id"])
            players = await client.list_players(gid, online=None, limit=50)
            yield event.plain_result(format_players(gid, players, online_only=False))
        except SBUError as exc:
            yield event.plain_result(f"查询失败（{exc.code}）：{exc.message}")

    @sbu.command("bindings")
    async def cmd_bindings(self, event: AstrMessageEvent, network_id: str = ""):
        """查看绑定与白名单列表。"""
        try:
            client = self._require_client()
            grp = await self._resolve_group(client, network_id)
            gid = str(grp["id"])
            items = await client.list_bindings(gid, limit=50)
            yield event.plain_result(format_bindings(gid, items))
        except SBUError as exc:
            yield event.plain_result(f"查询失败（{exc.code}）：{exc.message}")

    @sbu.command("inventory")
    async def cmd_inventory(
        self,
        event: AstrMessageEvent,
        player_name: str = "",
        server_id: str = "",
        network_id: str = "",
    ):
        """查看指定玩家的最新背包快照。"""
        name = player_name.strip()
        if not name:
            yield event.plain_result("用法：/sbu inventory <玩家名> [服务器ID] [群组ID]")
            return
        try:
            client = self._require_client()
            grp, node = await self._resolve_node_and_group(client, network_id=network_id)
            gid = str(grp["id"])
            sid = (
                server_id.strip()
                or str(self.config.get("default_server_id", "") or "").strip()
                or str(node.get("server_id") or "")
            )
            snapshot = await client.get_inventory(gid, sid, name)
            yield event.plain_result(format_inventory(snapshot))
        except SBUError as exc:
            yield event.plain_result(f"查询背包失败（{exc.code}）：{exc.message}")

    @sbu.command("tps")
    async def cmd_tps(self, event: AstrMessageEvent, node_id: str = ""):
        """查看游戏节点 TPS、MSPT 与内存遥测。"""
        try:
            client = self._require_client()
            text = await self._fetch_tps_text(client, node_id=node_id)
            yield event.plain_result(text)
        except SBUError as exc:
            yield event.plain_result(f"查询性能失败（{exc.code}）：{exc.message}")

    @sbu.command("render")
    async def cmd_render(
        self,
        event: AstrMessageEvent,
        kind: str = "online",
        target: str = "",
        extra: str = "",
    ):
        """调用 SBU 模板渲染图片（online/profile/inventory/performance），不可用时自动回退文本。"""
        norm_kind = kind.strip().lower()
        if norm_kind not in ("online", "profile", "inventory", "performance"):
            yield event.plain_result("用法：/sbu render <online|profile|inventory|performance> [目标] [群组/服务器ID]")
            return
        try:
            client = self._require_client()
            locale = str(self.config.get("render_locale", "zh-CN") or "zh-CN")
            if norm_kind == "online":
                grp = await self._resolve_group(client, target)
                gid = str(grp["id"])
                params = {"network_id": gid}
                template_id = str(self.config.get("online_template_id", "baizhou.online") or "baizhou.online")
            elif norm_kind == "profile":
                if not target.strip():
                    yield event.plain_result("用法：/sbu render profile <玩家名> [群组ID]")
                    return
                grp = await self._resolve_group(client, extra)
                gid = str(grp["id"])
                params = {"network_id": gid, "player_name": target.strip()}
                template_id = str(self.config.get("profile_template_id", "baizhou.profile") or "baizhou.profile")
            elif norm_kind == "inventory":
                if not target.strip():
                    yield event.plain_result("用法：/sbu render inventory <玩家名> [服务器ID]")
                    return
                grp, node = await self._resolve_node_and_group(client)
                gid = str(grp["id"])
                sid = (
                    extra.strip()
                    or str(self.config.get("default_server_id", "") or "").strip()
                    or str(node.get("server_id") or "")
                )
                params = {"network_id": gid, "server_id": sid, "player_name": target.strip()}
                template_id = str(self.config.get("inventory_template_id", "ultra.inventory") or "ultra.inventory")
            else:
                grp, node = await self._resolve_node_and_group(client, node_id=target)
                gid = str(grp["id"])
                params = {"network_id": gid, "node_ids": [str(node["id"])]}
                template_id = str(
                    self.config.get("performance_template_id", "baizhou.performance") or "baizhou.performance"
                )

            data = await client.get_render_provider_data(f"core.{norm_kind}", params)
            try:
                result = await client.render_template(template_id, data, locale=locale)
                resource_id = str(result.get("resource_id") or "")
                if not resource_id:
                    raise SBUError("渲染结果缺少 resource_id", code="INVALID_RESPONSE")
                img_bytes, _ = await client.download_render_resource(resource_id)
                yield event.chain_result([Comp.Image.fromBytes(img_bytes)])
                return
            except SBUError as render_exc:
                if render_exc.code not in ("RENDERER_UNAVAILABLE", "DISABLED", "RENDER_FAILED", "UNAVAILABLE"):
                    raise
                # Graceful plain-text fallback when headless browser is absent or disabled.
                if norm_kind == "online":
                    fallback = format_players(params["network_id"], data.get("players") or [], online_only=True)
                elif norm_kind == "profile":
                    fallback = format_profile(data)
                elif norm_kind == "inventory":
                    fallback = format_inventory(data)
                else:
                    servers = data.get("servers") or []
                    fallback = "\n\n".join(
                        format_performance(str(s.get("node_id") or s.get("id") or "?"), s)
                        for s in servers
                        if isinstance(s, dict)
                    ) or "暂无性能数据。"
                yield event.plain_result(f"（图片渲染暂不可用，已回退文本）\n{fallback}")
        except SBUError as exc:
            yield event.plain_result(f"渲染失败（{exc.code}）：{exc.message}")

    # --- Write / Admin commands (disabled by default) ---

    @sbu.command("bind")
    async def cmd_bind(
        self,
        event: AstrMessageEvent,
        player_name: str = "",
        network_id: str = "",
        player_uuid: str = "",
    ):
        """绑定玩家到当前账号（默认关闭，需管理员权限）。"""
        if not self.config.get("enable_write_actions", False):
            yield event.plain_result("写入功能已关闭，请在插件配置中开启 enable_write_actions。")
            return
        if not self._is_admin(event):
            yield event.plain_result("权限不足：该操作仅限管理员执行。")
            return
        name = player_name.strip()
        if not name:
            yield event.plain_result("用法：/sbu bind <玩家名> [群组ID] [UUID]")
            return
        try:
            client = self._require_client()
            grp = await self._resolve_group(client, network_id)
            owner_platform, owner_scope, owner_id = self._event_identity(event)
            record = await client.add_binding(
                network_id=str(grp["id"]),
                player_name=name,
                identity_mode=str(grp["identity_mode"]),
                player_uuid=player_uuid.strip(),
                owner_platform=owner_platform,
                owner_scope=owner_scope,
                owner_id=owner_id,
            )
            yield event.plain_result(
                f"绑定成功：{record.get('network_id')} / {name} -> {owner_platform}:{owner_scope}:{owner_id}"
            )
        except (SBUError, ValueError) as exc:
            msg = exc.message if isinstance(exc, SBUError) else str(exc)
            yield event.plain_result(f"绑定失败：{msg}")

    @sbu.command("unbind")
    async def cmd_unbind(self, event: AstrMessageEvent, player_name: str = "", network_id: str = ""):
        """解绑指定玩家（默认关闭，需管理员权限）。"""
        if not self.config.get("enable_write_actions", False):
            yield event.plain_result("写入功能已关闭，请在插件配置中开启 enable_write_actions。")
            return
        if not self._is_admin(event):
            yield event.plain_result("权限不足：该操作仅限管理员执行。")
            return
        name = player_name.strip()
        if not name:
            yield event.plain_result("用法：/sbu unbind <玩家名> [群组ID]")
            return
        try:
            client = self._require_client()
            grp = await self._resolve_group(client, network_id)
            gid = str(grp["id"])
            await client.remove_binding(gid, name)
            yield event.plain_result(f"已解绑玩家：{gid} / {name}")
        except SBUError as exc:
            yield event.plain_result(f"解绑失败（{exc.code}）：{exc.message}")

    @sbu.command("blacklist")
    async def cmd_blacklist(
        self,
        event: AstrMessageEvent,
        action: str = "list",
        arg1: str = "",
        arg2: str = "",
    ):
        """查看或管理群组黑名单（list / add / remove）。"""
        op = action.strip().lower()
        try:
            client = self._require_client()
            if op == "list":
                grp = await self._resolve_group(client, arg1)
                gid = str(grp["id"])
                entries = await client.list_blacklist(gid, limit=50)
                yield event.plain_result(format_blacklist(gid, entries))
                return
            if op not in ("add", "remove"):
                yield event.plain_result("用法：/sbu blacklist list [群组ID] | add <玩家名> [原因] | remove <玩家名>")
                return
            if not self.config.get("enable_write_actions", False):
                yield event.plain_result("写入功能已关闭，请在插件配置中开启 enable_write_actions。")
                return
            if not self._is_admin(event):
                yield event.plain_result("权限不足：该操作仅限管理员执行。")
                return
            name = arg1.strip()
            if not name:
                yield event.plain_result(f"用法：/sbu blacklist {op} <玩家名>")
                return
            grp = await self._resolve_group(client)
            gid = str(grp["id"])
            if op == "add":
                reason = self._extract_tail(event, "blacklist", skip_tokens=2) or arg2.strip()
                await client.add_blacklist(gid, name, reason=reason)
                yield event.plain_result(f"已加入黑名单：{gid} / {name}")
            else:
                await client.remove_blacklist(gid, name)
                yield event.plain_result(f"已移出黑名单：{gid} / {name}")
        except SBUError as exc:
            yield event.plain_result(f"黑名单操作失败（{exc.code}）：{exc.message}")

    @sbu.command("say")
    async def cmd_say(self, event: AstrMessageEvent, text: str = ""):
        """向默认游戏节点广播聊天消息（默认关闭，需管理员权限）。"""
        if not self.config.get("enable_write_actions", False):
            yield event.plain_result("写入功能已关闭，请在插件配置中开启 enable_write_actions。")
            return
        if not self._is_admin(event):
            yield event.plain_result("权限不足：该操作仅限管理员执行。")
            return
        message = self._extract_tail(event, "say") or text.strip()
        if not message:
            yield event.plain_result("用法：/sbu say <消息内容>")
            return
        try:
            client = self._require_client()
            _, node = await self._resolve_node_and_group(client)
            nid = str(node["id"])
            await client.execute_node_action(
                nid,
                "chat.send",
                {"text": message, "origin_id": f"astrbot:{event.unified_msg_origin}"},
            )
            yield event.plain_result(f"已向节点 {nid} 发送消息。")
        except SBUUnknownResultError as exc:
            yield event.plain_result(exc.message)
        except SBUError as exc:
            yield event.plain_result(f"发送失败（{exc.code}）：{exc.message}")

    @sbu.command("kick")
    async def cmd_kick(self, event: AstrMessageEvent, player_name: str = "", reason: str = ""):
        """踢出指定玩家（默认关闭，需开启 enable_admin_commands 且为管理员）。"""
        if not self.config.get("enable_admin_commands", False):
            yield event.plain_result("高危节点指令已关闭，请在插件配置中开启 enable_admin_commands。")
            return
        if not self._is_admin(event):
            yield event.plain_result("权限不足：该操作仅限管理员执行。")
            return
        name = player_name.strip()
        if not name:
            yield event.plain_result("用法：/sbu kick <玩家名> [原因]")
            return
        kick_reason = self._extract_tail(event, "kick", skip_tokens=1) or reason.strip() or "管理员踢出"
        try:
            client = self._require_client()
            grp, node = await self._resolve_node_and_group(client)
            nid = str(node["id"])
            await client.execute_node_action(
                nid,
                "player.kick",
                {
                    "player": {"name": name, "identity_mode": str(grp["identity_mode"])},
                    "reason": kick_reason,
                },
            )
            yield event.plain_result(f"已向节点 {nid} 发送踢出请求：{name}")
        except SBUUnknownResultError as exc:
            yield event.plain_result(exc.message)
        except SBUError as exc:
            yield event.plain_result(f"踢出失败（{exc.code}）：{exc.message}")

    @sbu.command("cmd")
    async def cmd_console(self, event: AstrMessageEvent, command: str = ""):
        """在默认游戏节点执行控制台命令（默认关闭，需开启 enable_admin_commands 且为管理员）。"""
        if not self.config.get("enable_admin_commands", False):
            yield event.plain_result("高危节点指令已关闭，请在插件配置中开启 enable_admin_commands。")
            return
        if not self._is_admin(event):
            yield event.plain_result("权限不足：该操作仅限管理员执行。")
            return
        raw_cmd = (self._extract_tail(event, "cmd") or command.strip()).lstrip("/")
        if not raw_cmd:
            yield event.plain_result("用法：/sbu cmd <控制台命令>（不带前导 /）")
            return
        try:
            client = self._require_client()
            _, node = await self._resolve_node_and_group(client)
            nid = str(node["id"])
            _, scope, sender_id = self._event_identity(event)
            res = await client.execute_node_action(
                nid,
                "command.execute",
                {"command": raw_cmd, "actor_id": f"astrbot:{scope}:{sender_id}"},
            )
            yield event.plain_result(f"已在节点 {nid} 执行命令：{res.get('result', 'ok')}")
        except SBUUnknownResultError as exc:
            yield event.plain_result(exc.message)
        except (SBUError, ValueError) as exc:
            msg = exc.message if isinstance(exc, SBUError) else str(exc)
            yield event.plain_result(f"命令执行失败：{msg}")

    # --- Read-only LLM Tools ---

    @filter.llm_tool(name="sbu_get_status")
    async def tool_get_status(self, event: AstrMessageEvent) -> str:
        """获取 ShitBotUltra Core 运行状态、节点连接数、适配器连接数和总体玩家统计。"""
        if not self.config.get("enable_llm_tools", True):
            return "ShitBotUltra LLM Tools 已在插件配置中禁用。"
        try:
            client = self._require_client()
            status = await client.get_status()
            dashboard = await client.get_dashboard()
            return format_dashboard(status, dashboard)
        except SBUError as exc:
            return f"查询 ShitBotUltra 状态失败（{exc.code}）：{exc.message}"

    @filter.llm_tool(name="sbu_list_groups")
    async def tool_list_groups(self, event: AstrMessageEvent) -> str:
        """列出 ShitBotUltra 中的所有服务器群组、身份模式、在线节点数、在线人数和黑名单数量。"""
        if not self.config.get("enable_llm_tools", True):
            return "ShitBotUltra LLM Tools 已在插件配置中禁用。"
        try:
            client = self._require_client()
            return format_groups(await client.list_groups())
        except SBUError as exc:
            return f"查询服务器群组失败（{exc.code}）：{exc.message}"

    @filter.llm_tool(name="sbu_list_online_players")
    async def tool_list_online_players(self, event: AstrMessageEvent, network_id: str = "") -> str:
        """查询指定 Minecraft 服务器群组当前在线的玩家列表及累计在线时长。

        Args:
            network_id(string): 服务器群组 ID，留空则使用插件默认群组。
        """
        if not self.config.get("enable_llm_tools", True):
            return "ShitBotUltra LLM Tools 已在插件配置中禁用。"
        try:
            client = self._require_client()
            grp = await self._resolve_group(client, network_id)
            gid = str(grp["id"])
            players = await client.list_players(gid, online=True, limit=100)
            return format_players(gid, players, online_only=True)
        except SBUError as exc:
            return f"查询在线玩家失败（{exc.code}）：{exc.message}"

    @filter.llm_tool(name="sbu_list_bindings")
    async def tool_list_bindings(self, event: AstrMessageEvent, network_id: str = "") -> str:
        """查询指定服务器群组的玩家绑定和白名单记录（只读）。

        Args:
            network_id(string): 服务器群组 ID，留空则使用插件默认群组。
        """
        if not self.config.get("enable_llm_tools", True):
            return "ShitBotUltra LLM Tools 已在插件配置中禁用。"
        try:
            client = self._require_client()
            grp = await self._resolve_group(client, network_id)
            gid = str(grp["id"])
            items = await client.list_bindings(gid, limit=50)
            return format_bindings(gid, items)
        except SBUError as exc:
            return f"查询绑定列表失败（{exc.code}）：{exc.message}"

    @filter.llm_tool(name="sbu_get_inventory")
    async def tool_get_inventory(
        self,
        event: AstrMessageEvent,
        player_name: str,
        server_id: str = "",
        network_id: str = "",
    ) -> str:
        """读取指定玩家在某台服务器上的最新背包快照（只读）。

        Args:
            player_name(string): Minecraft 玩家名。
            server_id(string): 服务器 ID，留空则使用默认节点对应的 server_id。
            network_id(string): 服务器群组 ID，留空则使用默认群组。
        """
        if not self.config.get("enable_llm_tools", True):
            return "ShitBotUltra LLM Tools 已在插件配置中禁用。"
        name = player_name.strip()
        if not name:
            return "缺少必填参数 player_name。"
        try:
            client = self._require_client()
            grp, node = await self._resolve_node_and_group(client, network_id=network_id)
            gid = str(grp["id"])
            sid = (
                server_id.strip()
                or str(self.config.get("default_server_id", "") or "").strip()
                or str(node.get("server_id") or "")
            )
            snapshot = await client.get_inventory(gid, sid, name)
            return format_inventory(snapshot)
        except SBUError as exc:
            return f"查询玩家背包失败（{exc.code}）：{exc.message}"

    @filter.llm_tool(name="sbu_get_server_tps")
    async def tool_get_server_tps(self, event: AstrMessageEvent, node_id: str = "") -> str:
        """获取指定 Minecraft 游戏节点的实时 TPS、MSPT、在线人数、JVM 内存和 CPU 遥测。

        Args:
            node_id(string): 游戏节点 ID，留空则使用默认节点或首个在线节点。
        """
        if not self.config.get("enable_llm_tools", True):
            return "ShitBotUltra LLM Tools 已在插件配置中禁用。"
        try:
            client = self._require_client()
            return await self._fetch_tps_text(client, node_id=node_id)
        except SBUError as exc:
            return f"查询节点 TPS 失败（{exc.code}）：{exc.message}"
