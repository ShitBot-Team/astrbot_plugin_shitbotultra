"""Pure formatting and identity helpers for astrbot_plugin_shitbotultra."""

from __future__ import annotations

import re
from typing import Any

_BAD_ID_CHARS = re.compile(r"[\x00-\x1f\x7f\s]+")


def sanitize_id_part(value: str, *, fallback: str = "unknown", max_len: int = 128) -> str:
    cleaned = _BAD_ID_CHARS.sub("_", (value or "").strip()).strip("_")
    if not cleaned:
        cleaned = fallback
    return cleaned[:max_len]


def build_scoped_owner(
    *,
    platform_prefix: str,
    platform_name: str,
    scope: str,
    sender_id: str,
) -> tuple[str, str, str]:
    """Return strictly scoped (platform, scope, id) for SBU bindings.

    Never mixes AstrBot identities with SBU native qq.official or onebot.v11
    namespaces unless the operator explicitly overrides the prefix.
    """
    prefix = sanitize_id_part(platform_prefix, fallback="astrbot", max_len=64)
    plat_suffix = sanitize_id_part(platform_name, fallback="default", max_len=128)
    platform = f"{prefix}.{plat_suffix}"[:256]
    norm_scope = sanitize_id_part(scope, fallback="default", max_len=256)
    norm_id = (sender_id or "").strip()
    if not norm_id or len(norm_id) > 256 or any(ord(ch) < 32 or ord(ch) == 127 for ch in norm_id):
        raise ValueError("发送者 ID 无效，无法生成绑定身份")
    return platform, norm_scope, norm_id


def format_duration(seconds: int | float | None) -> str:
    if seconds is None:
        return "0s"
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)


def format_bytes(num_bytes: int | float | None) -> str:
    if not num_bytes or num_bytes <= 0:
        return "0 B"
    val = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if val < 1024 or unit == "TiB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.1f} TiB"


def format_dashboard(status: dict[str, Any], dashboard: dict[str, Any]) -> str:
    counts = dashboard.get("counts") or {}
    version = status.get("version") or status.get("core_version") or "unknown"
    state = status.get("state") or status.get("status") or "running"
    lines = [
        f"ShitBotUltra Core 状态：{state}（版本 {version}）",
        f"节点连接：{dashboard.get('connected_nodes', 0)}/{dashboard.get('nodes', 0)}",
        f"适配器：{dashboard.get('connected_adapters', 0)}/{dashboard.get('enabled_adapters', 0)}（共配置 {dashboard.get('adapters', 0)}）",
        (
            f"玩家统计：在线 {counts.get('online', 0)} | "
            f"已绑定 {counts.get('bound', 0)} | "
            f"仅白名单 {counts.get('whitelist_only', 0)} | "
            f"总记录 {counts.get('players', 0)}"
        ),
    ]
    networks = dashboard.get("networks") or []
    if networks:
        lines.append("服务器群组：")
        for net in networks:
            nc = net.get("counts") or {}
            lines.append(
                f"  - {net.get('id')}（{net.get('identity_mode')}）："
                f"在线 {nc.get('online', 0)} / 节点 {net.get('connected', 0)}/{net.get('nodes', 0)}"
            )
    return "\n".join(lines)


def format_groups(groups: list[dict[str, Any]]) -> str:
    if not groups:
        return "当前没有配置任何服务器群组。"
    lines = [f"服务器群组列表（共 {len(groups)} 个）："]
    for grp in groups:
        counts = grp.get("counts") or {}
        nodes = grp.get("nodes") or []
        online_nodes = sum(1 for n in nodes if n.get("connected"))
        wl = "开启" if grp.get("whitelist_enabled") else "关闭"
        name = grp.get("name") or grp.get("id")
        lines.append(
            f"- {grp.get('id')}（{name}） | 模式={grp.get('identity_mode')} | 白名单={wl} | "
            f"节点={online_nodes}/{len(nodes)} | 在线={counts.get('online', 0)} | "
            f"绑定={counts.get('bound', 0)} | 黑名单={grp.get('blacklist_count', 0)}"
        )
        for node in nodes:
            mark = "在线" if node.get("connected") else "离线"
            lines.append(f"    · {node.get('id')}（server_id={node.get('server_id')}）：{mark}")
    return "\n".join(lines)


def format_players(network_id: str, players: list[dict[str, Any]], *, online_only: bool) -> str:
    label = "在线玩家" if online_only else "玩家记录"
    if not players:
        return f"[{network_id}] 当前没有{label}。"
    lines = [f"[{network_id}] {label}（共 {len(players)} 人）："]
    for item in players:
        player = item.get("player") or {}
        name = player.get("name") or "?"
        online = "在线" if item.get("online") else "离线"
        node_id = item.get("node_id") or "-"
        playtime = format_duration(item.get("total_seconds"))
        lines.append(f"- {name} | {online} | 节点={node_id} | 累计={playtime}")
    return "\n".join(lines)


def format_profile(profile: dict[str, Any]) -> str:
    player = profile.get("player") or {}
    name = player.get("name") or "?"
    mode = player.get("identity_mode") or "?"
    online = "在线" if profile.get("online") else "离线"
    lines = [
        f"玩家资料：{name}（{mode}）",
        f"- 网络: {profile.get('network_id') or '-'}",
        f"- 状态: {online}",
        f"- 所在节点: {profile.get('node_id') or '-'}",
        f"- 累计时长: {format_duration(profile.get('total_seconds'))}",
    ]
    if profile.get("last_seen_at"):
        lines.append(f"- 最近在线: {profile['last_seen_at']}")
    return "\n".join(lines)


