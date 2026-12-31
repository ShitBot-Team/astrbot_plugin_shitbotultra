"""WebSocket event subscriber for ShitBotUltra Core (/api/v1/ws).

Authenticates via single-use ticket (POST /api/v1/ws/ticket) so the Bearer
token never appears in WebSocket URLs or access logs. Tracks last_event_id
strictly for persistent events (id > 0), ignoring ephemeral id=0 frames
(connected, pong, telemetry). Computes player join/leave notifications by
diffing online player snapshots when players.changed arrives.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import websockets

from .sbu_client import SBUError, ShitBotUltraClient

NotifyCallback = Callable[[str], Awaitable[None]]


@dataclass(frozen=True)
class EventPushOptions:
    enabled: bool = False
    notify_node_events: bool = True
    notify_player_events: bool = True
    notify_binding_events: bool = False
    notify_blacklist_events: bool = False
    notify_error_events: bool = True
    reconnect_min_seconds: float = 2.0
    reconnect_max_seconds: float = 60.0

    @classmethod
    def from_mapping(cls, cfg: dict[str, Any]) -> EventPushOptions:
        def _clamp(key: str, default: float, lo: float, hi: float) -> float:
            try:
                val = float(cfg.get(key, default))
            except (TypeError, ValueError):
                val = default
            return max(lo, min(hi, val))

        lo = _clamp("ws_reconnect_min_seconds", 2.0, 1.0, 300.0)
        hi = max(lo, _clamp("ws_reconnect_max_seconds", 60.0, 2.0, 600.0))
        return cls(
            enabled=bool(cfg.get("enable_event_push", False)),
            notify_node_events=bool(cfg.get("notify_node_events", True)),
            notify_player_events=bool(cfg.get("notify_player_events", True)),
            notify_binding_events=bool(cfg.get("notify_binding_events", False)),
            notify_blacklist_events=bool(cfg.get("notify_blacklist_events", False)),
            notify_error_events=bool(cfg.get("notify_error_events", True)),
            reconnect_min_seconds=lo,
            reconnect_max_seconds=hi,
        )


class SBUEventSubscriber:
    """Maintains a resilient WebSocket connection to ShitBotUltra Core."""

    def __init__(
        self,
        client: ShitBotUltraClient,
        options: EventPushOptions,
        on_notify: NotifyCallback,
        *,
        logger: logging.Logger | None = None,
    ) -> None:
        self._client = client
        self._options = options
        self._on_notify = on_notify
        self._logger = logger or logging.getLogger(__name__)
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self.last_event_id: int = 0
        self._online_snapshots: dict[str, set[str]] = {}
        self.latest_telemetry: dict[str, Any] = {}
        self.latest_node_telemetry: dict[str, dict[str, Any]] = {}

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run_loop(), name="sbu-ws-events")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        finally:
            self._task = None

    async def _run_loop(self) -> None:
        backoff = self._options.reconnect_min_seconds
        while not self._stop.is_set():
            try:
                await self._connect_once()
                backoff = self._options.reconnect_min_seconds
            except asyncio.CancelledError:
                raise
            except (SBUError, OSError, websockets.WebSocketException) as exc:
                self._logger.warning("SBU WebSocket disconnected: %s; reconnecting in %.1fs", exc, backoff)
            except Exception as exc:  # pragma: no cover - defensive guard
                self._logger.exception("Unexpected error in SBU WebSocket loop: %s", exc)
            if self._stop.is_set():
                break
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                break
            except TimeoutError:
                backoff = min(self._options.reconnect_max_seconds, backoff * 2.0)

    async def _connect_once(self) -> None:
        ticket = await self._client.issue_ws_ticket()
        ws_url = self._client.settings.build_ws_url(ticket, after=self.last_event_id)
        if self._options.notify_player_events and not self._online_snapshots:
            await self._refresh_all_online_baselines()
        async with websockets.connect(
            ws_url,
            additional_headers={"X-SBU-Client": self._client.settings.client_name},
            open_timeout=self._client.settings.request_timeout,
            ping_interval=None,  # Core sends server-side WebSocket pings every 15s
            max_size=4 * 1024 * 1024,
        ) as ws:
            self._logger.info("Connected to SBU WebSocket event stream (after=%d)", self.last_event_id)
            async for raw in ws:
                if self._stop.is_set():
                    break
                if not isinstance(raw, str):
                    continue
                try:
                    frame = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(frame, dict):
                    continue
                await self._handle_frame(frame)

    async def _handle_frame(self, frame: dict[str, Any]) -> None:
        event_id_raw = frame.get("id", 0)
        event_id = int(event_id_raw) if isinstance(event_id_raw, int) and not isinstance(event_id_raw, bool) else 0
        event_type = str(frame.get("type") or "")
        data = frame.get("data")
        payload = data if isinstance(data, dict) else {}

        if event_id > self.last_event_id:
            self.last_event_id = event_id

        if event_type in ("connected", "pong"):
            return

        if event_type == "telemetry":
            self.latest_telemetry = payload
            nodes = payload.get("nodes")
            if isinstance(nodes, list):
                for node in nodes:
                    if isinstance(node, dict) and node.get("id") and isinstance(node.get("telemetry"), dict):
                        self.latest_node_telemetry[str(node["id"])] = node["telemetry"]
            return

        if event_type == "reset":
            self._logger.info("Received SBU event reset; refreshing online baselines silently")
            self._online_snapshots.clear()
            if self._options.notify_player_events:
                await self._refresh_all_online_baselines()
            return

        if not self._options.enabled:
            return

        messages = await self._translate_event(event_type, payload)
        for text in messages:
            try:
                await self._on_notify(text)
            except Exception as exc:
                self._logger.warning("Failed to dispatch SBU notification: %s", exc)

    async def _refresh_all_online_baselines(self) -> None:
        try:
            groups = await self._client.list_groups()
        except SBUError as exc:
            self._logger.debug("Could not initialize online baselines: %s", exc)
            return
        for grp in groups:
            net_id = str(grp.get("id") or "")
            if not net_id:
                continue
            try:
                players = await self._client.list_players(net_id, online=True, limit=1000)
                self._online_snapshots[net_id] = {
                    str((item.get("player") or {}).get("name") or "")
                    for item in players
                    if isinstance(item, dict) and (item.get("player") or {}).get("name")
                }
            except SBUError as exc:
                self._logger.debug("Could not snapshot online players for %s: %s", net_id, exc)

    async def _translate_event(self, event_type: str, data: dict[str, Any]) -> list[str]:
        if event_type == "node.connected" and self._options.notify_node_events:
            return [f"[SBU] 游戏节点已连接：{data.get('node_id', '?')}"]
        if event_type == "node.disconnected" and self._options.notify_node_events:
            return [f"[SBU] 游戏节点已断开：{data.get('node_id', '?')}"]
        if event_type == "node.incompatible" and (self._options.notify_error_events or self._options.notify_node_events):
            compat = data.get("compatibility") if isinstance(data.get("compatibility"), dict) else {}
            msg = compat.get("message") or data.get("message") or "版本不兼容，请更新 MC API 或插件"
            return [f"[SBU 告警] 游戏节点版本不兼容（{data.get('node_id', '?')}）：{msg}"]
        if event_type == "node.outdated" and self._options.notify_node_events:
            compat = data.get("compatibility") if isinstance(data.get("compatibility"), dict) else {}
            msg = compat.get("message") or data.get("message") or "检测到新版本可用"
            return [f"[SBU] 游戏节点版本可更新（{data.get('node_id', '?')}）：{msg}"]
        if event_type == "players.changed" and self._options.notify_player_events:
            network_id = str(data.get("network_id") or "")
            if not network_id:
                return []
            try:
                players = await self._client.list_players(network_id, online=True, limit=1000)
            except SBUError as exc:
                self._logger.debug("Failed to diff players for %s: %s", network_id, exc)
                return []
            current = {
                str((item.get("player") or {}).get("name") or "")
                for item in players
                if isinstance(item, dict) and (item.get("player") or {}).get("name")
            }
            if network_id not in self._online_snapshots:
                # Establish baseline silently on first sight to avoid join spam.
                self._online_snapshots[network_id] = current
                return []
            previous = self._online_snapshots[network_id]
            self._online_snapshots[network_id] = current
            messages: list[str] = []
            for name in sorted(current - previous):
                messages.append(f"[{network_id}] 玩家 {name} 加入了游戏")
            for name in sorted(previous - current):
                messages.append(f"[{network_id}] 玩家 {name} 离开了游戏")
            return messages
        if event_type == "bindings.changed" and self._options.notify_binding_events:
            return [f"[{data.get('network_id', 'SBU')}] 绑定/白名单列表已变更"]
        if event_type == "blacklist.changed" and self._options.notify_blacklist_events:
            return [f"[{data.get('network_id', 'SBU')}] 黑名单列表已变更"]
        if event_type == "adapter.error" and self._options.notify_error_events:
            return [f"[SBU 告警] 机器人适配器异常：{data.get('connection_id', '?')}"]
        if event_type == "delivery.failed" and self._options.notify_error_events:
            target = data.get("connection_id") or data.get("node_id") or "?"
            err_code = data.get("error_code") or "UNKNOWN"
            return [f"[SBU 告警] 消息投递失败（{target}）：{err_code}"]
        if event_type == "kick.unconfirmed" and self._options.notify_error_events:
            return [f"[SBU 告警] 踢出操作未获节点确认：{data.get('node_id', '?')}"]
        if event_type == "render.failed" and self._options.notify_error_events:
            return [f"[SBU 告警] 图片渲染失败：{data.get('template_id', '?')}"]
        return []
