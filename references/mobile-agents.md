# 手机端 Personal Agent 对接指南（扣子 Coze / 蚂蚁灵光 2.0 / OpenAI Actions / 美团小美）

WayGo 原生遵循「**一套核心逻辑，三种通用接入面**」设计：
1. **标准 Skill（`SKILL.md` + `scripts/waygo.py` CLI）**：给 Antigravity、Claude Code 及支持 Skill/CLI 的 Agent 直接使用。
2. **标准 MCP Server（`scripts/mcp_server.py`，纯标准库 stdio JSON-RPC 2.0）**：给支持 MCP 的桌面/手机端 Personal Agent 直接挂载。
3. **标准 OpenAPI HTTP Bridge（`scripts/http_bridge.py`，自动生成 `openapi.json`）**：给手机端云端 Agent（扣子 Coze 自定义插件、OpenAI GPT Actions / Dots / Muse 类工具）远程调用。

---

## 面向多人试用

个人模式可读写行程并连接飞书。多人产品请单独部署[只读查询模式](domestic-search.md#多人试用和公开发布)，使用 `--search-only` 启动并导出 OpenAPI。国内上游由运营方按授权启用，不向普通用户索取开发者凭证。

## 一、各平台适配矩阵与诚实边界

| 平台 | 接入自由度 | 推荐接入方式 | 说明 |
|---|---|---|---|
| **字节 扣子（Coze）** | ★★★★★ 高 | **方式 A（完整版）**：导入 `openapi.json` 为自定义插件 + 配置飞书发布渠道<br>**方式 B（零部署轻量版）**：直接复用 WayGo 提示词 + Coze 内置联网搜索/飞书官方插件 | 手机端体验最好，支持飞书/豆包/独立 App 多端对话 |
| **蚂蚁 灵光 2.0** | ★★★★☆ 中高 | **MCP 接入（`scripts/mcp_server.py`）** 或 **Skill + CLI** / HTTP 工具 | 契合其跨平台比价、行程查询与生活事务定位；按需挂载 WayGo 工具集 |
| **OpenAI 系手机 Agent（ChatGPT Actions / Dots / Muse 等）** | ★★★★☆ 中高 | **OpenAPI Schema（`--dump-openapi`）** 或 **MCP** | 通过标准 OpenAPI 3.0 插件规范或 MCP 协议复用全部 WayGo 工具 |
| **美团 小美** | ★☆☆☆☆ 封闭 | **仅作本地生活核价与下单/取号终点（不可导入第三方 Skill）** | 平台内置 DeepSkill 封闭闭环，不支持用户自建 `SKILL.md`；由 WayGo 生成美团酒店/大众点评深链与取号时间提醒，在美团 App / 小美中完成最终领券与取号 |

---

## 二、接入字节 扣子（Coze）步骤

### 方式 A：完整插件接入（解锁 12306 实时查票、高德通勤核验、透明比价、天气 Plan B、增量改行程与飞书三件套）
1. **导出 OpenAPI 3.0 协议文件**：
   ```bash
   python3 scripts/http_bridge.py --dump-openapi --public-url "https://<你的HTTPS公网域名>" > waygo-openapi.json
   ```
2. **安全启动 HTTP Bridge**（部署在轻量云主机或通过受控 HTTPS 隧道暴露，**必须设置 `WAYGO_BRIDGE_TOKEN`**）：
   ```bash
   export WAYGO_BRIDGE_TOKEN="替换为你自己的随机强密钥"
   python3 scripts/http_bridge.py --host 0.0.0.0 --port 8765 --public-url "https://<你的HTTPS公网域名>"
   ```
3. **在扣子（Coze）平台导入插件**：
   - 进入「工作空间 → 插件 → 创建插件 → 基于已有服务通过 JSON/YAML 导入」，粘贴 `waygo-openapi.json`。
   - 鉴权方式选择 **Service / Header Token（`Authorization: Bearer <WAYGO_BRIDGE_TOKEN>`）**。
4. **在扣子智能体中配置人设与工作流**：
   - 将 `SKILL.md` 的六阶段交互规则（4 张灵感卡、只算硬性现金隐性成本、时间独立展示、写飞书前必先 `confirm=false` Dry-run 预览）填入 Coze「人设与回复逻辑」。
   - 在 Coze「发布」页面一键勾选 **飞书 / 豆包 / 扣子手机端**，即可在手机上随时查票比价、复查天气与微调行程。

### 方式 B：零服务器纯提示词轻量版（不想部署任何 HTTP 服务时）
- 在 Coze 新建智能体 → 开启 Coze 内置插件（联网搜索、高德地图、飞书日历/飞书文档官方插件）→ 直接复制 `SKILL.md` + `references/discovery-funnel.md` + `references/price-comparison.md` 的方法论规则到 Coze 提示词即可运行 80% 核心体验。

---

## 三、接入蚂蚁灵光 2.0 及其他 MCP 兼容 Personal Agent

1. **本地/托管 MCP 配置示例**（纯 Python 3 零依赖，无需 `pip install`）：
   ```json
   {
     "mcpServers": {
       "waygo": {
         "command": "python3",
         "args": ["/绝对路径/waygo/scripts/mcp_server.py"],
         "env": {
           "WAYGO_HOME": "~/.config/waygo"
         }
       }
     }
   }
   ```
2. **可用工具以 `tools/list` 为准**。按用途查找时可参考下表。

   | 用途 | MCP 工具 |
   |---|---|
   | 档案与行程 | `waygo_status`、`waygo_profile_get`、`waygo_profile_update`、`waygo_trip_create`、`waygo_trip_list`、`waygo_trip_get`、`waygo_trip_update`、`waygo_trip_itinerary_patch` |
   | 往返决策和本地存档 | `waygo_decide_trip`、`waygo_apply_plan`（[预览和确认流程](domestic-search.md#确认方案与生成行程)） |
   | 查价与错峰 | `waygo_quick_search`、`waygo_domestic_search`、`waygo_travel_guides`、`waygo_generate_links`、`waygo_12306_query`、`waygo_train_quotes`、`waygo_flight_quotes`、`waygo_hotel_quotes`、`waygo_compare_quotes`、`waygo_compare_offpeak` |
   | 天气、提醒与复查 | `waygo_check_weather`、`waygo_generate_reminders`、`waygo_generate_checklist`、`waygo_monitor_trip` |
   | 地图 | `waygo_amap_poi`、`waygo_amap_route`、`waygo_geocode_place`、`waygo_transfer_route`、`waygo_render_route_map` |
   | 飞书 | `waygo_feishu_auth_begin`、`waygo_feishu_auth_poll`、`waygo_feishu_sync` |

   国内机酒先按[国内平台说明](domestic-search.md)查价，也可使用 [Wego 公开 MCP](price-comparison.md#wego-机票和住宿报价)。火车票可用内置 `waygo_12306_query`，也可在运行 WayGo 的机器上[配置可选的 12306 MCP](price-comparison.md#可选的-12306-实时车票查询)。地图定位用 `city` 和 `place` 查询，未配置高德时可使用免密钥服务。将返回的 `lat`、`lng` 和 `coord_sys` 一起传给地图的 `stops`，避免坐标偏移。同步飞书和发送地图都先用 `confirm=false` 预览，用户明确确认后再写入。

---

## 四、接入 OpenAI 系 Personal Agent（Actions / Dots / Muse 类）

- 若目标客户端支持 **OpenAPI Custom Actions**：直接导入 `waygo-openapi.json`（由 `http_bridge.py --dump-openapi` 生成），配置 Bearer Token 鉴权。
- 若目标客户端支持 **MCP**：直接挂载 `scripts/mcp_server.py`。
- **安全提醒**：公网暴露 HTTP Bridge 时务必使用 HTTPS 反向代理（如 Caddy/Nginx/Cloudflare Tunnel）并强制开启 `WAYGO_BRIDGE_TOKEN`，绝不裸奔 HTTP 公网端口。

---

## 五、在手机端 Personal Agent 中配置定时巡检与快捷交互

借助手机端 Personal Agent 原生的**云端定时触发器** + WayGo 的 `/api/monitor`（或 MCP 工具 `waygo_monitor_trip`），无需在本地配置任何后台守护进程，即可实现「手机主动弹窗 + 点一下继续对话」的闭环体验：

### 1. 推荐的 3 类手机端定时任务模板

| 定时任务 | 建议频率 | 触发动作 | 仅在何时弹窗打扰（防刷屏） |
|---|---|---|---|
| **行前天气与 Plan B 预警** | 出发前 3 天起，每天早 `08:30` | 调用 `monitorTripStatus` / `waygo_monitor_trip` | 仅当 `should_notify == true`（降雨概率 ≥50% 或温差 ≥12°C）时推送，并附「一键切换室内 Plan B」按钮/快捷回复 |
| **票价/酒店降价复查** | 锁定前每天早 `09:00` 与晚 `20:00`（夜间 22:00-08:00 静默） | 结合 App 联网搜索或新报价快照调用 `monitorTripStatus` | 仅当跌破 `target_price`、降价 ≥ ¥30 或涨价预警 ≥ ¥80 时推送 |
| **行中每日晨报与取号提醒** | 行程期间每天早 `08:00` | 读取当日 `itinerary` 与 `reminders` | 推送今日动线、天气穿衣提示、必预约/线上取号时间窗，支持用户直接回复“明天预报下雨，帮我切到室内 Plan B”或微调当日站点 |

### 2. 扣子（Coze）定时触发器配置示例
- 在扣子智能体编排页开启 **触发器（Trigger）→ 定时触发**，填写任务指令：
  > “每天早上 08:30 调用 `monitorTripStatus` 检查当前进行中或 7 天内出发的行程 `trip_id`。若 `should_notify` 为 `true`，用简洁清单推送到手机/飞书并询问是否切换 Plan B；若为 `false` 则静默不打扰。”

### 3. 蚂蚁灵光 2.0 长期事务配置示例
- 挂载 WayGo MCP（`waygo_12306_query`、`waygo_amap_route`、`waygo_monitor_trip`、`waygo_compare_quotes`、`waygo_trip_itinerary_patch`）后，直接在手机端用自然语言创建长期任务：
  > “帮我每天上午 9 点用 WayGo 复查下周去成都的天气和酒店价格快照，有下雨预警或低于 450/晚就提醒我。”

### 4. 与飞书日历的职责分工（双保险）
- **精准到分钟的硬节点**（12306 放票、博物馆 20:00 抢票、航班值机、出发去机场、餐厅提前 90 分钟取号）→ **优先写飞书日历**，由飞书原生闹钟准点强提醒。
- **需要联网判断与连续对话的弹性事务**（查 12306 余票、查天气切 Plan B、查降价、临时改行程）→ **交给手机端 Personal Agent（扣子 / 灵光 2.0 / OpenAI Agent）定时触发与交互**。
