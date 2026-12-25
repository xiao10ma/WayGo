---
name: waygo
description: >-
  End-to-end domestic and international travel planning copilot.
  Use when the user wants help deciding where/when to travel, checking and comparing
  prices across Ctrip/Fliggy/Meituan/12306/Booking/Agoda/Trip.com/Google Flights
  with true landed cash cost and off-peak advice, synthesizing Xiaohongshu/map guides
  into realistic day-by-day itineraries with rain Plan B and packing checklists,
  splitting group expenses, or syncing reminders/docs/bitables to Feishu.
---

# WayGo — 全生命周期出行规划助手

WayGo 覆盖「灵感拍板 → 跨平台透明比价 → 社媒去噪与错峰排程 → 飞书三件套提醒与协同 → 行前/行中手动复查 → 行后复盘记忆」全流程。所有核心脚本均基于纯 Python 3 标准库，零外部依赖，个人档案与飞书/高德凭证保存在本地 `~/.config/waygo/`（不写入 Skill 目录）。

## 通用前置检查与零命令行首次引导

启动任何行程规划任务时，先运行一次状态与个人档案检查（避免重复询问已知信息）：

```bash
python3 scripts/waygo.py status
python3 scripts/waygo.py profile show
```

- **原则：不要让普通用户自己敲命令行！** 所有命令由 Agent 在后台代为执行，用户只需在对话里做选择或用自然语言回答。
- **首次安装/初始化接力引导**（当用户刚通过一键安装指令装完 WayGo，或 `profile_initialized: false` 时）：
  1. 用极简选择题帮用户设定常住出发城市与默认出行节奏（均可跳过），后台调用 `profile set` 保存。
  2. 询问是否接入飞书提醒：若用户选择接入，直接执行 `python3 scripts/waygo.py feishu-auth begin`——默认在扫码建应用的同时预填全部 11 项精细权限（日历/云文档/多维表格/卡片/发图），命令输出会自动原样打印终端二维码及备用确认链接（若已有应用缺权限则执行 `python3 scripts/waygo.py feishu-auth upgrade` 扫码一键补权）。**严禁模型在回复正文中重新手抄 `█▀▄ ` 字符块二维码**（手抄会改坏定位角导致扫不出），直接提示用户扫描上方命令输出里的二维码（或点击备用链接）确认即可；用户确认后调用 `python3 scripts/waygo.py feishu-auth poll` 自动落盘本地 `600` 权限配置，全程绝不索要或回显明文密钥。
  3. 初始化完成后，主动给出 3 个清晰起步选项供用户点选：① 推荐不知道去哪玩的 4 张灵感卡；② 规划已有目的地的查价与行程；③ 先保存配置下次再用。
- 零 API Key 即可完整运行核心流程（含天气、多平台直达深链、真实落地现金比价、打包清单、记账 AA 与个人档案）；绑定飞书后自动解锁日历/云文档/多维表格/卡片同步。

---

## 按需加载的六阶段工作流

根据用户当前所处阶段，**仅加载对应的参考文档**并执行对应步骤：

### 阶段 1：不知道去哪玩 / 定时间定预算（灵感决策）
- **何时触发**：用户纠结目的地、出发时间、玩几天或预算分配。
- **必读参考**：[discovery-funnel.md](./references/discovery-funnel.md)
- **核心做法**：
  1. 先用 `profile.json` 预填已知默认值（常住地、已去城市、饮食禁忌、常规节奏）。
  2. 不抛长问卷！接受用户一句话描述，最多补问 3 个缺失关键点。
  3. 直接生成 **4 张差异化灵感卡**（省钱错峰档 / 松弛氛围档 / 美食打卡档 / 进阶彩蛋档），让用户“看卡点选、划掉或微调”，轻松拍板。
  4. 拍板后先做「天气前置确认」（见下方规则），日期确认后再建档：`python3 scripts/waygo.py trip create ...`（若已建档后改期则执行 `python3 scripts/waygo.py trip update --trip <trip_id> --start ... --end ...`）。

### 前置门禁：下雨 / 恶劣天气先确认日期，再出后续方案
- **何时触发**：只要用户给出了具体目的地与未来 15 天内的计划日期（无论从阶段 1 拍板进入，还是直接说“我某天想去 XX 玩”），**在展开详细比价与每日排程之前**，必须先查一次天气：
  `python3 scripts/waygo.py weather --city "<目的地>" --start YYYY-MM-DD --end YYYY-MM-DD`（默认一并查询前后 3 天共附近一周天气）。
