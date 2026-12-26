# 阶段 2：多平台查价与透明比价规范

覆盖平台：
- **国内**：12306、携程、飞猪、美团
- **境外轻量兼容**：Trip.com、Google Flights、飞猪国际、Booking、Agoda

---

## 一、分阶段查价与混合采集策略

0. **先查大交通，酒店留待行程草案确认后再定**
   - 除非用户一开始就指定了心仪酒店，否则先聚焦对比**大交通（高铁 / 直飞 / 空铁联运）与错峰日期差价**；等阶段 3 先出一版无酒店的大致顺路行程、和用户一起敲定最顺路的住宿片区与酒店偏好后，再拉取酒店直达链接并做精准比价。

1. **优先在对话中给出本次推荐**

   用户只想查价或选交通方式时，先调用 [`waygo_quick_search`](domestic-search.md#一次调用完成查价)，它已经预检天气。收到 `confirm_dates` 先确认是否改期。成功后给出推荐和备选，不要求用户手动打开网页。需要核价或复核会员价时再提供对应的深链。
   ```bash
   python3 scripts/waygo.py links --trip <trip_id>
   ```
   将生成的预填链接直接呈现给用户，既方便用户自己复核会员价/优惠券，也作为浏览器查价入口。

2. **数据获取优先级（务实混合）**
   - **第一优先（内置实时直查 + 宿主 MCP）**：
     - **12306 零 Key 实时查询**：直接运行 `python3 scripts/waygo.py 12306 --trip <trip_id> --types G,D --only-available --to-quotes --save-quotes`，单次请求拉回实时车次、余票与全席别票价，自动提炼代表车次转为 `compare` 报价结构（超 15 天预售期或限流时自动降级返回放票日与 12306 深链）。
     - **高德真实接驳测算**：若宿主环境已装高德 MCP 可优先复用；否则调用 `python3 scripts/waygo.py amap route --origin "<出发地/车站>" --destination "<目的地/市中心>" --city "<城市>"` 获取步行/公交地铁/驾车耗时与打车估价（无 `AMAP_API_KEY` 时自动降级零 Key OSRM ，高德额度及授权另核）。
   - **第二优先**：公开网页搜索或浏览器工具打开深链查看实时机票/酒店挂牌价。
   - **风控与登录红线**：携程/飞猪/美团/12306 普遍存在登录态、千人千面会员价（黑钻/88VIP/黑金）与验证码。**严禁尝试破解或绕过验证码/风控**；遇到拦截时立即暂停，请用户在自己的浏览器中点开上述深链查看并把截图或价格粘贴回来，由 WayGo 统一结构化录入计算。

### 境内平台与会员核价

查询飞猪、携程和美团时，按[国内平台接入说明](domestic-search.md)调用 `waygo_domestic_search`。只采纳查询当次 `quotes`。未确认税费的国内自动机票缺少 `hidden_cash_costs.ticket_fees`，补齐税费与接驳前不参与落地总价排名。模糊价、文字推荐和未知税费均不能填成 0。

### Wego 机票和住宿报价

WayGo 按需调用 [Wego 官方公开 MCP](https://agents.wego.com/mcp/)。查询需要联网，无需额外安装。只向 Wego 提供查价所需的城市、日期、成人数及查询选项，不发送行程标题、同行人姓名或飞书凭证。只在用户需要查价时调用。

| 查价阶段 | MCP 工具 | 命令行 | 计价口径 |
|---|---|---|---|
| 日期确认后 | `waygo_flight_quotes` | `python3 scripts/waygo.py flights --trip <trip_id>` | 中国市场、单人单程直飞经济舱，核实托运费和退改条件 |
| 住宿偏好确认后 | `waygo_hotel_quotes` | `python3 scripts/waygo.py hotels --trip <trip_id> --adults 2` | 一间房，1 或 2 名成人。只采纳明确含税的人民币报价，每晚价乘入住晚数 |

两项查询也可直接传 `destination` 和 `start_date`，机票另传 `origin`，住宿另传 `end_date`。命令行对应 `--destination`、`--start`、`--origin`、`--end`。城市无法识别时可传城市三字码，如上海 SHA、北京 BJS。住宿搜索覆盖全城，低价结果可能是青旅床位。家庭、多人多间、往返或经停需求请使用平台链接单独核实。

查询默认只读。供应商通常需几十秒汇总结果。`complete=false` 时只能展示阶段性报价，不记录快照。确认需要保存时用 `trip_id` 配合 `save=true` 或命令行 `--trip <trip_id> --save`。完整有效的查询只刷新同一来源的同类自动报价。手动录入的报价保留，行程改期或更换城市后不再用原路线的自动报价排名。报价以查询时间为准，下单前通过返回的 `url` 核价。

### 按机场或车站补齐接驳

用 `waygo_transfer_route` 或 `python3 scripts/waygo.py transfer --city 上海 --origin 人民广场 --destination 上海虹桥站` 查询市内距离与分钟数。只传用户选定的地点，优先使用公共地标。高德不可用时会尝试免密钥地图服务。路线估时不包含实时拥堵、安检和候车，驾车结果的 `cash` 留空。

将 `waygo_12306_query` 返回的 `compare_quotes`、`waygo_train_quotes` 或 `waygo_flight_quotes` 返回的 `quotes` 传入 `waygo_compare_quotes`，或者用 `trip_id` 读取已保存的报价。12306 未返回票价或所选席别不可购时，仍可查看车次信息，该席别不参与比价。可选参数 `transfers` 按实际的 `from_stop` 和 `to_stop` 填写，示例数字仅供测试。

```json
{
  "上海虹桥": {"cash": 6, "minutes": 40, "buffer_min": 35},
  "北京南": {"cash": 20, "minutes": 25},
  "PVG": {"cash": 70, "minutes": 55, "buffer_min": 100},
  "PKX": {"cash": 45, "minutes": 45}
}
```

命令行使用 `compare --trip <trip_id> --transfers '<JSON>'`。接驳参数仅用于本次试算，不改动已保存的报价。两端费用都确认后，自动票价才参与最低落地价比较；免费接驳需显式填 0。缺少费用时 `true_cash_total` 为 `null`。两端用时、出发缓冲和在途时间都齐全后才比较门到门耗时。交通和住宿分别排名，混合比价时 `lowest_hotel` 是全程住宿最低报价。

旧版自动生成的 12306 报价没有记录接驳费用是否由用户确认。遇到这类报价时保留存档，跳过排名，重新查票后再比价。

### 可选的 12306 实时车票查询

先看 `waygo_status` 或 `python3 scripts/waygo.py status` 的 `rail_mcp_configured`。它只检查本机是否装好了查询工具，实际余票以本次查询为准。

日期确认后，调用 `waygo_train_quotes` 并传 `trip_id`，也可以单独传 `origin`、`destination`、`depart_date`。同样的查询可从命令行运行。

```bash
python3 scripts/waygo.py trains --trip <trip_id> --seat 二等座 --limit 5
```

- 默认只读，按单人票面价从低到高返回最多 5 条直达车次。可选其他席别和 1 到 20 条结果。候补、无票和无有效票价的车次不参与排名。
- `quotes` 可直接交给 `waygo_compare_quotes`。票价不含接驳，`duration` 只表示车上时间。跨方式比价前，请按实际车站补齐接驳费用、候车和在途时间。
- 确需更新本地行程时传 `save=true` 或加 `--save`。成功后只替换上次自动获取的车票报价，保留手工录入的其他报价。再用 `waygo_compare_quotes` 传 `trip_id` 或运行 `python3 scripts/waygo.py compare --trip <trip_id>` 即可读回。查询失败或无匹配结果时，旧报价不会更新，不能当作当前余票。
- 将 `price_snapshot` 传给 `waygo_monitor_trip` 可记录本次价格或与上次快照比对。命令行的 `monitor --trip <trip_id> --snapshot-file <文件>` 也能直接读取 `trains` 输出的完整 JSON。记录快照会写入本地行程。车次、日期、起止站和席别一致时才比较涨跌。
- 查询失败时用返回的 `url` 人工核价。遇到验证请停止自动查询。此工具只查票，不下单。

#### 开发环境配置

可选数据源使用第三方 [12306-mcp](https://github.com/Joooook/12306-mcp)，需 Node.js 20 或以上版本。将固定版本安装在仓库外，不影响其他开发者的 Python 环境。

```bash
npm install --prefix "$HOME/.local/share/waygo/12306-mcp-0.3.11" --save-exact --ignore-scripts 12306-mcp@0.3.11
python3 scripts/waygo.py status
```

WayGo 按需启动上述目录下的 `node_modules/12306-mcp/build/index.js`，通过标准输入输出查询。已有安装可把 `WAYGO_12306_MCP` 设为该 JS 文件的绝对路径。桌面客户端找不到 Node 时，将 `WAYGO_NODE` 设为 Node 可执行文件的绝对路径。无需开放端口，也无需配置铁路账号。未安装时原有的 `links` 和手动比价仍可用。

---

## 二、透明比价模型：真实落地总现金 vs 门到门耗时

### 核心规则
- **只核算硬性现金隐性成本**，绝不把时间折算成虚拟金钱！
- 必做 **跨交通方式横评**：`高铁/动车` vs `直飞` vs `空铁联运（飞邻近大枢纽 + 高铁进城）`。

### 硬性隐性现金成本清单（`hidden_cash_costs`）
逐项核查并显式列明，防止“低价陷阱”：
1. `origin_transfer`：出发地家 → 机场/高铁站的打车或地铁费（远郊机场凌晨打车动辄 ¥150+）
2. `dest_transfer`：目的地机场/高铁站 → 酒店的打车/机场大巴/地铁费
3. `baggage_fee`：廉价航空（春秋/九元/亚航等）托运行李额购买费
4. `refund_change_buffer`：不可退改超低价票与可退改票的差价或选座费
5. `extra_hotel_night`：因凌晨抵达/清晨起飞被迫多住半晚或 1 晚机场酒店的费用
6. `ticket_fees` 只填另付的机建、燃油等税费合计，确认已含填 0。
7. `seat_or_meal_fee` 和 `other_cash` 记录选座、餐费或其他未计费用，避免重复计算税费和接驳。

### 优惠抵扣（`discounts`）
- `member_discount`：携程黑钻/飞猪 88VIP/美团会员/航司与酒店常旅客权益减免
- `coupon_discount`：银行卡/平台满减券

### 独立时间列（`time_breakdown` → `door_to_door_min`）
- `origin_transfer_min` + `buffer_min`（国内航班建议留 90~120m、国际留 150~180m、高铁留 35~45m）+ `main_leg_min` + `transfer_layover_min` + `dest_transfer_min`。

---

## 三、脚本录入与比价输出

构造 `quotes.json`（示例）：
```json
[
  {
    "id": "flight-ctrip-budget",
    "label": "携程春秋红眼直飞",
    "platform": "携程",
    "mode": "flight",
    "base_fare": 480,
    "hidden_cash_costs": {
      "origin_transfer": 140,
      "dest_transfer": 120,
      "baggage_fee": 130,
      "extra_hotel_night": 220
    },
    "discounts": {"coupon_discount": 20},
    "time_breakdown": {
      "origin_transfer_min": 55,
      "buffer_min": 100,
      "main_leg_min": 150,
      "dest_transfer_min": 50
    },
    "refund_policy": "特价不可退",
    "notes": "23:40起飞，含20kg托运加购"
  },
  {
    "id": "train-12306-g",
    "label": "12306 高铁二等座直达",
    "platform": "12306",
    "mode": "train",
    "base_fare": 685,
    "hidden_cash_costs": {
      "origin_transfer": 25,
      "dest_transfer": 20
    },
    "time_breakdown": {
      "origin_transfer_min": 30,
      "buffer_min": 35,
      "main_leg_min": 310,
      "dest_transfer_min": 20
    },
    "refund_policy": "开车前8天免费退",
    "notes": "市中心直达，免托运焦虑"
  }
]
```

运行计算并自动存入行程：
```bash
python3 scripts/waygo.py compare --trip <trip_id> --file quotes.json --format markdown
```

### 错峰日期窗口测算
当用户出发日期有 1~3 天弹性时，额外对比「原定/高峰窗口」vs「提前/延后错峰窗口」的总机酒差价：
```bash
python3 scripts/waygo.py offpeak --file windows.json
```
若错峰可节省 ≥ 15% 或 ≥ ¥300，必须在回复顶部显著标出省钱方案。

### 价格快照（供阶段 5 手动复查降价）
对未立即锁定的车次/航班/酒店，用 `monitor --snapshot-file` 记录当前基线价与目标心理价，后续行前手动复查时可一眼看出涨跌。
