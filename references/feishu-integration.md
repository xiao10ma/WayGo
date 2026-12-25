# 阶段 4：飞书三件套集成、日历兜底提醒与安全同步协议

WayGo 不引入 OpenClaw 或后台常驻守护进程，采用 **「飞书日历原生闹钟 7×24 兜底 + 手动按需触发复查」** 的零运维架构。

---

## 一、飞书三件套分工

1. **飞书日历（Calendar）— 100% 云端原生自动提醒**
   - 写入全部关键节点：12306 提前 15 天放票、热门博物馆/景区放票、航班值机选座、出发去机场/高铁站、热门餐厅提前线上取号、境外签证/eSIM 准备。
   - **兜底复查节点**：自动写入「行前 3 天复查天气与票价」日程，到点飞书弹窗提醒你回到对话执行 `waygo.py monitor --trip <trip_id>`。
2. **飞书云文档（Docx）+ 机器人交互卡片（Card）— 行程总览与播报**
   - 云文档沉淀完整行程表、跨平台比价明细、每日雨天 Plan B 与打包 Checklist。
   - 机器人卡片发送到指定个人或同行群，附带关键节点摘要与云文档/多维表格直达链接。
3. **飞书多维表格（Bitable）— 多人协同与行中记账**
   - 自动建三张表：`跨平台比价表`、`多人候选投票表`、`行程记账与AA分账`。

---

## 二、飞书扫码一键绑定（推荐，同 botmux 体验）

### 方式一：飞书官方扫码自动创建并绑定（推荐）
直接通过飞书官方设备授权流程（与 `botmux` / 飞书官方 SDK 相同）完成应用创建、权限预填与凭证绑定，**自动生成可直接扫描的二维码（高清 PNG + 终端紧凑字符二维码），不需要手动打开开发者后台或复制密钥**：

1. **在 AI 对话中发起扫码（非阻塞，同时兼容 GUI 与纯文本 CLI）**：
   ```bash
   python3 scripts/waygo.py feishu-auth begin --open --print-qr
   ```
   - 脚本默认生成紧凑的 **33×33 模块高清 PNG 二维码**（`qr_png_path`，410×410 px，秒扫不糊）：
     - `--open`：在 macOS/Linux/Windows 桌面环境下**自动弹窗打开二维码图片**，即使是在纯文本终端 Agent（不支持 Markdown 图片渲染的 CLI）里也能立刻用手机飞书扫码；
     - `--print-qr`：同时由脚本向命令输出直接打印原样紧凑 19 行终端二维码（与 `botmux` 同尺寸，不经模型转抄）；
     - 同时返回 `verification_uri_complete` 与 `user_code` 备用链接。
   - **Agent 回复规范**：
     - 告知用户二维码窗口已弹出（`qr_window_opened: true`），同时在回复中附 `![飞书扫码绑定](<qr_png_path>)`（支持图片的界面会直接内嵌显示）和备用链接。
     - **严禁把字符块二维码（`█▀▄ `）经由模型转抄进聊天回复**——LLM 逐字复述字符块会出现微差并直接破坏二维码定位角，导致手机扫不出来！
2. **用户手机飞书扫码确认后自动落盘**：
   ```bash
   python3 scripts/waygo.py feishu-auth poll
   ```
   成功后自动把 `app_id`、`app_secret` 与扫码人的 `open_id` 写入权限为 `600` 的 `~/.config/waygo/config.json`，并自动清理临时二维码文件（仅输出脱敏状态，绝不打印明文密钥）。
   - 如果是在本地终端操作，也可以直接一步运行：`python3 scripts/waygo.py feishu-auth qr`（直接在终端渲染二维码并轮询等待手机扫码确认）。
   - 国际版 Lark 租户会自动切换至 `larksuite.com`（也可显式指定 `--brand lark`）。

### 方式二：手动配置已有飞书自建应用（备选）
在[飞书开放平台](https://open.feishu.cn/app)创建企业自建应用并启用机器人能力，开通以下最小权限集合（按需勾选）：
- **机器人卡片**：`im:message`、`im:message:send_as_bot`
- **飞书日历**：`calendar:calendar`、`calendar:calendar.event:create`、`calendar:calendar.event:update`、`calendar:calendar.event:delete`
- **飞书云文档**：`docx:document`、`docx:document:create`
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