- **雨天暂停与改期选项**：
  1. 一旦查到目标日期存在降雨/降雪/雷暴风险（`date_change_advisory.should_confirm_date == true`），**先不要直接一口气出完比价表和详细行程！**
  2. 先把**目标日期 + 附近几天（带星期几、天气、气温与降水概率）**清晰展示给用户。
  3. 直接给出清晰选项让用户先定日期（可直接复用脚本输出的 `date_change_advisory.suggested_options`）：
     - **改期到附近天气更好的日期**（列出 1~3 个晴/多云候选日期窗口，注明提前/推迟几天）
     - **保留原日期**（确认后后续行程优先按雨天/室内 Plan B 编排）
     - **换一个同期晴天目的地**
  4. 等用户选定最终日期后，再继续阶段 2 比价与阶段 3 排程（若用户改期且已有行程档案，先用 `trip update` 更新日期）。

### 阶段 2：多平台查价与透明比价（大交通 + 酒店）
- **何时触发**：目的地与候选日期确认后，或用户要求查价/比价/判断是否该错峰。
- **必读参考**：[price-comparison.md](./references/price-comparison.md)（境外行程同时读取 [international-lite.md](./references/international-lite.md)）
- **核心做法**：
  1. 先用脚本生成全平台预填直达链接，供用户核价或浏览器打开：
     `python3 scripts/waygo.py links --trip <trip_id>`
  2. 采用**务实混合采集**：12306/开放接口或已配置的 MCP 优先；携程/飞猪/美团通过浏览器辅助或搜索采集。**硬性边界**：严禁绕过登录态、验证码或反爬校验；遇到登录/风控立即暂停，请用户在浏览器人工完成或提供截图/价格。
  3. 支持 **「飞机 vs 高铁 vs 空铁联运」** 横评，通过脚本计算透明比价表：
     `python3 scripts/waygo.py compare --trip <trip_id> --file quotes.json --format markdown`
  4. **比价原则**：只把**硬性现金隐性成本**（接驳打车/地铁、行李额、退改差价、红眼额外住宿）计入「真实落地总现金」；**绝不把耗时折算成金钱**，「门到门总耗时」单独列一栏交由用户自行权衡。
  5. 如有弹性日期，测算错峰省钱幅度：`python3 scripts/waygo.py offpeak --file windows.json`

### 阶段 3：社媒去噪 + 双层错峰 + 空间锚点动线 & 地图可视化
- **何时触发**：大交通/酒店定稿或用户要求细化每日行程、找景点美食攻略、避坑。
- **必读参考**：[itinerary-social.md](./references/itinerary-social.md)（境外行程同时读取 [international-lite.md](./references/international-lite.md)）
- **核心做法**：
  1. **空间锚点 + 社媒不走回头路动线（先看地图与小红书顺路攻略，再定顺序）**：
     - 排程前先结合小红书「不走回头路 / 住哪片区最顺 / 哪门进哪门出」实测攻略与地图位置，钉死两大空间锚点：**交通枢纽（出发/抵达高铁站或机场）+ 酒店位置**。
     - Day 1 抵达必须显式排入「高铁站/机场 → 酒店放行李/入住 → 第一站」，最后一天必须排入「酒店退房/取行李 → 高铁站/机场返程」，绝不凭空跳过酒店与车站接驳。
     - 按单向顺路/环线排每日顺序（例如“高门进、低门下顺逛老街”），尽量不走回头路；调用 `waygo.py map` 时脚本也会自动做同日折返检测并给出优化顺序提示。
  2. **交叉验证去噪**：小红书挖近期新玩法/机位/避雷帖（优先近 3~6 个月，主动过滤软广）+ 大众点评/高德（国内）或 Google Maps（境外）核验真实评分、营业时间、闭馆日与通勤时间。
  3. **双层错峰 + 同伴画像**：落实日期大错峰与景点/餐厅微观错峰（反常规动线、热门店线上取号时间）；按 `solo / couple / parents / kids / commando` 调整步行强度与午休缓冲。
  4. **一键生成动线可视化地图（HTML + 高清 PNG 截图）并可发飞书**：
     - 把包含 `station/airport → hotel → spot/food → hotel → station` 的完整动线导入行程后，直接调用内置地图模板生成带编号顺序（①→②→③…）、车站/酒店图标与站点距离的地图截图：
       `python3 scripts/waygo.py map --trip <trip_id>`（或 `--file stops.json`）
     - 若用户已绑定飞书，可将地图 PNG 直接推送到飞书供手机随时查看（须先确认再加 `--confirm`）：
       `python3 scripts/waygo.py map --trip <trip_id> --send-feishu --confirm`
  5. **天气 & 雨天 Plan B & 打包清单**：
     - 若此前尚未查天气，或日期有变动，执行 `python3 scripts/waygo.py weather --trip <trip_id>`；如新查到下雨且用户尚未确认保留原日期，必须先触发「下雨先确认是否改期」流程，展示附近几天天气并给出改期选项后再定稿。
     - 确认保留雨天日期时，为每个户外重点附带同区域室内 Plan B。
     - 生成清单：`python3 scripts/waygo.py checklist --trip <trip_id> --tags ... --save`
  6. 若有同行人，可汇总候选点投票：`python3 scripts/waygo.py vote --trip <trip_id> --file candidates.json`

