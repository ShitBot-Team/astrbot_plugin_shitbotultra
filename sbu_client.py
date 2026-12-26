"""Async HTTP client for the ShitBotUltra Core Management API (/api/v1/*).

Matches api/admin/v1/openapi.yaml strictly because Core enforces
DisallowUnknownFields() on JSON request bodies, X-SBU-Client validation,
and non-loopback Bearer authentication.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

SBU_CLIENT_PATTERN = re.compile(r"^sbu([-/][a-zA-Z0-9_.-]{1,32})?$")
DEFAULT_ADMIN_TOKEN = "admin123"
MAX_RENDER_BYTES_DEFAULT = 16 * 1024 * 1024


class SBUError(Exception):
    """Base error for ShitBotUltra client failures."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "SBU_ERROR",
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


class SBUConfigError(SBUError):
    """Raised when local plugin configuration is invalid."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="CONFIG_INVALID")


class SBUUnknownResultError(SBUError):
    """Raised when a side-effecting action may or may not have executed.

    Callers MUST NOT automatically retry after this error.
    """

    def __init__(self, message: str, *, status_code: int | None = 504) -> None:
        super().__init__(message, code="RESULT_UNKNOWN", status_code=status_code)


def _validate_base_url(raw: str) -> str:
    value = (raw or "").strip().rstrip("/")
    if not value:
        raise SBUConfigError("base_url 不能为空")
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise SBUConfigError("base_url 必须是以 http:// 或 https:// 开头的有效地址")
    if parsed.username or parsed.password:
        raise SBUConfigError("base_url 不能包含用户名或密码")
    if parsed.path not in ("", "/"):
        raise SBUConfigError("base_url 不能包含子路径（请填到端口为止，例如 http://127.0.0.1:8080）")
    if parsed.query or parsed.fragment:
        raise SBUConfigError("base_url 不能包含查询参数或 fragment")
    return f"{parsed.scheme}://{parsed.netloc}"


def _validate_client_name(raw: str) -> str:
    value = (raw or "sbu-astrbot").strip()
    if not SBU_CLIENT_PATTERN.fullmatch(value):
        raise SBUConfigError(
            "client_name 必须匹配 ^sbu([-/][a-zA-Z0-9_.-]{1,32})?$，例如 sbu-astrbot"
        )
    return value


def _path_seg(value: str, label: str = "path parameter") -> str:
    text = (value or "").strip()
    if not text or "\x00" in text:
        raise SBUError(f"{label} 不能为空或包含空字符", code="INVALID_INPUT")
    return quote(text, safe="")


@dataclass(frozen=True)
class SBUClientSettings:
    base_url: str
    admin_token: str = ""
    client_name: str = "sbu-astrbot"
    request_timeout: float = 10.0
    action_timeout: float = 15.0
    render_timeout: float = 30.0
    max_render_bytes: int = MAX_RENDER_BYTES_DEFAULT

    @classmethod
    def from_mapping(cls, cfg: dict[str, Any]) -> SBUClientSettings:
        base_url = _validate_base_url(str(cfg.get("base_url", "http://127.0.0.1:8080")))
        client_name = _validate_client_name(str(cfg.get("client_name", "sbu-astrbot")))
        token = str(cfg.get("admin_token", "") or "").strip()
        if not token:
            token_env = str(cfg.get("token_env", "SBU_ADMIN_TOKEN") or "").strip()
            if token_env:
                token = os.environ.get(token_env, "").strip()
        if any(ch in token for ch in ("\r", "\n", "\x00")):
            raise SBUConfigError("admin_token 不能包含换行或空字符")

        def _clamp_float(key: str, default: float, lo: float, hi: float) -> float:
            try:
                val = float(cfg.get(key, default))
            except (TypeError, ValueError):
                val = default
            return max(lo, min(hi, val))

        def _clamp_int(key: str, default: int, lo: int, hi: int) -> int:
            try:
                val = int(cfg.get(key, default))
            except (TypeError, ValueError):
                val = default
            return max(lo, min(hi, val))

        return cls(
            base_url=base_url,
            admin_token=token,
            client_name=client_name,
            request_timeout=_clamp_float("request_timeout_seconds", 10.0, 1.0, 120.0),
            action_timeout=_clamp_float("action_timeout_seconds", 15.0, 1.0, 120.0),
            render_timeout=_clamp_float("render_timeout_seconds", 30.0, 3.0, 180.0),
            max_render_bytes=_clamp_int(
                "max_render_bytes",
                MAX_RENDER_BYTES_DEFAULT,
                64 * 1024,
                64 * 1024 * 1024,
            ),
        )

    def build_ws_url(self, ticket: str, after: int = 0) -> str:
        parsed = urlsplit(self.base_url)
        ws_scheme = "wss" if parsed.scheme == "https" else "ws"
        params = [
            f"sbu={quote(self.client_name, safe='')}",
            f"ticket={quote(ticket, safe='')}",
        ]
        if after > 0:
            params.append(f"after={after}")
        return f"{ws_scheme}://{parsed.netloc}/api/v1/ws?{'&'.join(params)}"


class ShitBotUltraClient:
    """Async client wrapping ShitBotUltra Core /api/v1/* endpoints."""

    def __init__(
        self,
        settings: SBUClientSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        headers: dict[str, str] = {
            "X-SBU-Client": settings.client_name,
            "Accept": "application/json",
        }
        if settings.admin_token:
            headers["Authorization"] = f"Bearer {settings.admin_token}"
        self._client = httpx.AsyncClient(
            base_url=settings.base_url,
            headers=headers,
            timeout=settings.request_timeout,
            follow_redirects=False,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def _raise_for_response(self, response: httpx.Response, *, is_action: bool = False) -> None:
        if 200 <= response.status_code < 300:
            return
        code = f"HTTP_{response.status_code}"
        message = response.reason_phrase or f"HTTP {response.status_code}"
        try:
            data = response.json()
            if isinstance(data, dict):
                err = data.get("error")
                if isinstance(err, dict):
                    code = str(err.get("code") or code)
                    message = str(err.get("message") or message)
        except Exception:
            pass
        if is_action and (response.status_code == 504 or code == "RESULT_UNKNOWN"):
            raise SBUUnknownResultError(
                f"节点动作执行结果未知（{message}），请勿自动重试，请人工核对游戏服状态。",
                status_code=response.status_code,
            )
        raise SBUError(message, code=code, status_code=response.status_code)

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float | None = None,
        is_action: bool = False,
    ) -> dict[str, Any]:
        try:
            response = await self._client.request(
                method,
                path,
                params=params,
                json=json_body,
                timeout=timeout if timeout is not None else self.settings.request_timeout,
            )
        except httpx.TimeoutException as exc:
            if is_action:
                raise SBUUnknownResultError(
                    "节点动作请求超时，无法确认是否已执行，请勿自动重试。",
                    status_code=None,
                ) from exc
            raise SBUError("连接 ShitBotUltra Core 超时", code="TIMEOUT") from exc
        except httpx.HTTPError as exc:
            raise SBUError(f"请求 ShitBotUltra Core 失败：{exc}", code="NETWORK_ERROR") from exc

        if 300 <= response.status_code < 400:
            raise SBUError(
                f"ShitBotUltra Core 返回了重定向（HTTP {response.status_code}），出于安全考虑已拒绝跟随。",
                code="REDIRECT_REFUSED",
                status_code=response.status_code,
            )
        self._raise_for_response(response, is_action=is_action)
        if not response.content:
            return {}
        try:
            payload = response.json()
        except ValueError as exc:
            raise SBUError("ShitBotUltra Core 返回了无效 JSON", code="INVALID_RESPONSE") from exc
        if not isinstance(payload, dict):
            return {"data": payload}
        return payload

    # --- Read endpoints ---

    async def get_status(self) -> dict[str, Any]:
        return await self._request_json("GET", "/api/v1/status")

    async def get_dashboard(self) -> dict[str, Any]:
        return await self._request_json("GET", "/api/v1/dashboard")

    async def get_connections(self) -> dict[str, Any]:
        return await self._request_json("GET", "/api/v1/connections")

    async def list_groups(self) -> list[dict[str, Any]]:
        data = await self._request_json("GET", "/api/v1/groups")
        items = data.get("items")
        return items if isinstance(items, list) else []

    async def get_group(self, group_id: str) -> dict[str, Any]:
        return await self._request_json("GET", f"/api/v1/groups/{_path_seg(group_id, 'group_id')}")

    async def list_players(
        self,
        network_id: str,
        *,
        online: bool | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "network_id": network_id,
            "limit": max(1, min(1000, int(limit))),
            "offset": max(0, int(offset)),
        }
        if online is True:
            params["online"] = "true"
        elif online is False:
            params["online"] = "false"
        data = await self._request_json("GET", "/api/v1/players", params=params)
        items = data.get("items")
        return items if isinstance(items, list) else []

    async def list_bindings(
        self,
        network_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        data = await self._request_json(
            "GET",
            "/api/v1/bindings",
            params={
                "network_id": network_id,
                "limit": max(1, min(1000, int(limit))),
                "offset": max(0, int(offset)),
            },
        )
        items = data.get("items")
        return items if isinstance(items, list) else []

    async def get_inventory(self, network_id: str, server_id: str, player_name: str) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/v1/inventory",
            params={
                "network_id": network_id,
                "server_id": server_id,
                "player_name": player_name,
            },
        )

    async def list_blacklist(
        self,
        group_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        data = await self._request_json(
            "GET",
            f"/api/v1/groups/{_path_seg(group_id, 'group_id')}/blacklist",
            params={
                "limit": max(1, min(1000, int(limit))),
                "offset": max(0, int(offset)),
            },
        )
        items = data.get("items")
        return items if isinstance(items, list) else []

    # --- Write endpoints ---

    async def add_binding(
        self,
        *,
        network_id: str,
        player_name: str,
        identity_mode: str,
        player_uuid: str = "",
        owner_platform: str = "",
        owner_scope: str = "",
        owner_id: str = "",
    ) -> dict[str, Any]:
        player: dict[str, Any] = {
            "name": player_name,
            "identity_mode": identity_mode,
        }
        if player_uuid:
            player["uuid"] = player_uuid
        body: dict[str, Any] = {
            "network_id": network_id,
            "player": player,
        }
        if owner_platform or owner_scope or owner_id:
            if not (owner_platform and owner_scope and owner_id):
                raise SBUError("绑定账号需要同时提供 platform、scope 与 id", code="INVALID_INPUT")
            body["owner"] = {
                "platform": owner_platform,
                "scope": owner_scope,
                "id": owner_id,
            }
        return await self._request_json("POST", "/api/v1/bindings", json_body=body)

    async def remove_binding(self, network_id: str, player_name: str) -> dict[str, Any]:
        return await self._request_json(
            "DELETE",
            f"/api/v1/bindings/{_path_seg(network_id, 'network_id')}/{_path_seg(player_name, 'player_name')}",
        )

    async def add_blacklist(
        self,
        group_id: str,
        player_name: str,
        *,
        reason: str = "",
        kick: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"player_name": player_name}
        if reason:
            body["reason"] = reason
        if kick:
            body["kick"] = True
        return await self._request_json(
            "POST",
            f"/api/v1/groups/{_path_seg(group_id, 'group_id')}/blacklist",
            json_body=body,
        )

    async def remove_blacklist(self, group_id: str, player_name: str) -> dict[str, Any]:
        return await self._request_json(
            "DELETE",
            f"/api/v1/groups/{_path_seg(group_id, 'group_id')}/blacklist/{_path_seg(player_name, 'player_name')}",
        )

    # --- Node actions (NEVER auto-retry) ---

    async def execute_node_action(
        self,
        node_id: str,
        action_type: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        return await self._request_json(
            "POST",
            f"/api/v1/nodes/{_path_seg(node_id, 'node_id')}/actions",
            json_body={"type": action_type, "payload": payload},
            timeout=self.settings.action_timeout,
            is_action=True,
        )

    # --- Rendering ---

    async def get_render_provider_data(
        self,
        provider_id: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        return await self._request_json(
            "POST",
            f"/api/v1/rendering/providers/{_path_seg(provider_id, 'provider_id')}",
            json_body=params,
            timeout=self.settings.request_timeout,
        )

    async def render_template(
        self,
        template_id: str,
        data: dict[str, Any],
        *,
        locale: str = "zh-CN",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "template_id": template_id,
            "data": data,
        }
        if locale:
            body["locale"] = locale
        return await self._request_json(
            "POST",
            "/api/v1/renders",
            json_body=body,
            timeout=self.settings.render_timeout,
        )

    async def download_render_resource(self, resource_id: str) -> tuple[bytes, str]:
        path = f"/api/v1/renders/resources/{_path_seg(resource_id, 'resource_id')}"
        try:
            async with self._client.stream(
                "GET",
                path,
                headers={"Accept": "image/png, image/jpeg, application/octet-stream"},
                timeout=self.settings.render_timeout,
            ) as response:
                if 300 <= response.status_code < 400:
                    raise SBUError(
                        f"下载渲染资源被重定向（HTTP {response.status_code}），已拒绝。",
                        code="REDIRECT_REFUSED",
                        status_code=response.status_code,
                    )
                if response.status_code < 200 or response.status_code >= 300:
                    await response.aread()
                    self._raise_for_response(response)
                content_type = response.headers.get("content-type", "image/png").split(";", 1)[0].strip()
                if content_type not in ("image/png", "image/jpeg"):
                    raise SBUError(f"不支持的渲染资源类型：{content_type}", code="INVALID_RESPONSE")
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > self.settings.max_render_bytes:
                        raise SBUError("渲染图片超过允许的最大字节数", code="RESPONSE_TOO_LARGE")
                    chunks.append(chunk)
                return b"".join(chunks), content_type
        except httpx.TimeoutException as exc:
            raise SBUError("下载渲染图片超时", code="TIMEOUT") from exc
        except httpx.HTTPError as exc:
            raise SBUError(f"下载渲染图片失败：{exc}", code="NETWORK_ERROR") from exc

    async def render_provider_image(
        self,
        *,
        provider_id: str,
        template_id: str,
        params: dict[str, Any],
        locale: str = "zh-CN",
    ) -> tuple[bytes, str, dict[str, Any]]:
        data = await self.get_render_provider_data(provider_id, params)
        result = await self.render_template(template_id, data, locale=locale)
        resource_id = str(result.get("resource_id") or "")
        if not resource_id:
            raise SBUError("渲染结果缺少 resource_id", code="INVALID_RESPONSE")
        image_bytes, mime = await self.download_render_resource(resource_id)
        return image_bytes, mime, result

    # --- WebSocket ticket ---

    async def issue_ws_ticket(self) -> str:
        data = await self._request_json("POST", "/api/v1/ws/ticket", json_body={})
        ticket = str(data.get("ticket") or "")
        if not ticket:
            raise SBUError("WebSocket 票据响应缺少 ticket", code="INVALID_RESPONSE")
        return ticket