def format_bindings(network_id: str, bindings: list[dict[str, Any]]) -> str:
    if not bindings:
        return f"[{network_id}] 当前没有绑定或白名单记录。"
    lines = [f"[{network_id}] 绑定/白名单（共 {len(bindings)} 条）："]
    for rec in bindings:
        player = rec.get("player") or {}
        name = player.get("name") or "?"
        mode = player.get("identity_mode") or "?"
        owner = rec.get("owner")
        if isinstance(owner, dict) and owner.get("id"):
            owner_text = f"{owner.get('platform')}:{owner.get('scope')}:{owner.get('id')}"
        else:
            owner_text = "（无账号白名单）"
        lines.append(f"- {name}（{mode}） -> {owner_text}")
    return "\n".join(lines)


def format_blacklist(group_id: str, entries: list[dict[str, Any]]) -> str:
    if not entries:
        return f"[{group_id}] 黑名单为空。"
    lines = [f"[{group_id}] 黑名单（共 {len(entries)} 条）："]
    for entry in entries:
        name = entry.get("player_name") or "?"
        reason = entry.get("reason") or "未填写原因"
        lines.append(f"- {name}：{reason}")
    return "\n".join(lines)


def _extract_inventory_items(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("items", "slots", "inventory", "contents"):
            val = data.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def format_inventory(snapshot: dict[str, Any], *, max_items: int = 36) -> str:
    player = snapshot.get("player") or {}
    name = player.get("name") or "?"
    captured = snapshot.get("captured_at") or "未知"
    items = _extract_inventory_items(snapshot.get("data"))
    non_empty = [
        item
        for item in items
        if (item.get("id") or item.get("material") or item.get("type") or item.get("name"))
    ]
    lines = [f"玩家 {name} 背包快照（采集于 {captured}，非空物品 {len(non_empty)} 格）："]
    if not non_empty:
        if not items and snapshot.get("data"):
            lines.append("（原始快照格式暂不支持文本展开，可尝试 /sbu render inventory 渲染图片）")
        else:
            lines.append("（背包为空）")
        return "\n".join(lines)
    for item in non_empty[:max_items]:
        item_name = item.get("display_name") or item.get("name") or item.get("material") or item.get("id") or "?"
        amount = item.get("count") or item.get("amount") or 1
        slot = item.get("slot")
        prefix = f"[{slot}] " if slot is not None else ""
        lines.append(f"  {prefix}{item_name} x{amount}")
    if len(non_empty) > max_items:
        lines.append(f"  ... 其余 {len(non_empty) - max_items} 项已省略")
    return "\n".join(lines)


def format_performance(node_id: str, perf: dict[str, Any]) -> str:
    tps = perf.get("tps")
    tps_text = f"{tps:.2f}" if isinstance(tps, (int, float)) else "N/A"
    tps_5m = perf.get("tps_5m")
    tps_15m = perf.get("tps_15m")
    mspt = perf.get("mspt")
    cpu = perf.get("cpu_percent")

    lines = [f"节点 {node_id} 性能："]
    tps_line = f"- TPS: {tps_text}"
    if isinstance(tps_5m, (int, float)) or isinstance(tps_15m, (int, float)):
        t5 = f"{tps_5m:.2f}" if isinstance(tps_5m, (int, float)) else "N/A"
        t15 = f"{tps_15m:.2f}" if isinstance(tps_15m, (int, float)) else "N/A"
        tps_line += f"（5m: {t5}, 15m: {t15}）"
    lines.append(tps_line)
    if isinstance(mspt, (int, float)):
        lines.append(f"- MSPT: {mspt:.2f} ms")
    lines.append(f"- 在线人数: {perf.get('online_players', 0)}/{perf.get('max_players', 0)}")
    used_mem = perf.get("used_memory_bytes")
    max_mem = perf.get("max_memory_bytes")
    if used_mem or max_mem:
        lines.append(f"- JVM 内存: {format_bytes(used_mem)} / {format_bytes(max_mem)}")
    sys_used = perf.get("system_used_memory_bytes")
    sys_total = perf.get("system_total_memory_bytes")
    if sys_used or sys_total:
        lines.append(f"- 系统内存: {format_bytes(sys_used)} / {format_bytes(sys_total)}")
    if isinstance(cpu, (int, float)):
        lines.append(f"- CPU: {cpu:.1f}%")
    if perf.get("measured_at"):
        lines.append(f"- 采样时间: {perf['measured_at']}")
    return "\n".join(lines)


def format_help() -> str:
    return "\n".join([
        "ShitBotUltra 插件指令（/sbu）：",
        "只读查询：",
        "  /sbu status — Core 运行状态与概览",
        "  /sbu groups — 服务器群组与节点列表",
        "  /sbu online [群组ID] — 查看在线玩家",
        "  /sbu players [群组ID] — 查看历史玩家记录",
        "  /sbu bindings [群组ID] — 查看绑定与白名单",
        "  /sbu inventory <玩家名> [服务器ID] [群组ID] — 查看背包快照",
        "  /sbu tps [节点ID] — 查看节点 TPS 与内存",
        "  /sbu render <online|profile|inventory|performance> [目标] — 渲染图片（无浏览器时回退文本）",
        "  /sbu umo — 查看当前会话 UMO（用于配置事件推送目标）",
        "管理写入（默认关闭，需管理员权限）：",
        "  /sbu bind <玩家名> [群组ID] [UUID] — 绑定玩家到当前会话账号",
        "  /sbu unbind <玩家名> [群组ID] — 解绑玩家",
        "  /sbu blacklist list [群组ID] | add <玩家名> [原因] | remove <玩家名>",
        "  /sbu say <内容> — 向默认节点广播游戏内聊天",
        "  /sbu kick <玩家名> [原因] — 踢出玩家（需开启高危指令）",
        "  /sbu cmd <控制台命令> — 执行节点控制台命令（需开启高危指令，不带前导 /）",
    ])
