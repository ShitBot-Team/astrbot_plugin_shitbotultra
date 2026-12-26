# astrbot_plugin_shitbotultra

将 **AstrBot** 连接到 **ShitBotUltra Core** 管理 API（方案 A）的插件，适用于 AstrBot v4（`>=4.16,<5`）。

> 职责边界：AI 对话、LLM Tool 调用和多平台机器人入口由 **AstrBot** 负责；Minecraft Bridge v1、登录门控、白名单、绑定、黑名单、背包/TPS 与模板图片渲染仍以 **ShitBotUltra Core** 为唯一权威源。**请勿同时在 AstrBot 和 ShitBotUltra 上登录同一个机器人账号/AppID。**

## 功能概览

- **只读查服指令**：`/sbu status`、`/sbu groups`、`/sbu online`、`/sbu players`、`/sbu bindings`、`/sbu inventory`、`/sbu tps`、`/sbu umo`、`/sbu help`
- **模板图片渲染**：`/sbu render <online|profile|inventory|performance> [目标]`（渲染服务不可用时自动回退纯文本）
- **只读 LLM Tools**：`sbu_get_status`、`sbu_list_groups`、`sbu_list_online_players`、`sbu_list_bindings`、`sbu_get_inventory`、`sbu_get_server_tps`
- **实时事件推送**：通过 `POST /api/v1/ws/ticket` 获取一次性票据并连接 `GET /api/v1/ws`，支持节点上下线、玩家上下线（基于 `players.changed` 差量计算）、绑定/黑名单变更和告警推送，并支持断线退避重连与 `after` 游标续传
- **受控管理指令**（默认全部关闭，强制管理员校验）：`/sbu bind`、`/sbu unbind`、`/sbu blacklist`、`/sbu say`、`/sbu kick`、`/sbu cmd`

## 安装方式

1. 将 `astrbot_plugin_shitbotultra` 目录放到 AstrBot 的 `data/plugins/` 目录下。
2. 安装依赖：
   ```bash
   pip install -r data/plugins/astrbot_plugin_shitbotultra/requirements.txt
   ```
3. 重启 AstrBot 或在 WebUI 插件管理中加载本插件，并按需填写配置。

## 关键配置与安全说明

- `base_url`：ShitBotUltra Core 地址（仅 `scheme://host:port`，不要带路径、查询参数或密码）。
- `admin_token` / `token_env`：非本机回环访问必填，且 Core 会拒绝默认口令 `admin123`。推荐留空 `admin_token` 并通过环境变量（默认 `SBU_ADMIN_TOKEN`）注入。
- `client_name`：默认 `sbu-astrbot`，自动作为 `X-SBU-Client` 请求头（以及 WS `sbu` 参数）发送。
- **身份隔离**：`/sbu bind` 写入的 `owner.platform` 默认为 `astrbot.<platform_name>`（配合 `scope` 与 `sender_id`），不会与 SBU 原生 `qq.official` 或 `onebot.v11` 身份混用。
- **无盲目重试**：`chat.send`、`player.kick`、`command.execute` 超时或返回 `RESULT_UNKNOWN`（HTTP 504）时，插件绝不会自动重试。
- **WebSocket 鉴权安全**：实时事件流通过 `POST /api/v1/ws/ticket` 申请 30 秒一次性票据建连，Bearer Token 不会出现在 URL 中；`id=0` 的 `connected` / `pong` / `telemetry` 帧不会推进 `after` 游标。
- **高危开关默认关闭**：`enable_write_actions` 与 `enable_admin_commands` 默认均为 `false`，LLM Tools 仅开放只读查询。
- 若启用实时事件推送，先在目标群聊发送 `/sbu umo` 获取 `unified_msg_origin`，填入 `notify_targets` 后开启 `enable_event_push`。

## 当前限制

ShitBotUltra Core 当前的 `/api/v1/*` 为管理员全权限接口（尚无 Scoped API Key）。若需跨公网连接或给普通 AI 场景接入，建议配合反向代理 HTTPS 限制访问来源，并保持本插件的写入/高危开关关闭，直到 Core 补齐受限作用域 Token。

## 运行测试

```bash
python -m unittest discover -s tests -v
```
