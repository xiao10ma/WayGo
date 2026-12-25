# 阶段 4：飞书三件套集成、日历兜底提醒与安全同步协议

WayGo 不引入 OpenClaw 或后台常驻守护进程，采用 **「飞书日历原生闹钟 7×24 兜底 + 手动按需触发复查」** 的零运维架构。

---

## 一、飞书三件套分工

1. **飞书日历（Calendar）— 100% 云端原生自动提醒**
   - 写入全部关键节点：12306 提前 15 天放票、热门博物馆/景区放票、航班值机选座、出发去机场/高铁站、热门餐厅提前线上取号、境外签证/eSIM 准备。
   - **兜底复查节点**：自动写入「行前 3 天复查天气与票价」日程，到点飞书弹窗提醒你回到对话执行 `waygo.py monitor --trip <trip_id>`。
2. **手机漫游手账（路线 A 竖屏海报 + 路线 B 腾讯云 EdgeOne 互动网页）+ 飞书云文档与卡片**
   - **路线 A（零配置即用）**：运行 `python3 scripts/waygo.py journal --trip <trip_id>` 自动抓取景点与地道美食实拍图，生成**每天一张 430px 2x 暖色竖屏漫游手账海报 PNG**（景点/美食实拍卡片 + 每日顺路地图 + 接驳耗时 + 便签风雨天 Plan B），自动发到个人飞书私聊或嵌进飞书卡片，长按即可存手机相册，彻底告别白底办公文档感。
   - **路线 B（可选升级：独立可交互手机网页 + 一键导入手机日历 `.ics`）**：由 Agent 直接后台代为完成一次配置（**无需用户自己敲命令行**）：
     ```bash
     npm install -g edgeone
     python3 scripts/waygo.py publish setup --provider edgeone --project waygo-trips-pub
     edgeone login --site china --interaction auto --browser   # 自动弹出浏览器，用户微信扫码一次即可
     python3 scripts/waygo.py journal --trip <trip_id> --publish
     ```
     - **合规与域名说明**：腾讯云 EdgeOne 针对中国大陆直连 IP 要求绑定已备案的自定义域名才能使用永久直连链接；无自定义域名时，`overseas` 默认 `.edgeone.dev` 域名在海外/代理环境下永久免鉴权秒开（中国大陆直连 IP 会被腾讯云合规拦截报 401），`global` 默认 `.edgeone.run` 仅提供 3 小时临时预览链接。因此**国内无自定义域名场景下，飞书原生实拍手账海报 + 带图云文档 + 飞书日历 + `.ics` 文件直发是最稳的零门槛方案**；若你已有备案域名，只需在 EdgeOne 控制台绑定一次并配置 `--base-url` 即可永久国内秒开。
     - 网页自带零权限 `.ics` 日历导入（顶部「📅 一键导入手机日历」与单条「+ 加入手机日历」），且支持 `--targets ics` 直接把 `.ics` 文件发到飞书对话框。
   - **飞书云文档（Docx）同步升级**：彩色总览卡、按天内嵌竖屏手账海报/动线图、每站附一键地图导航与 **📕 小红书实拍** 直达链接、雨天 Plan B 高亮块与云端可勾选 Todo 打包清单，再次同步原地刷新。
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
   - 自动通过飞书官方 `addons` 机制在建应用的同时一次性预填 WayGo 所需的 **13 项精细权限**（日历读写/创建更新删除、富媒体云文档创建读写与原地更新、`docs:document.media:upload` 文档内嵌海报/实拍图上传、多维表格 `base:app/table/record:create`、机器人发卡片与 `im:resource` 发图），一次确认即可直接同步，无需再去开发者后台手动勾权限与发版本。
   - **三级引导顺位**：
     1. **默认自动打开网页**：在桌面环境下自动用系统默认浏览器打开飞书官方授权页（`browser_opened: true`），用户在浏览器点一下确认即可（未登录时飞书页面自带官方扫码登录）。
     2. **其次二维码**：同时生成本地高清矢量 SVG 二维码页（`qr_page_path`，授权完成后自动删除）并向 `stderr` 打印终端二维码；若用户更习惯手机飞书直接扫码，可帮用户用浏览器打开 `qr_page_path`，或在真实终端直接运行 `python3 scripts/waygo.py feishu-auth qr` 扫码。**严禁大模型在回复正文里手抄 `█▀▄ ` 字符块二维码**。
     3. **再其次备用链接**：stdout 返回 `verification_uri_complete` 与 `user_code`；展示给用户时请放入**独立纯文本代码块**，避免终端 Markdown 折行把长链接拆断。