### 阶段 4：飞书三件套同步与日历提醒兜底
- **何时触发**：行程定稿，用户需要推送行程、写入抢票/值机/取号提醒或建立多人协作表。
- **必读参考**：[feishu-integration.md](./references/feishu-integration.md)
- **核心做法**：
  1. 先反推全部时间节点（含 12306 提前 15 天放票、热门景点放票、值机、出发去机场/车站、热门餐厅线上取号，以及**行前 3 天复查天气与票价的飞书日历兜底提醒**）：
     `python3 scripts/waygo.py reminders --trip <trip_id> --save`
  2. **强制 Dry-run 预览确认**：先运行 `python3 scripts/waygo.py feishu preview --trip <trip_id>`，把即将写入飞书日历的事件数、云文档章节、多维表格与卡片摘要展示给用户。
  3. **用户明确确认后**再执行真实写入（按 `trip_id` 幂等更新，绝不重复轰炸日历）：
     `python3 scripts/waygo.py feishu sync --trip <trip_id> --confirm`
  4. 如取消或大改行程，支持一键撤销该 `trip_id` 的飞书日历事件：
     `python3 scripts/waygo.py feishu cleanup --trip <trip_id> --confirm`

### 阶段 5：行前 / 行中手动复查与 AA 记账
- **触发方式**：用户收到飞书日历「行前 3 天复查」提醒，或随时要求查最新天气、票价涨跌、记一笔账。
- **常用命令**：
  - 手动复查天气 + 价格快照涨跌（可选带 `--push-feishu --confirm` 推更新卡片）：
    `python3 scripts/waygo.py monitor --trip <trip_id> [--snapshot-file prices.json --target-price 1200]`
  - 记账与最少转账 AA 结算：
    `python3 scripts/waygo.py expense add --trip <trip_id> --title "晚餐火锅" --category food --payer Alice --amount 320`
    `python3 scripts/waygo.py expense settle --trip <trip_id>`

### 阶段 6：行后复盘与个人偏好沉淀
- 旅行结束后，引导用户用 2 分钟记录实际花费、评分、高分宝藏与踩雷标签，写入本地档案让下次规划更懂用户：
  `python3 scripts/waygo.py profile review --trip <trip_id> --destination <城市> --actual-spend <金额> --rating <1-5> --highlights "..." --pitfalls "..."`

### 手机端 Personal Agent 接入（扣子 Coze / 蚂蚁灵光 2.0 / OpenAI Actions 等）
- **何时触发**：用户希望在手机端 Personal Agent 中调用 WayGo。
- **必读参考**：[mobile-agents.md](./references/mobile-agents.md)
- **内置零依赖双协议**：
  - **MCP Server**：`python3 scripts/mcp_server.py`（stdio JSON-RPC 2.0，适配灵光 2.0 及支持 MCP 的 Agent）
  - **OpenAPI HTTP Bridge**：`python3 scripts/http_bridge.py --dump-openapi`（一键导出 OpenAPI 3.0，适配扣子 Coze 自定义插件与 OpenAI Actions 类应用）

---

## 铁律与安全红线

1. **绝不绕过反爬/验证码/登录墙**：携程、飞猪、美团、12306、小红书如遇登录或人机验证，必须交给用户在浏览器中自行处理，或退回深链 + 用户提供报价/截图。
2. **绝不把敏感信息写入 Skill 或版本库**：身份证号、护照号、飞书 `app_secret`、高德 Key 只允许存在 `~/.config/waygo/`（文件权限 `600`）或环境变量中。
3. **写飞书前必先 Dry-run**：未经用户确认，不直接调用 `--confirm` 写入飞书日历、云文档、多维表格或群消息。
4. **境外行程自动切换轻量兼容模式**：创建行程时标记 `--scope international`，自动切换海外查价深链、Google Maps 与护照/签证/汇率/时差提醒。
5. **查到下雨先问改期，再定后续方案**：凡是未来 15 天内查到计划日期有降雨/恶劣天气风险，必须先展示附近几天天气并询问用户“改期 / 保留原日期走室内 Plan B / 换目的地”，绝不跳过确认直接输出整套方案。
6. **排程必含车站/机场与酒店位置，并可一键出动线地图发飞书**：禁止脱离酒店和交通枢纽空排景点顺序；生成行程后调用 `waygo.py map` 输出带序号动线的可视化地图（已绑飞书时可直接把地图截图发给用户）。
