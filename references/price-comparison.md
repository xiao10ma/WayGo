# 阶段 2：多平台查价与透明比价规范

覆盖平台：
- **国内**：12306、携程、飞猪、美团
- **境外轻量兼容**：Trip.com、Google Flights、飞猪国际、Booking、Agoda

---

## 一、分阶段查价与混合采集策略

0. **先查大交通，酒店留待行程草案确认后再定**
   - 除非用户一开始就指定了心仪酒店，否则先聚焦对比**大交通（高铁 / 直飞 / 空铁联运）与错峰日期差价**；等阶段 3 先出一版无酒店的大致顺路行程、和用户一起敲定最顺路的住宿片区与酒店偏好后，再拉取酒店直达链接并做精准比价。

1. **先给全平台直达深链**
   ```bash
   python3 scripts/waygo.py links --trip <trip_id>
   ```
   将生成的预填链接直接呈现给用户，既方便用户自己复核会员价/优惠券，也作为浏览器查价入口。

2. **数据获取优先级（务实混合）**
   - **第一优先**：开放接口或用户环境已安装的 MCP（如 12306 MCP、高德 MCP）。
   - **第二优先**：公开网页搜索或浏览器工具打开深链查看实时票价与酒店挂牌价。
   - **风控与登录红线**：携程/飞猪/美团/12306 普遍存在登录态、千人千面会员价（黑钻/88VIP/黑金）与验证码。**严禁尝试破解或绕过验证码/风控**；遇到拦截时立即暂停，请用户在自己的浏览器中点开上述深链查看并把截图或价格粘贴回来，由 WayGo 统一结构化录入计算。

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
6. `seat_or_meal_fee` / `other_cash`：机建燃油费（如票面未含）、境外机场快线等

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
