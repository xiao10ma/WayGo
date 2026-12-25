# 阶段 4：飞书三件套集成、日历兜底提醒与安全同步协议

WayGo 不引入 OpenClaw 或后台常驻守护进程，采用 **「飞书日历原生闹钟 7×24 兜底 + 手动按需触发复查」** 的零运维架构。

---

## 一、飞书三件套分工

1. **飞书日历（Calendar）— 100% 云端原生自动提醒**
   - 写入全部关键节点：12306 提前 15 天放票、热门博物馆/景区放票、航班值机选座、出发去机场/高铁站、热门餐厅提前线上取号、境外签证/eSIM 准备。
   - **兜底复查节点**：自动写入「行前 3 天复查天气与票价」日程，到点飞书弹窗提醒你回到对话执行 `waygo.py monitor --trip <trip_id>`。
2. **飞书云文档（手机富媒体行程手账 Docx）+ 机器人交互卡片（Card）— 零部署手机随身查看**
   - 云文档升级为**手机端高颜值富媒体行程手账**：彩色高亮总览卡、按天自动目录导航、**每天标题下直接内嵌高清动线地图**、**每站自带高德/百度（境外 Google Maps）一键拉起导航链接**、雨天 Plan B 彩色提示块、抢票节点提醒块、跨平台比价结论卡，以及**手机上可直接点选打勾并云端同步的打包清单（原生 Todo 复选框）**；再次同步时自动原地刷新同一份文档，电脑关机也能随时在手机飞书离线查看。
   - 机器人卡片发送到指定个人或同行群，展示每日路线速览、近期关键节点、高清动线大图，以及醒目的 **「📱 打开手机行程手账」** 主按钮直达云文档。
3. **飞书多维表格（Bitable）— 结构化比价与每日行程表**
   - 自动建两张表：`跨平台比价表`、`每日行程与备选表`。

---

## 二、飞书一键绑定（推荐：默认打开网页 → 其次二维码 → 再其次备用链接）

### 方式一：飞书官方自动创建并绑定（推荐）
直接通过飞书官方设备授权流程完成应用创建、全量权限开通与凭证绑定，不需要手动打开开发者后台或复制密钥：

1. **在 AI 对话中发起绑定（一步建应用 + 一次性配齐全部权限）**：
   ```bash
   python3 scripts/waygo.py feishu-auth begin
   ```
   - 自动通过飞书官方 `addons` 机制在建应用的同时一次性预填 WayGo 所需的 **13 项精细权限**（日历读写/创建更新删除、富媒体云文档创建读写与原地更新、`drive:file:upload` 文档内嵌地图上传、多维表格 `base:app/table/record:create`、机器人发卡片与 `im:resource` 发图），一次确认即可直接同步，无需再去开发者后台手动勾权限与发版本。
   - **三级引导顺位**：
     1. **默认自动打开网页**：在桌面环境下自动用系统默认浏览器打开飞书官方授权页（`browser_opened: true`），用户在浏览器点一下确认即可（未登录时飞书页面自带官方扫码登录）。
     2. **其次二维码**：同时生成本地高清矢量 SVG 二维码页（`qr_page_path`，授权完成后自动删除）并向 `stderr` 打印终端二维码；若用户更习惯手机飞书直接扫码，可帮用户用浏览器打开 `qr_page_path`，或在真实终端直接运行 `python3 scripts/waygo.py feishu-auth qr` 扫码。**严禁大模型在回复正文里手抄 `█▀▄ ` 字符块二维码**。
     3. **再其次备用链接**：stdout 返回 `verification_uri_complete` 与 `user_code`；展示给用户时请放入**独立纯文本代码块**，避免终端 Markdown 折行把长链接拆断。
2. **用户确认授权后自动落盘**：
   ```bash
   python3 scripts/waygo.py feishu-auth poll
   ```
   成功后自动把 `app_id`、`app_secret` 与授权人的 `open_id` 写入权限为 `600` 的 `~/.config/waygo/config.json`（仅输出脱敏状态，绝不打印明文密钥），并自动清理临时二维码页。
   - 国际版 Lark 租户会自动切换至 `larksuite.com`（也可显式指定 `--brand lark`）。

### 方式二：手动配置已有飞书自建应用（备选）
在[飞书开放平台](https://open.feishu.cn/app)创建企业自建应用并启用机器人能力，开通以下最小权限集合（按需勾选）：
- **机器人卡片与地图发图**：`im:message`、`im:message:send_as_bot`、`im:resource`（用于上传动线地图 PNG 图片）
- **飞书日历**：`calendar:calendar`、`calendar:calendar.event:create`、`calendar:calendar.event:update`、`calendar:calendar.event:delete`
- **飞书云文档（含内嵌动线地图）**：`docx:document`、`docx:document:create`、`drive:file:upload`（若旧应用未开 `drive:file:upload`，文档内嵌图会自动优雅降级跳过，卡片仍正常发大图）
- **飞书多维表格**：`bitable:app`

将凭证写入本地私有配置（权限自动设为 `600`，或直接通过环境变量注入）：
```bash
python3 scripts/waygo.py config set \
  --feishu-app-id "cli_xxx" \
  --feishu-app-secret "xxx" \
  --feishu-calendar-id "primary" \
  --feishu-chat-id "oc_xxx" \
  --feishu-receive-id-type "chat_id"
```
> 若仅想私发给自己，可将 `--feishu-receive-id-type` 设为 `open_id` 或 `email` 并填入对应 ID。

---

## 三、安全写入协议：先 Dry-run 预览，再 `--confirm` 幂等落库

1. **生成并保存提醒列表**
   ```bash
   python3 scripts/waygo.py reminders --trip <trip_id> --save
   ```
2. **必须先执行 Dry-run 预览并展示给用户确认**
   ```bash
   python3 scripts/waygo.py feishu preview --trip <trip_id> --targets calendar,doc,bitable,card
   ```
   向用户清晰汇报：将新建/更新多少条日历闹钟（列出关键时间与标题）、是否新建或复用云文档与多维表格、以及卡片预览摘要。
3. **获得用户明确确认后，加 `--confirm` 执行真实同步**
   ```bash
   python3 scripts/waygo.py feishu sync --trip <trip_id> --targets calendar,doc,bitable,card --confirm
   ```
   - 所有创建出的 `event_id`、`doc_id`、`bitable_app_token` 均按 `trip_id` 持久记录在 `~/.config/waygo/trips/<trip_id>.json`。
   - 后续修改行程再次运行 `sync --confirm` 时，已存在的日历节点执行 `PATCH` 幂等更新，避免产生重复闹钟。
4. **一键撤销/清理日历提醒**
   - 预览将删除的事件：`python3 scripts/waygo.py feishu cleanup --trip <trip_id>`
   - 确认删除：`python3 scripts/waygo.py feishu cleanup --trip <trip_id> --confirm`

---

## 四、无飞书配置时的优雅降级

若用户尚未配置 `FEISHU_APP_ID` / `FEISHU_APP_SECRET`：
- 仍可执行 `reminders --save` 与 `feishu preview` 生成完整的时间表、比价表、多维表格数据与卡片 Markdown。
- 直接在对话中输出结构化 Markdown 行程与提醒清单，供用户复制或后续配置飞书凭证后一键补同步。
