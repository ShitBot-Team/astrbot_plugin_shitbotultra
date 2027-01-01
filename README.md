# astrbot_plugin_shitbotultra

把 AstrBot（v4，`>=4.16,<5`）连到 ShitBotUltra Core 的插件。ShitBotUltra Core 继续负责游戏侧的登录验证、白名单、绑定、黑名单、背包/TPS 和图片渲染，AstrBot 负责 AI 对话和聊天入口。

不要把同一个机器人账号或 QQ 官方 AppID 同时登录在 AstrBot 和 ShitBotUltra 上，会互相顶掉线或重复回复。

## 安装

1. 把 `astrbot_plugin_shitbotultra` 文件夹放进 AstrBot 的 `data/plugins/`。
2. 安装依赖（用 Docker 或 Python 虚拟环境时，进到运行 AstrBot 的环境或容器里执行）：

```bash
pip install -r data/plugins/astrbot_plugin_shitbotultra/requirements.txt
```

3. 重启 AstrBot 或在插件管理里加载，然后在插件配置页填好下面几项。

## 配置

| 配置项 | 说明 |
| --- | --- |
| `base_url` | Core 地址，如 `http://127.0.0.1:17880`（只填协议、地址和端口，不要带 `/api` 或密码） |
| `admin_token` / `token_env` | 改掉了默认密码 `admin123` 或跨机访问时必填（Core 拒绝跨机使用 `admin123`）。推荐留空 `admin_token`，在环境变量里设 `SBU_ADMIN_TOKEN` |
| `client_name` | 默认 `sbu-astrbot`，一般不用改 |
| `default_network_id` / `default_node_id` | 在 Core 后台“连接与路由”查看；留空会自动选第一个群组和节点 |

想把玩家上下线推到群里时，先在目标群发 `/sbu umo` 拿到该群标识（类似 `qq_main:GroupMessage:123456789`），填进 `notify_targets` 列表（多个群就加多项），再打开 `enable_event_push`。断线会自动重连并按游标续传，令牌不会放进 URL。

## 指令

普通只读查服指令所有人可用：

- `/sbu status`、`/sbu groups`、`/sbu online`、`/sbu players`、`/sbu bindings`
- `/sbu inventory <玩家名> [服务器ID] [群组ID]`
- `/sbu tps [节点ID]`
- `/sbu render <online|profile|inventory|performance> [目标] [群组/服务器ID]`（没配浏览器自动回纯文字）
- `/sbu umo`、`/sbu help`

`enable_llm_tools` 默认开启，但只向 AI 开放只读查询（状态、群组、在线玩家、绑定、背包、TPS），不会让 AI 踢人或执行控制台命令。

管理指令默认全部关闭，且只有 AstrBot 管理员或 `admin_user_ids` 列表（格式 `platform_id:sender_id`，如 `qq_main:USER_OPENID`）里的用户可用：

- 开启 `enable_write_actions`：`/sbu bind <玩家名> [群组ID] [UUID]`（绑定平台记为 `astrbot.<平台名>`，不和原生 QQ 官方 / OneBot 混用）、`/sbu unbind <玩家名> [群组ID]`、`/sbu blacklist list [群组ID] | add <玩家名> [原因] | remove <玩家名>`、`/sbu say <消息内容>`
- 开启 `enable_admin_commands`：`/sbu kick <玩家名> [原因]`、`/sbu cmd <控制台命令>`（开头不要带 `/`）

喊话、踢人、执行命令如果超时不确定是否成功，插件不会自动重试。

## 当前限制与测试

Core 目前只有一个全权限管理员密码，还没有受限作用域 API Key。跨公网连接建议套 HTTPS 并限制来源 IP，同时保持上面两个写入/管理开关关闭。

运行测试：

```bash
python -m unittest discover -s tests -v
```
