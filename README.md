# WayGo — 全生命周期出行规划 Skill

> 国内旅游为主，轻量兼容境外出行；纯 Python 3 标准库零外部依赖，一套核心同时支持 **Skill/CLI + MCP Server + OpenAPI HTTP Bridge**。

## 核心能力

1. **不知道去哪玩？零负担灵感决策**：读取本地偏好档案预填已知项，一句话或最多 3 问直接生成 4 张差异化灵感卡（省钱错峰档 / 松弛氛围档 / 美食打卡档 / 进阶彩蛋档），看卡微调即可拍板。
2. **多平台查价与透明比价**：覆盖 12306、携程、飞猪、美团（境外自动切换 Trip.com、Google Flights、Booking、Agoda），一键生成预填直达深链；支持「飞机 vs 高铁 vs 空铁联运」横评，显式计算**票面裸价 + 硬性隐性现金成本（接驳/托运/红眼额外住宿等）= 真实落地总现金**，并将**门到门总耗时**独立成列交由用户权衡。
3. **社媒去噪 + 双层错峰 + 精细动线**：小红书挖玩法与避雷 + 大众点评/高德（境外 Google Maps）交叉校验评分、闭馆日与通勤时间；支持日期大错峰测算、景区/餐厅微观错峰、6 类同行人画像节奏适配，每个户外日自带室内 **Plan B**。
4. **全生命周期实用工具**：Open-Meteo 零 Key 天气与 Plan B 预警、自动反推放票/抢票/值机/取号节点、行前智能打包与办证 Checklist、多人候选投票、行中预算追踪与最少转账 AA 分账、行后复盘偏好记忆。
5. **飞书三件套联动（Dry-run + 幂等）**：飞书日历 7×24 原生闹钟兜底 + 飞书云文档 + 机器人交互卡片 + 飞书多维表格（比价/投票/记账），写入前强制预览确认，按 `trip_id` 支持增量更新与一键撤销。
6. **手机端 Personal Agent 接入**：内置零依赖 `mcp_server.py`（适配蚂蚁灵光 2.0 等 MCP 客户端）与 `http_bridge.py`（一键导出 OpenAPI 3.0 适配字节扣子 Coze 自定义插件、OpenAI Actions 等），提供 `/api/monitor` 与 `waygo_monitor_trip` 供手机端设置云端定时巡检与快捷交互。

## 快速开始

### 1. 安装 Skill（Antigravity / Claude Code）

```bash
git clone https://github.com/xiao10ma/WayGo.git
cd WayGo
./install.sh
```

> 也可以直接克隆到目标目录：`git clone https://github.com/xiao10ma/WayGo.git ~/.gemini/config/skills/waygo`

### 2. 零 API Key 立即试用

```bash
# 查看状态与能力层级
python3 scripts/waygo.py status

# 设置个人常住地与偏好（保存在 ~/.config/waygo/profile.json，不进入仓库）
python3 scripts/waygo.py profile set --home-city "上海" --pace balanced

# 创建行程并生成全平台查价深链
python3 scripts/waygo.py trip create --destination "成都" --start 2026-05-10 --end 2026-05-13 --trip-id cd-may
python3 scripts/waygo.py links --trip cd-may

# 零 Key 查询天气与 Plan B 预警
python3 scripts/waygo.py weather --trip cd-may

# 自动反推放票/抢票/值机/行前3天复查提醒，并生成打包清单
python3 scripts/waygo.py reminders --trip cd-may --save
python3 scripts/waygo.py checklist --trip cd-may --tags "citywalk,food" --save
```

### 3. 可选：配置飞书三件套

详见 [references/feishu-integration.md](./references/feishu-integration.md)。凭证保存在本地权限 `600` 的 `~/.config/waygo/config.json`（或通过环境变量注入）：

```bash
python3 scripts/waygo.py config set \
  --feishu-app-id "cli_xxx" \
  --feishu-app-secret "xxx" \
  --feishu-calendar-id "primary" \
  --feishu-chat-id "oc_xxx"

# 先 Dry-run 预览，确认无误再加 --confirm 真实同步
python3 scripts/waygo.py feishu preview --trip cd-may
python3 scripts/waygo.py feishu sync --trip cd-may --confirm
```

### 4. 可选：接入手机端 Personal Agent（扣子 Coze / 蚂蚁灵光 2.0 / OpenAI Actions）

详见 [references/mobile-agents.md](./references/mobile-agents.md)：

- **MCP 模式**：挂载 `python3 scripts/mcp_server.py`
- **OpenAPI 插件模式（扣子 Coze 等）**：
  ```bash
  python3 scripts/http_bridge.py --dump-openapi --public-url "https://<你的HTTPS域名>" > waygo-openapi.json
  ```

## 目录结构

```text
.
├── SKILL.md                  # Skill 主入口与六阶段工作流
├── install.sh                # 一键软链安装脚本
├── references/               # 按需加载的领域参考指南
│   ├── discovery-funnel.md
│   ├── price-comparison.md
│   ├── itinerary-social.md
│   ├── international-lite.md
│   ├── feishu-integration.md
│   └── mobile-agents.md
├── scripts/
│   ├── waygo.py              # 统一 CLI 入口
│   ├── mcp_server.py         # stdio MCP Server（JSON-RPC 2.0）
│   ├── http_bridge.py        # OpenAPI 3.0 HTTP Bridge
│   └── lib/                  # 纯标准库核心模块
└── tests/
    └── test_waygo.py         # 单元测试与端到端测试
```

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```
