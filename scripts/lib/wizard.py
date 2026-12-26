"""ZCF-style interactive terminal setup wizard & menu for WayGo (pure Python 3 stdlib).

Note: Designed for human TTY sessions. When invoked by an AI Agent (non-TTY or
`--non-interactive`), WayGo NEVER blocks on stdin; the Agent conducts the friendly
Q&A directly in chat instead.
"""

from __future__ import annotations

import getpass
import json
import sys
from typing import Any

from . import provider_auth
from .deeplinks import generate_links
from .feishu_auth import begin_qr_registration, poll_qr_registration
from .storage import (
    capability_status,
    create_trip,
    list_trips,
    load_config,
    load_profile,
    save_config,
    update_profile,
)
from .weather import fetch_weather

CYAN = "\033[36m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
BOLD = "\033[1m"
DIM = "\033[2m"
RESET = "\033[0m"


def _c(text: str, color: str) -> str:
    if not sys.stdout.isatty():
        return text
    return f"{color}{text}{RESET}"


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        ans = input(f"{prompt}{suffix}: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("")
        return default
    return ans if ans else default


def _ask_choice(title: str, options: list[tuple[str, str]], default: str = "1") -> str:
    print(f"\n{_c(title, BOLD)}")
    for key, label in options:
        marker = _c(f"  [{key}]", CYAN)
        print(f"{marker} {label}")
    valid = {k for k, _ in options}
    while True:
        ans = _ask("请选择编号", default=default)
        if ans in valid:
            return ans
        print(_c(f"请输入有效选项：{', '.join(sorted(valid))}", YELLOW))


def run_profile_setup() -> None:
    prof = load_profile()
    print(f"\n{_c('━━ Step 1/2：个人出行偏好初始化（直接回车跳过或保留默认） ━━', CYAN)}")
    home_city = _ask("常住出发城市（如 上海 / 北京 / 深圳）", default=prof.get("home_city", ""))
    pace_choice = _ask_choice(
        "平时偏好的旅行节奏？",
        [
            ("1", "松弛慢游（relaxed）— 每天 2 个核心点，不赶早"),
            ("2", "张弛平衡（balanced，推荐）— 每天 2~3 个核心点 + 弹性缓冲"),
            ("3", "高密度打卡（commando）— 特种兵高效串联"),
        ],
        default={"relaxed": "1", "balanced": "2", "commando": "3"}.get(prof.get("default_pace", "balanced"), "2"),
    )
    pace = {"1": "relaxed", "2": "balanced", "3": "commando"}[pace_choice]
    style_choice = _ask_choice(
        "你是 J人 还是 P人？（决定行程要不要列具体时间）",
        [
            ("1", "J人（精准时刻表）— 列出每天各行程的具体时间与衔接缓冲，按表推进更有掌控感"),
            ("2", "混合型（弹性时段，默认）— 景点/餐饮只列上午/下午/晚上大块，大交通与预约保留精确钟点"),
            ("3", "P人（随性顺路单）— 只列各地点位置与顺路顺序，不列游玩时间（仅保留高铁/航班/预约等硬时间）"),
        ],
        default={"j": "1", "flexible": "2", "p": "3"}.get(prof.get("planning_style", "flexible"), "2"),
    )
    planning_style = {"1": "j", "2": "flexible", "3": "p"}[style_choice]
    dietary = _ask("饮食禁忌/偏好（逗号分隔，可留空）", default=",".join(prof.get("dietary_restrictions") or []))

    patch: dict[str, Any] = {"default_pace": pace, "planning_style": planning_style}
    if home_city:
        patch["home_city"] = home_city
    if dietary:
        patch["dietary_restrictions"] = [x.strip() for x in dietary.split(",") if x.strip()]
    update_profile(patch)
    print(_c("✓ 个人偏好已保存到 ~/.config/waygo/profile.json", GREEN))


def run_feishu_setup() -> None:
    print(f"\n{_c('━━ Step 2/2：飞书提醒与三件套接入（可选） ━━', CYAN)}")
    mode = _ask_choice(
        "选择飞书接入方式：",
        [
            ("1", "飞书官方一键扫码/链接自动建应用并绑定（推荐，免手动填密钥）"),
            ("2", "手动输入已有飞书自建应用 App ID / App Secret（隐藏输入不留痕）"),
            ("0", "暂不接入飞书（零 Key 也能完整使用 12306 查票/比价/攻略/天气/动线地图/打包清单）"),
        ],
        default="1",
    )
    if mode == "0":
        print(_c("已跳过飞书配置，后续随时可重新运行向导绑定。", DIM))
        return

    if mode == "1":
        brand_ans = _ask_choice("选择飞书版本：", [("1", "中国大陆飞书 (feishu.cn)"), ("2", "国际版 Lark (larksuite.com)")], default="1")
        brand = "lark" if brand_ans == "2" else "feishu"
        print("正在向飞书官方申请扫码二维码...")
        res = begin_qr_registration(brand=brand)
        if not res.get("ok"):
            print(_c(f"申请失败：{res.get('message')}", YELLOW))
            return
        print(f"\n{_c('请打开手机飞书扫一扫下方二维码完成创建与绑定：', BOLD)}")
        if res.get("qr_terminal"):
            print(res["qr_terminal"])
        print(f"  备用确认链接：{_c(res['verification_uri_complete'], CYAN)}")
        if res.get("user_code"):
            print(f"  确认码：{_c(res['user_code'], GREEN)}")
        print(f"  有效期约 {res['expires_in_minutes']} 分钟，正在等待你在手机飞书扫码确认（Ctrl-C 可取消）...")
        poll = poll_qr_registration(wait=True, timeout_sec=300)
        if poll.get("ok"):
            print(_c(f"✓ {poll['message']}", GREEN))
        else:
            print(_c(f"未完成：{poll.get('message')}", YELLOW))
        return

    if mode == "2":
        cfg = load_config()
        app_id = _ask("飞书 App ID (cli_xxx)", default=cfg["feishu"].get("app_id", ""))
        app_secret = getpass.getpass("飞书 App Secret（输入已隐藏，回车保持原值）: ").strip()
        chat_id = _ask("默认接收卡片的群 chat_id 或个人 open_id（可留空）", default=cfg["feishu"].get("chat_id", ""))
        if app_id:
            cfg["feishu"]["app_id"] = app_id
        if app_secret:
            cfg["feishu"]["app_secret"] = app_secret
        if chat_id:
            cfg["feishu"]["chat_id"] = chat_id
            cfg["feishu"]["receive_id_type"] = "open_id" if chat_id.startswith("ou_") else "chat_id"
        save_config(cfg)
        print(_c("✓ 飞书凭证已安全写入 ~/.config/waygo/config.json（权限 600）", GREEN))


def run_provider_setup() -> None:
    labels = {"login_required": "可用浏览器登录", "pending": "正在等待官网确认", "reconnect": "请重新登录",
              "refresh_pending": "下次查价时尝试刷新", "check_storage": "请检查文件权限或格式", "install_cli": "需安装官方工具",
              "configured": "已配置，待查价核实", "key_required": "待配置", "trial": "可尝试免密钥查询"}
    while True:
        state = provider_auth.status()
        choices = [(p, f"{info['name']} · {labels[info['state']]}") for p, info in state["providers"].items()]
        toggle = "resume" if state["skipped"] else "skip"
        items = [(str(i), label) for i, (_, label) in enumerate(choices, 1)]
        toggle_key = str(len(items) + 1)
        pick = _ask_choice("可选查价授权 · 跳过也能查价", items + [
            (toggle_key, "恢复接入提示" if state["skipped"] else "不再提示接入新渠道"), ("0", "暂时跳过 / 返回")
        ], default="0")
        if pick == "0":
            return
        try:
            if pick == toggle_key:
                provider_auth.manage(toggle, confirm=True)
                return
            provider = choices[int(pick) - 1][0]
            info = state["providers"][provider]
            if not info["installed"]:
                print("还需按 references/domestic-search.md 安装官方查询工具。")
            options = [("1", "打开途牛官网登录"), ("3", "退出途牛登录"), ("0", "返回")] if provider == "tuniu" else [
                ("1", "打开官方申请页面"), ("2", "输入或替换本机授权码（本机文件保存，未加密）"),
                ("3", "移除 WayGo 保存的副本"), ("0", "返回")
            ]
            action = _ask_choice(info["name"], options, default="0")
            if action == "0" or (action == "3" and _ask("确认移除？(y/N)").lower() != "y"):
                continue
            result = provider_auth.manage({"1": "begin", "2": "connect", "3": "remove"}[action],
                                          provider, confirm=True, terminal=action == "2")
            print(result["message"])
            if action == "1" and result.get("browser_opened") is False:
                print(result["setup"])
        except ValueError as exc:
            print(_c(str(exc), YELLOW))


def run_interactive_menu(first_run: bool = False) -> int:
    """Launch the interactive WayGo terminal control center."""
    if not sys.stdin.isatty():
        print(json.dumps({"ok": True, "mode": "non-tty", "status": capability_status()}, ensure_ascii=False, indent=2))
        return 0

    print(_c("\n╔══════════════════════════════════════════════╗", CYAN))
    print(_c("║       WayGo · 出行规划助手 交互控制中心      ║", CYAN))
    print(_c("╚══════════════════════════════════════════════╝", CYAN))

    st = capability_status()
    prof = load_profile()
    style_label = {"j": "J人·时刻表", "flexible": "混合·弹性时段", "p": "P人·顺路单"}.get(
        prof.get("planning_style", "flexible"), "混合·弹性时段"
    )
    print(
        f"常住地: {_c(prof.get('home_city') or '未设置', BOLD)} ｜ "
        f"排程风格: {_c(style_label, BOLD)} ｜ "
        f"天气: {_c('Open-Meteo 就绪', GREEN)} ｜ "
        f"飞书: {_c('已绑定 ' + st['feishu_app_id'], GREEN) if st['feishu_tier'] else _c('未绑定(可选)', DIM)}"
    )

    if first_run:
        run_profile_setup()
        if provider_auth.status()["offer_setup"]:
            run_provider_setup()
        run_feishu_setup()

    while True:
        choice = _ask_choice(
            "接下来想做什么？",
            [
                ("1", "快速建档一个新行程，并生成全平台查价深链 + 天气预报"),
                ("2", "查看已有行程列表"),
                ("3", "重新配置个人偏好档案"),
                ("4", "飞书扫码一键绑定 / 修改飞书凭证"),
                ("5", "查看手机端接入指引（扣子 Coze / 蚂蚁灵光 2.0）"),
                ("6", "管理途牛、携程、飞猪和美团查价授权"),
                ("0", "退出（回到你的 AI Agent 对话即可随时自然语言唤起 WayGo）"),
            ],
            default="0",
        )
        if choice == "0":
            print(_c("\n已就绪！现在可以直接对你的 AI Agent 说：", GREEN))
            print("  • 「下个月想请两天年假凑四天出去玩，不知道去哪，帮我出 4 张灵感卡」")
            print("  • 「帮我规划上海去成都 4 天行程，比价高铁和机票，避雷网红店」\n")
            return 0
        if choice == "1":
            prof = load_profile()
            origin = _ask("出发城市", default=prof.get("home_city", "上海"))
            dest = _ask("目的地城市（国内或境外）", default="成都")
            start = _ask("出发日期 (YYYY-MM-DD)", default="2026-05-10")
            end = _ask("返程日期 (YYYY-MM-DD)", default="2026-05-13")
            scope = "international" if _ask("境内外 (1=国内 / 2=境外)", default="1") == "2" else "domestic"
            trip = create_trip(f"{origin}→{dest}出行计划", origin, dest, start, end, scope=scope)
            links = generate_links(origin, dest, start, end, scope=scope)
            print(_c(f"\n✓ 已创建行程：{trip['trip_id']}", GREEN))
            print("常用查价与攻略深链：")
            for group in ("transport", "hotels", "social_and_maps"):
                for k, url in links[group].items():
                    print(f"  - {k}: {url}")
            w = fetch_weather(dest, start, end)
            if w.get("ok"):
                print(_c(f"天气预报（{w['city']}）：", BOLD))
                for d in w["days"]:
                    print(f"  {d['date']} {d['weather']} {d['temp_min']}~{d['temp_max']}°C 降水概率 {d['precip_prob_max']}%")
            elif w.get("message"):
                print(_c(f"天气提示：{w['message']}", DIM))
        elif choice == "2":
            trips = list_trips()
            if not trips:
                print(_c("暂无已保存行程。", DIM))
            else:
                for t in trips:
                    print(f"  • [{t['trip_id']}] {t['origin']}→{t['destination']} ({t['start_date']}~{t['end_date']}) [{t['status']}]")
        elif choice == "3":
            run_profile_setup()
        elif choice == "4":
            run_feishu_setup()
        elif choice == "6":
            run_provider_setup()
        elif choice == "5":
            print(_c("\n手机端 Personal Agent 接入命令：", BOLD))
            print("  • 蚂蚁灵光 2.0 / MCP 客户端：挂载 `python3 scripts/mcp_server.py`")
            print("  • 字节扣子 (Coze) / OpenAI Actions：运行 `python3 scripts/http_bridge.py --dump-openapi` 导出插件 Schema")
            print("  详细步骤见 `references/mobile-agents.md`。")