2. **用户确认授权后自动落盘并校验机器人激活状态**：
   ```bash
   python3 scripts/waygo.py feishu-auth poll
   ```
   成功后自动把 `app_id`、`app_secret` 与授权人的 `open_id` 写入权限为 `600` 的 `~/.config/waygo/config.json`（仅输出脱敏状态，绝不打印明文密钥），自动清理临时二维码页，并**立即调用 `bot/v3/info` 与应用版本接口自检机器人是否已激活上线**（`bot_status.bot_enabled`）。
   - **企业/学校租户审批提示**：通过 `PersonalAgent`（`preset: true`）创建的应用**默认已经自动添加了机器人能力（`ability: bot`）**；但如果你的飞书租户开启了应用审批，初始 `1.0.0` 版本会停在「待管理员审批」状态（`pending_audit: true`，通过前发图/卡片会报 `234007`）。此时输出会自动给出开发者后台催审链接，或建议改用**个人飞书账号 / 免审团队**授权即可免审秒通；随时可用 `python3 scripts/waygo.py feishu-auth check` 复查激活状态。
   - 国际版 Lark 租户会自动切换至 `larksuite.com`（也可显式指定 `--brand lark`）。

### 方式二：手动配置已有飞书自建应用（备选）
在[飞书开放平台](https://open.feishu.cn/app)创建企业自建应用并启用机器人能力，开通以下最小权限集合（按需勾选）：
- **机器人卡片与地图发图**：`im:message`、`im:message:send_as_bot`、`im:resource`（用于上传动线地图 PNG 图片）
- **飞书日历**：`calendar:calendar`、`calendar:calendar.event:create`、`calendar:calendar.event:update`、`calendar:calendar.event:delete`
- **飞书云文档（含内嵌实拍手账海报/动线图）**：`docx:document`、`docx:document:create`、`docs:document.media:upload`（若旧应用未开 `docs:document.media:upload`，文档内嵌图会自动优雅降级跳过，卡片仍正常发大图）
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
   - 所有创建出的 `event_id`、`doc_id`、`bitable_app_token` 以及**每日行程指纹（`sent_day_hashes`）与提醒指纹（`calendar_event_hashes`）**均按 `trip_id` 持久记录在 `~/.config/waygo/trips/<trip_id>.json`。
   - **自动邀请日程参与人**：创建飞书日历事件时自动将用户本人（`open_id`）或同行群（`chat_id`）加为参与人，确保日程直接出现在用户手机飞书日历并准点提醒。
   - **增量变更防刷屏**：后续修改某天行程再次同步时，**自动跳过未变动的日历闹钟和未改动天数的海报/地图，只更新和发送有变动的那一天**（如需强制重发全部天数可显式加 `--all-days`，或用 `--days 2` 指定天数）。
4. **一键撤销/清理日历提醒**
   - 预览将删除的事件：`python3 scripts/waygo.py feishu cleanup --trip <trip_id>`
   - 确认删除：`python3 scripts/waygo.py feishu cleanup --trip <trip_id> --confirm`

---

## 四、无飞书配置时的优雅降级

若用户尚未配置 `FEISHU_APP_ID` / `FEISHU_APP_SECRET`：
- 仍可执行 `reminders --save` 与 `feishu preview` 生成完整的时间表、比价表、多维表格数据与卡片 Markdown。
- 直接在对话中输出结构化 Markdown 行程与提醒清单，供用户复制或后续配置飞书凭证后一键补同步。
