#!/usr/bin/env python3
"""挪威沿海邮轮港到港余票监控（Hurtigruten 海达路德 + Havila 哈维拉），多客户版。

只查询、只发提醒，不会自动下单。
接口：
  Hurtigruten：POST https://www.hurtigruten.com/nellie-coastal-v2/api/availability
               （官网 /nb-no/havn-til-havn 搜索页自己用的接口）
  Havila：     POST https://prod.havilavoyages.com/touchhvl/rest/availability/pkgs
               （官网 Port-to-port → Book 打开的订票系统自己用的接口）
客户用 operators 字段选公司：["hurtigruten"]（默认）、["havila"] 或两家都盯。

客户明文不进仓库。优先读取 customers.enc，旧配置只作兼容。
格式见 customers.example.json。

用法（隐私更新：list 现在只显示汇总数量，覆盖下方旧版说明）：
  python monitor.py check              正常查询一次
  python monitor.py test-notify C001   给某个客户的所有渠道发一条测试提醒
  python monitor.py test-notify admin  给管理员渠道发一条测试提醒
  python monitor.py list               列出客户（只打印编号和行程，不打印联系方式）
  python monitor.py preview-mail [C001]  用编的余票把“有票报警+详情”和“监控报告”发到管理员邮箱看效果
  python monitor.py selftest [参数]    用一个内置示例行程查一次官网，确认接口还能用（不发任何提醒）
                                       参数如 2027-02-07、BGO-TRD@2027-01-20、havila:TOS-SVJ@2027-01-11
"""
import base64
import datetime as dt
import hashlib
import json
import os
import random
import smtplib
import ssl
import subprocess
import sys
import time
from email.mime.text import MIMEText
from email.utils import formatdate
from pathlib import Path

from incidents import QueryFailure, REASONS, RunHealth, category, gap_notice, incident
from rounds import (RosterUnavailable, confirm_roster, current_roster, deliver_pending,
                    destinations, plan, prune_pending, summary, track_round)
from safety import (StateReader, alert_channels as pinned_alert_channels, atomic_write,
                    checked_state, complete, operational_message,
                    record_round, report_subject, validate_ids)

import requests


HERE = Path(__file__).resolve().parent
STATE_FILE = Path(os.environ.get("STATE_FILE") or HERE / "state" / "state.json")
IN_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"

API = "https://www.hurtigruten.com/nellie-coastal-v2/api/availability"
SEARCH_PAGE = "https://www.hurtigruten.com/nb-no/havn-til-havn"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")

# 舱型代码 -> (中文说明, 优先级，越小越想要)
CATEGORY_INFO = {
    "PolarInside": ("内舱 Polar（无窗，最便宜，常见上下铺/两张单人床）", 1),
    "PolarOutside": ("外舱 Polar（有窗）", 2),
    "ArcticSuperior": ("高级外舱 Arctic Superior（有窗，较贵）", 3),
    "ExpeditionSuite": ("套房 Expedition Suite（很贵）", 5),
    "DECK": ("无舱位 / 大厅座位（deck space）", 4),
}
DEFAULT_CATEGORIES = ["PolarInside", "PolarOutside", "ArcticSuperior", "DECK"]

# ---- Havila Voyages
OPERATORS = {"hurtigruten": "海达路德 Hurtigruten", "havila": "哈维拉 Havila"}
HAVILA_ORIGIN = "https://prod.havilavoyages.com"
HAVILA_API = HAVILA_ORIGIN + "/touchhvl/rest/availability/pkgs?locale=en_GB"
HAVILA_APP = HAVILA_ORIGIN + "/touchhvl/"
HAVILA_BOOK_PAGE = "https://www.havilavoyages.com/en/port-to-port"
HAVILA_AGENCY = 3809  # 官网订票页面自带的网站代理号
HAVILA_SHIPS = {"CP": "Havila Capella", "CS": "Havila Castor", "PX": "Havila Pollux", "PS": "Havila Polaris"}
# Havila 舱型 -> 和海达路德通用的档位（这样客户的 categories 两家通用）
#   DECK 甲板位 / CHR 躺椅                         -> DECK（无舱位）
#   PRICE LEVEL = INTERIOR（INT 等）               -> PolarInside（内舱无窗）
#   PRICE LEVEL = SEA VIEW（SSD/SSK/SSA 等）       -> PolarOutside（海景有窗）
#     港到港实测只卖 Seaview Superior 这一档海景舱，它就是 Havila 最便宜的有窗舱，所以归到“外舱有窗”
#   描述含 Suite                                    -> ExpeditionSuite（套房）
# 描述含 Accessible 的是无障碍舱，默认不提醒（客户 accessible: true 才算）。
HAVILA_CAT_ZH = {
    "DECK": "甲板位 Deck place（无床位，最便宜）",
    "CHR": "躺椅 Relax Chairs（无床位）",
}


def havila_category(ctg_info, generic):
    """把 Havila 的舱型换成通用档位，返回 (档位, 中文说明, 是否无障碍)；认不出返回 (None, ...)."""
    code = ctg_info.get("code", "")
    desc = ctg_info.get("description", code)
    level = (generic.get("PRICE LEVEL") or {}).get("code", "").upper()
    accessible = "accessible" in desc.lower()
    if code in HAVILA_CAT_ZH:
        return "DECK", HAVILA_CAT_ZH[code], False
    if "suite" in desc.lower() or "SUITE" in level:
        return "ExpeditionSuite", f"套房 {desc}（很贵）", accessible
    if level == "INTERIOR":
        return "PolarInside", f"内舱 {desc}（无窗，最便宜的舱位）", accessible
    if level == "SEA VIEW":
        return "PolarOutside", f"海景舱 {desc}（有窗）", accessible
    return None, desc, accessible

# 海达路德沿海航线全部 35 个港口，按南→北顺序（代码取自官网港到港页面自己的港口列表，2026-12-10）
# 代码: (挪威语名, 中文名)
PORTS = {
    "BGO": ("Bergen", "卑尔根"), "FRO": ("Florø", "弗洛勒"), "MAL": ("Måløy", "莫洛伊"),
    "TVK": ("Torvik", "托尔维克"), "GEI": ("Geiranger", "盖朗厄尔（仅夏季）"), "AES": ("Ålesund", "奥勒松"),
    "MOL": ("Molde", "莫尔德"), "KSU": ("Kristiansund", "克里斯蒂安松"), "TRD": ("Trondheim", "特隆赫姆"),
    "RVK": ("Rørvik", "勒维克"), "BNN": ("Brønnøysund", "布伦讷于松"), "SSJ": ("Sandnessjøen", "桑德内斯舍恩"),
    "NES": ("Nesna", "内斯纳"), "ORS": ("Ørnes", "厄尔内斯"), "BOO": ("Bodø", "博德"),
    "STU": ("Stamsund", "斯坦松德（罗弗敦）"), "SVJ": ("Svolvær", "斯沃尔维尔（罗弗敦）"),
    "SKN": ("Stokmarknes", "斯托克马克内斯"), "SRD": ("Sortland", "索特兰"), "RIN": ("Risøyhamn", "里索伊哈姆"),
    "HRD": ("Harstad", "哈尔斯塔"), "FNS": ("Finnsnes", "芬斯内斯"), "TOS": ("Tromsø", "特罗姆瑟"),
    "SRY": ("Skjervøy", "谢尔沃于"), "OKD": ("Øksfjord", "厄克斯峡湾"), "HFT": ("Hammerfest", "哈默菲斯特"),
    "HVS": ("Havøysund", "哈沃于松"), "HVG": ("Honningsvåg", "霍宁斯沃格（北角）"), "KJD": ("Kjøllefjord", "谢勒峡湾"),
    "MEH": ("Mehamn", "梅哈姆"), "BVG": ("Berlevåg", "贝勒沃格"), "BJF": ("Båtsfjord", "博茨峡湾"),
    "VRD": ("Vardø", "瓦尔德"), "VDS": ("Vadsø", "瓦德瑟"), "KKN": ("Kirkenes", "希尔克内斯"),
}
PORT_NAMES = {k: v[0] for k, v in PORTS.items()}

FAIL_ALERT_AFTER = int(os.environ.get("FAIL_ALERT_AFTER") or 3)   # 连续失败几次后告警
FAIL_ALERT_EVERY = int(os.environ.get("FAIL_ALERT_EVERY") or 18)  # 之后每隔几次再提醒一次
BEIJING = dt.timezone(dt.timedelta(hours=8))
# 查询频率：一次 GitHub 运行里循环查询，每 CHECK_INTERVAL_MIN 分钟一次，持续 LOOP_MINUTES 分钟。
# 这样不依赖 GitHub 定时准点（高峰期常晚 10~30 分钟甚至漏跑），定时只负责“接力”启动下一段。
CHECK_INTERVAL_MIN = float(os.environ.get("CHECK_INTERVAL_MIN") or 5)
LOOP_MINUTES = float(os.environ.get("LOOP_MINUTES") or 0)  # 0 = 只查一次
REPORT_HOUR = int(os.environ.get("REPORT_HOUR") or 9)
# 给客户的定时报告夜里不发（北京时间 23:00–08:00），有票提醒随时发
QUIET_START = int(os.environ.get("QUIET_START") or 23)
QUIET_END = int(os.environ.get("QUIET_END") or 8)  # 每天北京时间几点后发“监控正常”日报
# 日报里的对照查询：查热门航线未来四周，正常情况总能查到航次；查到 0 个说明接口可能坏了
CANARY = {"hurtigruten": ("TOS", "SVJ"), "havila": ("TOS", "SVJ")}


def oslo_offset(day: dt.date) -> dt.timedelta:
    """挪威时区偏移：3 月最后一个周日到 10 月最后一个周日为夏令时 UTC+2，其余 UTC+1。"""
    def last_sunday(month):
        d = dt.date(day.year, month, 31)
        return d - dt.timedelta(days=(d.weekday() + 1) % 7)
    summer = last_sunday(3) <= day < last_sunday(10)
    return dt.timedelta(hours=2 if summer else 1)


def oslo_today():
    # Reuse the existing Norwegian offset rule without requiring system tzdata.
    # UTC and Oslo dates can differ only late in the UTC day, after any DST change.
    now = dt.datetime.now(dt.timezone.utc)
    return (now + oslo_offset(now.date())).date()


def log(msg):
    print(msg, flush=True)


def mask(value):
    """在 GitHub Actions 日志里隐藏敏感值（公开仓库的运行日志所有人可见）。"""
    if IN_ACTIONS and value:
        print(f"::add-mask::{value}", flush=True)


# ---------------------------------------------------------------- 客户配置

# ---- 客户资料加密存放在仓库里（customers.enc），不用手动设 Secret。
# 用的是 NaCl SealedBox：谁都能用公钥 customers.pub 加密，只有 GitHub Actions 能解密。
# 私钥不单独保存，而是每次运行时从已有的 Secret SMTP_PASS 推算出来，所以不需要新建任何 Secret。
# （换了 Gmail 应用密码后，用 pubkey 模式拿新公钥，重新加密一次 customers.enc 即可。）
ENC_FILE = HERE / "customers.enc"
KEY_LABEL = b"hurtigruten-monitor/customers/v1|"


def _private_key():
    from nacl.public import PrivateKey
    pwd = os.environ.get("SMTP_PASS", "").replace(" ", "")
    if not pwd:
        raise RuntimeError("没有 SMTP_PASS，无法解密客户资料")
    return PrivateKey(hashlib.sha256(KEY_LABEL + pwd.encode()).digest())


def _fetch_main_roster():
    try:
        subprocess.run(["git", "fetch", "-q", "--depth=1", "origin", "main"], cwd=HERE,
                       check=True, timeout=60, capture_output=True)
        return subprocess.run(["git", "show", "FETCH_HEAD:customers.enc"], cwd=HERE,
                              check=True, timeout=30, capture_output=True, text=True).stdout
    except subprocess.SubprocessError as exc:
        raise RosterUnavailable("无法同步清单") from exc


def _latest_enc():
    if IN_ACTIONS:
        return current_roster(_fetch_main_roster)
    return ENC_FILE.read_text(encoding="utf-8").strip() if ENC_FILE.exists() else ""


def decrypt_customers(blob):
    from nacl.public import SealedBox
    try:
        return SealedBox(_private_key()).decrypt(base64.b64decode(blob)).decode("utf-8")
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("客户资料 customers.enc 解密失败：可能是 Gmail 应用密码换了，需要重新加密") from e


def load_customers(enc=None):
    if enc is None:
        enc = _latest_enc()
    if IN_ACTIONS and not enc:
        raise RosterUnavailable("缺少有效的加密清单")
    raw = decrypt_customers(enc) if enc else os.environ.get("CUSTOMERS_JSON", "").strip()
    if not raw and IN_ACTIONS:
        raise RosterUnavailable("清单解密为空")
    if not raw:
        local = HERE / "customers.json"
        if not local.exists():
            return []
        raw = local.read_text(encoding="utf-8")
    if not raw.lstrip().startswith(("[", "{")):
        raw = base64.b64decode(raw).decode("utf-8")
    data = json.loads(raw)
    customers = data["customers"] if isinstance(data, dict) else data
    validate_ids(customers)
    for c in customers:
        for v in _sensitive_values(c.get("notify", {})):
            mask(v)
        c.setdefault("adults", 2)
        c.setdefault("categories", DEFAULT_CATEGORIES)
        c["operators"] = c.get("operators") or ["hurtigruten"]
        bad = [o for o in c["operators"] if o not in OPERATORS]
        if bad:
            raise ValueError(f"客户 {c.get('id')} 的 operators 写错了：{bad}，只能是 {list(OPERATORS)}")
        c["dates"] = sorted(c["dates"])
        c.setdefault("expires", c["dates"][-1])
    return customers


def _sensitive_values(notify):
    for k, v in notify.items():
        for item in (v if isinstance(v, list) else [v]):
            if isinstance(item, str) and item:
                yield item


def is_active(c, today):
    if c.get("paused"):
        return False
    if today.isoformat() > c["expires"]:
        return False
    if all(d < today.isoformat() for d in c["dates"]):
        return False
    return True


def route_name(r):
    return r.get("name") or f"{PORT_NAMES.get(r['from'], r['from'])}→{PORT_NAMES.get(r['to'], r['to'])}"


# ---------------------------------------------------------------- 查询

def pax(n):
    return {"adults": n, "children": 0, "infants": 0, "companions": 0,
            "students": 0, "seniors": 0, "militaryServicePersons": 0,
            "wheelchairs": 0, "pets": 0}


def utc_midnight(day: dt.date):
    return (dt.datetime.combine(day, dt.time()) - oslo_offset(day)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def build_body(frm, to, adults, deck, first: dt.date, last: dt.date):
    # 和官网一样：起止都是挪威本地午夜，换成 UTC；前后各多查一天保险
    p = pax(adults)
    return {
        "searchInterval": "day", "locale": "nb-no",
        "automaticPromotionCode": None, "promotionCode": None,
        "fromDate": utc_midnight(first - dt.timedelta(days=1)),
        "toDate": utc_midnight(last + dt.timedelta(days=2)),
        "isReturnTrip": False, "isViaKirkenes": False,
        "fromPort": frm, "toPort": to,
        "deckspaces": p if deck else None,
        "cabins": [] if deck else [p],
        "vehicles": {"cars": 0, "motorcycles": 0},
        "requestType": "voyage",
    }


class Fetcher:
    """先用普通 HTTP 请求；被拦了就改用无头浏览器在官网页面里调用同一个接口。"""

    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": UA, "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": "https://www.hurtigruten.com",
            "Referer": SEARCH_PAGE + "/bestilling",
            "Accept-Language": "nb-NO,nb;q=0.9,en;q=0.8",
        })
        self.browser_page = None
        self._pw = None
        self.requests_made = 0

    def post(self, body):
        if self.requests_made:
            time.sleep(random.uniform(1.5, 4.0))  # 请求之间留间隔，别像机器一样连发
        self.requests_made += 1
        if self.browser_page is None:
            try:
                r = self.s.post(API, json=body, timeout=30)
                if r.status_code == 200:
                    return self._check_shape(r.json())
                if r.status_code == 429:
                    raise QueryFailure("rate")
                reason = "http"
            except requests.Timeout:
                reason = "timeout"
            except ValueError:
                reason = "response"
            except requests.RequestException:
                reason = "network"
            if os.environ.get("USE_BROWSER") != "true":
                raise QueryFailure(reason)
            self._open_browser()
        return self._check_shape(self.browser_page.evaluate(
            """async (b) => {
                const r = await fetch('/nellie-coastal-v2/api/availability', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify(b)});
                if (!r.ok) throw new Error('HTTP ' + r.status);
                return await r.json();
            }""", body))

    @staticmethod
    def _check_shape(data):
        """官网改版时返回格式会变：在这里就报错，才能走“连续失败→告警”的流程，而不是后面崩掉没人知道。"""
        if not isinstance(data, list) or any(
                not isinstance(v, dict) or "departureDateTime" not in v for v in data):
            raise QueryFailure("response")
        return data

    def _open_browser(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        browser = self._pw.chromium.launch()
        page = browser.new_page(user_agent=UA, locale="nb-NO")
        page.goto(SEARCH_PAGE, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)
        self.browser_page = page

    def close(self):
        if self._pw:
            self._pw.stop()


def local_time(iso):
    t = dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    t = t + oslo_offset(t.date())
    return t.strftime("%Y-%m-%d"), t.strftime("%H:%M")


class HavilaFetcher:
    """Havila 订票系统（Versonix Seaware）的查询接口。不需要登录；被拦了同样可以改用无头浏览器。"""

    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": UA, "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json; charset=utf-8",
            "Origin": HAVILA_ORIGIN, "Referer": HAVILA_APP,
            "Accept-Language": "en-GB,en;q=0.9",
        })
        self.browser_page = None
        self._pw = None
        self.requests_made = 0

    @staticmethod
    def body(frm, to, adults, first: dt.date, last: dt.date):
        # 和官网订票页面发的请求一样（去掉了一堆全是 null 的旅客字段）；日期是挪威本地时间
        guests = [{"guestIdVal": None, "seqNVal": i + 1, "customer": {}, "ageCategory": "ADULT"}
                  for i in range(adults)]
        return {
            "dateFromVal": {"local": f"{first - dt.timedelta(days=1)}T00:00:00.000"},
            "dateToVal": {"local": f"{last + dt.timedelta(days=1)}T00:00:00.000"},
            "minAvlResultVal": "WTL", "minAvlResultCtgVal": "OK",
            "portsFromVal": [frm], "portsToVal": [to],
            "prodTypesVal": ["NORWEGIAN COAST"], "residency": "NO",
            "resParams": {
                "agencyIdVal": HAVILA_AGENCY, "currency": "NOK",
                "customerCounts": {"adults": adults, "seniors": 0, "children": 0,
                                   "infants": 0, "juniors": 0, "youths": 0},
                "guestsVal": guests,
            },
        }

    def post(self, body):
        if self.requests_made:
            time.sleep(random.uniform(1.5, 4.0))
        self.requests_made += 1
        if self.browser_page is None:
            try:
                r = self.s.post(HAVILA_API, json=body, timeout=30)
                if r.status_code == 200:
                    return r.json()
                if r.status_code == 429:
                    raise QueryFailure("rate")
                reason = "http"
            except requests.Timeout:
                reason = "timeout"
            except ValueError:
                reason = "response"
            except requests.RequestException:
                reason = "network"
            if os.environ.get("USE_BROWSER") != "true":
                raise QueryFailure(reason)
            self._open_browser()
        return self.browser_page.evaluate(
            """async ([url, b]) => {
                const r = await fetch(url, {method: 'POST',
                    headers: {'Content-Type': 'application/json; charset=utf-8'}, body: JSON.stringify(b)});
                if (!r.ok) throw new Error('HTTP ' + r.status);
                return await r.json();
            }""", [HAVILA_API, body])

    def _open_browser(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        browser = self._pw.chromium.launch()
        page = browser.new_page(user_agent=UA, locale="en-GB")
        page.goto(HAVILA_APP, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(5000)
        self.browser_page = page

    def search(self, frm, to, adults, first, last):
        """返回统一格式的航次列表：[{date, time, arrive, ship, cats:[{cat, code, label, accessible, count, price}]}]"""
        out = []
        data = self.post(self.body(frm, to, adults, first, last))
        if not isinstance(data, list):
            raise QueryFailure("response")
        for p in data:
            if p.get("locFrom") != frm or p.get("locTo") != to:
                continue
            start = p["startDateVal"]["local"]  # 挪威本地时间，如 2027-01-11T01:30
            end = p["endDateVal"]["local"]
            cats = []
            for c in p.get("ctgsVal", []):
                info = c.get("ctgInfo", {})
                if c.get("avlResultVal") != "OK" or not c.get("count"):
                    continue
                # 甲板位/躺椅是按人卖的，要够所有人；舱位一间就够
                if info.get("capacityVal", 1) < 2 and c["count"] < adults:
                    continue
                cat, label, accessible = havila_category(info, c.get("genericCategoriesVal") or {})
                if cat is None:
                    log(f"[havila] 未识别的舱型 {info.get('code')} {info.get('description')}，已跳过")
                    continue
                cats.append({"cat": cat, "code": info.get("code"), "label": label, "accessible": accessible,
                             "count": c["count"], "price": c.get("perPersonPrice"), "currency": c.get("currency")})
            out.append({"date": start[:10], "time": start[11:16], "arrive": f"{end[:10]} {end[11:16]}",
                        "ship": HAVILA_SHIPS.get(p.get("ship"), p.get("ship", "")), "cats": cats})
        return out

    def close(self):
        if self._pw:
            self._pw.stop()


def _date_chunks(dates):
    """日期跨度太大就分段查，单次请求不超过 31 天。"""
    ds = sorted(dt.date.fromisoformat(d) for d in dates)
    start = ds[0]
    while start <= ds[-1]:
        end = min(ds[-1], start + dt.timedelta(days=30))
        if any(start <= d <= end for d in ds):
            yield start, end
        start = end + dt.timedelta(days=1)


def fetch_all(fetchers, customers):
    """把所有客户的需求合并：同一公司+航线+人数(+舱/大厅)只查一次，日期取并集。
    fetchers: {"hurtigruten": Fetcher(), "havila": HavilaFetcher()}"""
    groups = {}
    for c in customers:
        deck_wanted = "DECK" in c["categories"]
        cabin_wanted = any(cat != "DECK" for cat in c["categories"])
        for op in c["operators"]:
            for r in c["routes"]:
                if op == "havila":  # Havila 一次请求就返回舱位和甲板位
                    groups.setdefault((op, r["from"], r["to"], c["adults"], False), set()).update(c["dates"])
                    continue
                for deck, wanted in ((False, cabin_wanted), (True, deck_wanted)):
                    if wanted:
                        groups.setdefault((op, r["from"], r["to"], c["adults"], deck), set()).update(c["dates"])

    voyages = {}  # (op, from, to, adults, deck) -> list of voyages
    for (op, frm, to, adults, deck), dates in groups.items():
        result = []
        for start, end in _date_chunks(dates):
            if op == "havila":
                result.extend(fetchers[op].search(frm, to, adults, start, end))
            else:
                result.extend(fetchers[op].post(build_body(frm, to, adults, deck, start, end)))
        voyages[(op, frm, to, adults, deck)] = result
    return voyages


def hits_for(c, voyages):
    wanted_dates = set(c["dates"])
    wanted_cats = set(c["categories"])
    multi = c.get("_multi", len(c["operators"]) > 1)
    hits = []
    for op in c["operators"]:
        for r in c["routes"]:
            name = route_name(r)
            zh = zh_short(r)
            if op == "havila":
                for v in voyages.get((op, r["from"], r["to"], c["adults"], False), []):
                    if v["date"] not in wanted_dates:
                        continue
                    for cp in v["cats"]:
                        if cp["cat"] not in wanted_cats or (cp["accessible"] and not c.get("accessible")):
                            continue
                        hits.append({"op": op, "route": name, "zh": zh, "date": v["date"], "time": v["time"],
                                     "ship": v["ship"], "arrive": v["arrive"], "cat": cp["cat"],
                                     "code": cp["code"], "label": cp["label"], "price": cp["price"],
                                     "left": cp["count"]})
                continue
            for deck in (False, True):
                for v in voyages.get((op, r["from"], r["to"], c["adults"], deck), []):
                    day, hhmm = local_time(v["departureDateTime"])
                    if day not in wanted_dates:
                        continue
                    base = {"op": op, "route": name, "zh": zh, "date": day, "time": hhmm,
                            "ship": v.get("shipName", ""), "arrive": " ".join(local_time(v["arrivalDateTime"]))}
                    if deck:
                        if "DECK" in wanted_cats and v.get("price") is not None:
                            hits.append({**base, "cat": "DECK", "price": v.get("price")})
                    else:
                        for cp in v.get("categoryPrices", []):
                            if cp.get("isAvailable") and cp["cabinCategory"] in wanted_cats:
                                hits.append({**base, "cat": cp["cabinCategory"], "price": cp.get("price")})
    for h in hits:
        if multi:  # 两家都盯时，在航线名前标出公司，免得客户搞混
            h["route"] = f"{OPERATORS[h['op']].split()[0]} {h['route']}"
    hits.sort(key=lambda h: (CATEGORY_INFO.get(h["cat"], ("", 9))[1], h["price"] or 0, h["route"], h["date"]))
    return hits


def _key_op(key):
    return "havila" if key.startswith("havila|") else "hurtigruten"


def hit_key(h):
    if h.get("op") == "havila":
        return f"havila|{h['route']}|{h['date']}|{h['time']}|{h['code']}"
    return f"{h['route']}|{h['date']}|{h['time']}|{h['cat']}"


# ---------------------------------------------------------------- 通知渠道

def send_mail(to, subject, body):
    host = os.environ.get("SMTP_HOST") or "smtp.gmail.com"
    port = int(os.environ.get("SMTP_PORT") or "465")
    user = os.environ["SMTP_USER"]
    pwd = os.environ["SMTP_PASS"].replace(" ", "")
    # 只发纯文字：实测 HTML 邮件在微信“QQ邮箱提醒”里不弹通知（2026-12-18）
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = ", ".join(to)
    msg["Date"] = formatdate(localtime=True)
    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=30) as s:
            s.login(user, pwd)
            s.sendmail(user, to, msg.as_string())
    else:
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.starttls(context=ctx)
            s.login(user, pwd)
            s.sendmail(user, to, msg.as_string())


def send_serverchan(sendkey, title, body):
    # Server酱 Turbo：https://sct.ftqq.com ，推送到微信“方糖”服务号
    if sendkey.startswith("sctp"):  # Server酱³ 的 key
        uid = sendkey[4:].split("t")[0]
        url = f"https://{uid}.push.ft07.com/send/{sendkey}.send"
    else:
        url = f"https://sctapi.ftqq.com/{sendkey}.send"
    r = requests.post(url, data={"title": title[:32], "desp": body.replace("\n", "\n\n")}, timeout=20)
    r.raise_for_status()
    if r.json().get("code") not in (0, None):
        raise RuntimeError(f"Server酱返回 code={r.json().get('code')}")


def send_pushplus(token, title, body):
    # PushPlus：https://www.pushplus.plus ，推送到微信公众号消息
    r = requests.post("https://www.pushplus.plus/send",
                      json={"token": token, "title": title, "content": body, "template": "txt"}, timeout=20)
    r.raise_for_status()
    if r.json().get("code") != 200:
        raise RuntimeError(f"PushPlus返回 code={r.json().get('code')}")


def send_wecom(key_or_url, title, body):
    # 企业微信群机器人 webhook
    url = key_or_url if key_or_url.startswith("http") else \
        f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={key_or_url}"
    r = requests.post(url, json={"msgtype": "text", "text": {"content": f"{title}\n\n{body}"[:2000]}}, timeout=20)
    r.raise_for_status()
    if r.json().get("errcode") != 0:
        raise RuntimeError(f"企业微信返回 errcode={r.json().get('errcode')}")


def service_alert(title, body):
    """One fixed destination. Deliberately accepts no customer or recipient argument."""
    channels = pinned_alert_channels(_private_key)
    if not channels:
        log("[admin] 专用收件地址不可用，预警未发出，不转发")
        return False, ["管理员邮箱不可用"]
    mask(channels["email"][0])
    sent, errors = _deliver("admin", channels, title, body)
    if not sent:
        log("[admin] 预警发送失败，不转发")
    return sent, errors


def notify(who, channels, title, body):
    # Existing alarm producers also pass legacy channel lists. Never propagate those
    # lists, exception strings or booking details across the system-alert boundary.
    notice = operational_message(who, title)
    if notice is not None:
        return service_alert(*notice)
    return _deliver(who, channels, title, body)


def _deliver(who, channels, title, body):
    """发到所有配置的渠道。某个渠道失败不影响其他渠道；至少一个成功才算送达。"""
    if IN_ACTIONS and who != "admin":
        who = "client"
    ok, errors = 0, []
    senders = {
        "email": lambda v: send_mail(v if isinstance(v, list) else [v], title, body),
        "serverchan": lambda v: send_serverchan(v, title, body),
        "pushplus": lambda v: send_pushplus(v, title, body),
        "wecom": lambda v: send_wecom(v, title, body),
    }
    for name, value in channels.items():
        if not value or name not in senders:
            continue
        if name == "email" and not os.environ.get("SMTP_PASS"):
            errors.append("email: 未配置 SMTP_USER/SMTP_PASS")
            log(f"  [{who}] email 跳过：未配置 SMTP_USER/SMTP_PASS")
            continue
        try:
            senders[name](value)
            ok += 1
            log(f"  [{who}] {name} 已发送")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {type(e).__name__}")
            log(f"  [{who}] {name} 发送失败：{type(e).__name__}")
    return ok > 0, errors


def admin_channels():
    raw = os.environ.get("ADMIN_NOTIFY", "").strip()
    if raw:
        ch = json.loads(raw)
        for v in _sensitive_values(ch):
            mask(v)
        return ch
    return {"email": [os.environ["SMTP_USER"]]} if os.environ.get("SMTP_USER") else {}


ALERTS_ENC = HERE / "alerts.enc"


def alert_channels():
    """异常/失败提醒发到哪：alerts.enc（用 customers.pub 加密的 {"email": [...]}，地址不公开）。
    没有这个文件或解不开时，退回管理员渠道。日报、备份、预览仍走 admin_channels()。"""
    if ALERTS_ENC.exists():
        try:
            from nacl.public import SealedBox
            raw = SealedBox(_private_key()).decrypt(base64.b64decode(ALERTS_ENC.read_text().strip()))
            ch = json.loads(raw.decode("utf-8"))
            for v in _sensitive_values(ch):
                mask(v)
            return ch
        except Exception as e:  # noqa: BLE001
            log(f"alerts.enc 解不开（{type(e).__name__}），异常提醒改发管理员邮箱")
    return admin_channels()


OP_SHORT = {"hurtigruten": "海达路德", "havila": "Havila"}
CAT_SHORT = {"PolarInside": "内舱", "PolarOutside": "外舱", "ArcticSuperior": "高级外舱",
             "ExpeditionSuite": "套房", "DECK": "大厅座位"}
LINE = "━━━━━━━━━━━━━━━━"
NUMS = "①②③④⑤⑥⑦⑧⑨⑩"
DISCLAIMER = "—— 本服务只查询和提醒，不代下单，不保证一定能订到。"


def _md(day):
    """2027-02-09 -> 2/9"""
    return f"{int(day[5:7])}/{int(day[8:10])}"


def _md_zh(day, year=False):
    """2027-02-09 -> 2月9日（year=True: 2027年2月9日）"""
    return (f"{day[:4]}年" if year else "") + f"{int(day[5:7])}月{int(day[8:10])}日"


def _hit_route(c, h):
    return next((r for r in c["routes"] if zh_short(r) == h.get("zh")), c["routes"][0])


def _cabins(c, hits, limit=8):
    """可订舱位，一项一小段：编号 + 公司｜舱名 / 价格·窗·剩几间 / 时间（船名）"""
    multi = len(c["routes"]) > 1 or len(c["dates"]) > 1
    out = []
    for i, h in enumerate(hits[:limit]):
        op = h.get("op", "hurtigruten")
        name = (h.get("label") or CATEGORY_INFO.get(h["cat"], (h["cat"],))[0]).split("（")[0]
        window = "无床位" if h["cat"] == "DECK" else "无窗" if h["cat"] == "PolarInside" else "有窗"
        price = f"{h['price']} NOK/人" if h.get("price") is not None else "价格见官网"
        info = [price, window]
        if h.get("left"):
            info.append(f"仅剩 {h['left']} 间" if h["left"] <= 5 else "余量充足")
        arrive = (h.get("arrive") or "").split(" ")[-1]
        when = f"{h['time']} 出发" + (f" → {arrive} 到达" if arrive else "")
        if multi:
            when = f"{zh_short(_hit_route(c, h))} {_md(h['date'])}  " + when
        ship = f"（{h['ship']}）" if h.get("ship") else ""
        out.append(f"{NUMS[i] if i < len(NUMS) else '•'} {OP_SHORT[op]}｜{name}\n"
                   f"   💰 {' · '.join(info)}\n"
                   f"   🕐 {when}{ship}")
    if len(hits) > limit:
        out.append(f"……还有 {len(hits) - limit} 项，上面是最想要、最便宜的几项。")
    return "\n\n".join(out)


def _howto(hits, c):
    """怎么订：每家公司一段，订票链接单独一行，下面是照着选的步骤。"""
    out = []
    for o in OPERATORS:
        hs = [h for h in hits if h.get("op", "hurtigruten") == o]
        if not hs:
            continue
        h = hs[0]
        r = _hit_route(c, h)
        d = dt.date.fromisoformat(h["date"]).strftime("%d/%m/%Y")
        frm, to = PORTS.get(r["from"], (r["from"],))[0], PORTS.get(r["to"], (r["to"],))[0]
        if o == "hurtigruten":
            lug = ("选 Jeg vil bestille en lugar（要舱位），大厅座位选 Jeg vil ikke bestille en lugar"
                   if any(x["cat"] == "DECK" for x in hs) else "选 Jeg vil bestille en lugar（要舱位）")
            steps = (f"Fra havn 选 {frm} → Til havn 选 {to} → Avreise 选 {d}\n"
                     f"   → {lug}\n"
                     f"   → Voksne 填 {c['adults']} → 点 Se tilgjengelighet og priser，找 {h['time']} 那班")
            out.append(f"▶ 海达路德官网\n{SEARCH_PAGE}\n   {steps}")
        else:
            steps = (f"点 Book → From 选 {frm} → To 选 {to} → 日期选 {d}\n"
                     f"   → {c['adults']} Adults → Search，找 {h['time']} 那班")
            out.append(f"▶ Havila 官网\n{HAVILA_BOOK_PAGE}\n   {steps}")
    return "\n\n".join(out)


def _tickets_text(hits, c):
    tips = []
    if any(h.get("op", "hurtigruten") == "hurtigruten" for h in hits):
        tips.append("选舱时可以看床型（上下铺 / 双床）。")
    if any(h["cat"] == "DECK" for h in hits) or any(h.get("op") == "havila" for h in hits):
        tips.append("大厅座位 / 躺椅没有床，过夜建议订舱位。")
    return (f"{LINE}\n🛏 可订舱位（{c['adults']} 人）\n{LINE}\n\n" + _cabins(c, hits) +
            f"\n\n{LINE}\n📍 怎么订\n{LINE}\n\n" + _howto(hits, c) +
            ("\n\n💡 " + "".join(tips) if tips else ""))


def alarm_text(c, new):
    """有票时先发的短报警：标题不带 emoji、正文不带链接，
    实测这种短纯文字在微信“QQ邮箱提醒”里能秒弹（2026-12-18）。详情紧跟着另发一封。"""
    best = new[0]
    route = best.get("zh", best["route"])
    lows = [h["price"] for h in new if h.get("price") is not None]
    title = f"有票了！{_md(best['date'])} {route} 快去订"
    body = (f"发现 {_md(best['date'])} {best['time']} {route} 有可订舱位"
            + (f"，最低 {min(lows)} NOK/人" if lows else "") + "。\n"
            "请打开邮箱查看对应的详情邮件，尽快到官网下单。")
    return title, body


def alert_text(c, new, now=None):
    now = now or dt.datetime.now(BEIJING)
    best = new[0]
    r = _hit_route(c, best)
    # 标题放最前面、最醒目：推送下拉栏一眼就能看出“有票了”
    title = f"🚨🚨🚨有票了！！！🚨🚨🚨 快去订 {_md(best['date'])} {best.get('zh', best['route'])}"
    body = ("🚨 有票了，快去订！\n"
            "余票随时可能被别人订走，请尽快下单。\n\n"
            f"🛳 {zh_short(r).replace('→', ' → ')}\n"
            f"📅 {_md_zh(best['date'], True)} {best['time']} 出发 · {c['adults']} 位\n"
            f"⏰ 发现于北京时间 {now:%m-%d %H:%M}\n\n" +
            _tickets_text(new, c) +
            "\n\n" + DISCLAIMER)
    return title, body


# ---------------------------------------------------------------- 状态

class StateError(RuntimeError):
    pass


_state_reader = StateReader()
_checkpoints = None


def _protected_state():
    global _checkpoints
    if _checkpoints is None:
        from checkpoints import Checkpoints
        _checkpoints = Checkpoints(bytes(_private_key()), os.environ.get("MONITOR_STATE_DB"))
    return _checkpoints


def load_state():
    try:
        if IN_ACTIONS or os.environ.get("MONITOR_STATE_DB"):
            return _protected_state().read(STATE_FILE, log)
        return _state_reader.read(STATE_FILE, log)
    except Exception as exc:
        raise StateError("提醒状态读取失败，未重置") from exc


def save_state(state):
    try:
        if IN_ACTIONS or os.environ.get("MONITOR_STATE_DB"):
            _protected_state().save(STATE_FILE, state)
            return
        raw = json.dumps(state, ensure_ascii=False).encode("utf-8")
        checked_state(raw)
        atomic_write(STATE_FILE, raw)
    except Exception as exc:
        raise StateError("无法安全写入状态") from exc


def canary(op):
    """对照查询：返回查到的航次数；出错返回错误说明。"""
    frm, to = CANARY[op]
    first = oslo_today() + dt.timedelta(days=3)
    sample = {"id": "CANARY", "routes": [{"from": frm, "to": to}], "adults": 2, "operators": [op],
              "dates": [(first + dt.timedelta(days=i)).isoformat() for i in range(28)],
              "categories": DEFAULT_CATEGORIES}
    f = HavilaFetcher() if op == "havila" else Fetcher()
    try:
        return sum(len(v) for v in fetch_all({op: f}, [sample]).values())
    except Exception as e:  # noqa: BLE001
        return f"出错：{e}"
    finally:
        f.close()


def zh_route(r):
    def n(code):
        no, zh = PORTS.get(code, (code, ""))
        return f"{zh.split('（')[0]} {no}".strip()
    return f"{n(r['from'])} → {n(r['to'])}"


def zh_short(r):
    n = lambda code: PORTS.get(code, ("", code))[1].split("（")[0] or code  # noqa: E731
    return f"{n(r['from'])}→{n(r['to'])}"


def _plan_text(c):
    ops = "、".join(OP_SHORT[o] for o in c["operators"])
    cats = "、".join(CAT_SHORT.get(x, x) for x in c["categories"])
    routes = "、".join(zh_short(r).replace("→", " → ") for r in c["routes"])
    return ("🛳 你的监控设置\n"
            f"· 航线：{routes}\n"
            f"· 出发：{'、'.join(_md_zh(d, True) for d in c['dates'])}（挪威当地）\n"
            f"· 邮轮：{ops}\n"
            f"· 人数：{c['adults']} 人同住一间\n"
            f"· 舱型：{cats}\n"
            f"· 频率：每 {CHECK_INTERVAL_MIN:g} 分钟查一次官网，全天不停\n"
            f"· 截止：{_md_zh(c['expires'], True)}")


def _current_text(hits, c):
    if not hits:
        return "目前官网上还没有符合条件的余票，我们会继续盯着，一有票马上提醒你。"
    return f"🔥 官网现在有 {len(hits)} 项可订，请尽快下单！\n\n" + _tickets_text(hits, c)


def _reports_line(c):
    hours = report_hours(c)
    if not hours:
        return ""
    quiet = f"（夜里 {QUIET_START}:00–{QUIET_END}:00 不发）" if quiet_hours(c) else "（全天都发）"
    return f"· 📋 监控报告：每 {hours:g} 小时一封{quiet}，告诉你查了多少次、当前余票情况\n"


def welcome_text(c, hits):
    title = f"📌已开始监控｜{_trip(c)}"
    body = ("✅ 你的挪威邮轮余票监控已经开始运行\n\n" + _plan_text(c) +
            "\n\n📌 现在的情况\n" + _current_text(hits, c) +
            "\n\n📬 之后你会收到\n"
            "· 🚨 有票提醒：一有符合条件的余票，第一时间单独发一封\n" + _reports_line(c) +
            "\n" + DISCLAIMER)
    return title, body


def _trip(c):
    more = f"等{len(c['routes'])}段" if len(c["routes"]) > 1 else ""
    return f"{zh_short(c['routes'][0])}{more} {c['dates'][0][5:]}"


def customer_daily_text(c, st, hits, now):
    n = st.get("checks", 0)
    if hits:
        title = f"✅现在有余票｜{_trip(c)} 可订{len(hits)}项"
    else:
        more = f"等{len(c['routes'])}段" if len(c["routes"]) > 1 else ""
        title = f"监控报告｜暂无余票｜{zh_short(c['routes'][0])}{more} {_md(c['dates'][0])}"
    hours = report_hours(c)
    body = (f"📋 第 {st.get('reports', 0) + 1} 期监控报告\n\n" +
            ("" if hits else "暂时还没有余票，我们一直在帮你盯着。\n\n") +
            f"📊 本期情况（截至北京时间 {now:%m-%d %H:%M}）\n"
            f"· 监控状态：运行正常\n"
            f"· 查询官网：{n} 次\n"
            f"· 累计有票提醒：{st.get('alerts', 0)} 次\n\n" +
            (_current_text(hits, c) + "\n\n" if hits else "") +
            _plan_text(c) +
            (f"\n\n⏭ 下一份报告约 {hours:g} 小时后送达。一有票，会立刻单独发一封提醒。" if hours else "") +
            "\n\n" + DISCLAIMER)
    return title, body


def end_text(c, paused):
    title = f"🔚监控已结束｜{_trip(c)}"
    why = "已按你的要求停止监控。" if paused else "出发日期已过 / 服务已到期，监控自动结束。"
    return title, f"🔚 监控已结束\n\n{why}\n\n" + _plan_text(c) + "\n\n感谢使用，祝旅途愉快！"


def customer_notices(c, st, hits, now, daily):
    """给客户的确认邮件（daily=False）和日报（daily=True）：让客户随时知道监控在跑，不是黑盒。发送失败下一轮再试。"""
    today = now.date().isoformat()
    if not daily:
        if st.get("welcomed"):
            return
        ok, _ = notify(c["id"], c.get("notify", {}), *welcome_text(c, hits))
        if ok:
            st["welcomed"] = today
            st["last_report_at"] = now.isoformat(timespec="seconds")  # 报告从确认后开始计时
            st["checks"] = 0
    elif st.get("welcomed") and report_due(c, st, now):
        ok, _ = notify(c["id"], c.get("notify", {}), *customer_daily_text(c, st, hits, now))
        if ok:
            st["reports"] = st.get("reports", 0) + 1  # 报告期数，报告里显示“第 N 期”
            st["last_report_at"] = now.isoformat(timespec="seconds")
            st["checks"] = 0


def report_hours(c):
    """客户要几小时收一次监控报告：report_hours（如 3、6、12、24），0 = 不发。"""
    if "report_hours" in c:
        return float(c["report_hours"] or 0)
    return 24.0 if c.get("daily_report", True) else 0.0


def quiet_hours(c):
    """客户是否要夜里 23–8 点勿扰（默认要）。客户资料里 "quiet_hours": false = 全天都发报告。"""
    return c.get("quiet_hours", True) is not False


def report_due(c, st, now):
    hours = report_hours(c)
    if not hours:
        return False
    if quiet_hours(c) and (QUIET_START <= now.hour or now.hour < QUIET_END):  # 夜里不打扰（有票提醒不受影响）
        return False
    last = st.get("last_report_at") or (st.get("welcomed") and f"{st['welcomed']}T{QUIET_END:02d}:00:00+08:00")
    if not last:
        return True
    return (now - dt.datetime.fromisoformat(last)).total_seconds() >= hours * 3600 - 300


def daily_report(state, customers, active, failed):
    now = dt.datetime.now(BEIJING)
    if now.hour < REPORT_HOUR or state.get("last_report") == now.date().isoformat():
        return False
    pending = sum(len(state["customers"].get(c["id"], {}).get("pending", [])) for c in active)
    stats = state.get("period", {})
    lines, problems = summary(stats, pending, max(15, CHECK_INTERVAL_MIN * 3))
    if any(not destinations(c.get("notify", {})) for c in active):
        problems.append("存在无有效提醒渠道的监控")
    lines.insert(0, f"北京时间 {now:%m-%d %H:%M}，活跃监控 {len(active)}，清单共 {len(customers)} 条。")
    if stats.get("start"):
        start = dt.datetime.fromisoformat(stats["start"]).astimezone(BEIJING)
        lines.insert(1, f"统计起点 {start:%m-%d %H:%M}（不是自然日）")
    for op in OPERATORS:
        if not any(op in c["operators"] for c in active):
            continue
        try:
            n = canary(op)
        except Exception:
            n = None
        status = "查询失败" if op in failed else "查询成功"
        if not isinstance(n, int) or n <= 0:
            problems.append(f"核查{OPERATORS[op]}对照查询")
            control = "无结果或失败"
        else:
            control = f"{n} 个航次"
        lines.append(f"{OPERATORS[op]}：本轮{status}，对照查询 {control}")
    for c in active:
        st = state["customers"].get(c["id"], {})
        status = "覆盖完整" if complete(c["operators"], failed) else "结果不完整"
        lines.append(f"  {c['id']}：本轮{status}，累计提醒 {st.get('alerts', 0)} 次")
    lines.insert(1, "需关注：" + ("；".join(problems) if problems else "未发现异常"))
    ok, _ = service_alert(report_subject(failed, bool(problems)), "\n".join(lines))
    if ok:
        state["last_report"] = now.date().isoformat()
        state["last_report_at"] = now.isoformat(timespec="seconds")
        state.pop("runs_since_report", None)
        state["period"] = {"start": now.isoformat(timespec="seconds"),
                           "previous": stats["previous"], "segment": stats["previous"]}
    return ok


def end_notices(customers, active_ids, cstate):
    for c in customers:
        st = cstate.get(c["id"])
        if st and st.get("welcomed") and c["id"] not in active_ids:
            ok, _ = notify(c["id"], c.get("notify", {}), *end_text(c, bool(c.get("paused"))))
            if ok:
                st["welcomed"] = None


def check(customers, snapshot=None, health=None):
    today = oslo_today()
    state = load_state()
    cstate = state.setdefault("customers", {})
    active = [c for c in customers if is_active(c, today)]
    log(f"客户 {len(customers)} 个，监控中 {len(active)} 个")
    active_ids = {c["id"] for c in active}
    ids = {c["id"] for c in customers}
    prune_pending(cstate, ids, active_ids)
    if not active:
        if snapshot is not None:
            confirm_roster(snapshot, _fetch_main_roster)
        end_notices(customers, active_ids, cstate)
        state.pop("last_active_round", None)
        state.setdefault("period", {}).pop("previous", None)
        state["period"].pop("last_complete", None)
        state["period"].pop("segment", None)
        state.pop("roster_failures", None)
        state.pop("crash_streak", None)
        save_state(state)
        return None  # 没有要监控的客户：循环也不用继续了

    started = dt.datetime.now(dt.timezone.utc)
    health = health or RunHealth()
    previous = state.get("last_active_round")
    if record_round(state, started, CHECK_INTERVAL_MIN):
        health.stats["gaps"] = health.stats.get("gaps", 0) + 1
        service_alert("【监控间隔异常】已重新开始检查", gap_notice(previous, started.astimezone(BEIJING)))

    # 两家公司分开查、分开记失败次数：一家官网出问题不影响另一家的客户
    voyages, failed, faults = {}, set(), {}
    for op in OPERATORS:
        users = [c for c in active if op in c["operators"]]
        if not users:
            continue
        key = "fail_streak" if op == "hurtigruten" else f"fail_streak_{op}"
        f = None
        try:
            f = HavilaFetcher() if op == "havila" else Fetcher()
            voyages.update(fetch_all({op: f}, [{**c, "operators": [op]} for c in users]))
        except Exception as exc:
            failed.add(op)
            reason = faults[op] = category(exc)
            incident(health.stats, op, reason)
            n = state[key] = state.get(key, 0) + 1
            log(f"[health] {op} 查询失败：{REASONS[reason]}，连续 {n} 轮")
            if n >= FAIL_ALERT_AFTER and (n - FAIL_ALERT_AFTER) % FAIL_ALERT_EVERY == 0:
                service_alert(f"【监控异常】{OPERATORS[op]} 连续 {n} 次查询失败",
                              f"原因类别：{REASONS[reason]}。查询不完整，不能据此判断是否有票。")
            continue
        finally:
            if f is not None:
                try:
                    f.close()
                except Exception:
                    log(f"[health] {op} 清理资源失败")
        log(f"[{op}] 本轮请求官网 {f.requests_made} 次")
        if state.get(key, 0) >= FAIL_ALERT_AFTER:
            service_alert(f"【监控恢复】{OPERATORS[op]} 查询已恢复正常",
                          f"此前连续失败 {state[key]} 轮，本轮已完成查询。")
        state[key] = 0
    # Never use a previous checkout after an outage or send matches from a superseded plan.
    if snapshot is not None:
        confirm_roster(snapshot, _fetch_main_roster)
    end_notices(customers, active_ids, cstate)
    if state.pop("roster_failures", 0):
        service_alert("【监控恢复】清单同步已恢复", "已重新确认清单版本。查询状态以当轮结果为准。")
    requested = {op for c in active for op in c["operators"]}
    outcome = "failed" if failed and failed == requested else ("partial" if failed else "complete")
    stats = track_round(state, started, CHECK_INTERVAL_MIN, outcome)
    for op, reason in faults.items():
        incident(stats, op, reason)
    checked_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    if not failed:
        state["last_ok"] = checked_at

    for c in active:
        cid = c["id"]
        ops = [o for o in c["operators"] if o not in failed]
        if not ops:
            continue
        st = cstate.setdefault(cid, {"seen": {}, "alerts": 0})
        hits = hits_for({**c, "operators": ops, "_multi": len(c["operators"]) > 1}, voyages)
        # Only complete observations can justify a negative report. Keep positive alerts below.
        full = complete(c["operators"], failed)
        if full:
            st["checks"] = st.get("checks", 0) + 1
        try:
            if full:
                customer_notices(c, st, hits, dt.datetime.now(BEIJING), daily=False)
        except Exception as e:  # noqa: BLE001
            log(f"[client] 确认邮件发送出错：{type(e).__name__}")
        latest = {hit_key(h): h["price"] for h in hits}
        targets = destinations(c.get("notify", {}))
        plan(st, latest, failed, _key_op, targets, c.get("max_alerts") or 0)

        def send_part(leg, keys, channel):
            selected = set(keys)
            offers = [h for h in hits if hit_key(h) in selected]
            try:
                message = alarm_text(c, offers) if leg == "short" else alert_text(c, offers)
                ok, _ = notify(cid, channel, *message)
                return ok
            except Exception as exc:
                log(f"[client] 提醒生成或发送失败：{type(exc).__name__}")
                return False

        warn = deliver_pending(st, latest, targets, send_part, lambda: save_state(state), stats, checked_at)
        if hits and not targets:
            st["missing_target"] = st.get("missing_target", 0) + 1
            warn = st["missing_target"] == 1 or st["missing_target"] % FAIL_ALERT_EVERY == 0
        else:
            st.pop("missing_target", None)
        if warn:
            service_alert("【发送失败】有余票提醒未能投递", "请核查发信服务和渠道。仍符合条件时只补发未成功的部分。")
        try:
            if full:
                customer_notices(c, st, hits, dt.datetime.now(BEIJING), daily=True)
        except Exception as e:  # noqa: BLE001
            log(f"[client] 日报发送出错：{type(e).__name__}")

    state.pop("crash_streak", None)
    save_state(state)
    if daily_report(state, customers, active, failed):
        save_state(state)
    return not failed


def crash_alert(e):
    """程序本身出错（客户配置写坏、官网返回了意料之外的数据等）：同样告警，不能只在 Actions 里显示红叉。"""
    state = load_state()
    state.setdefault("customers", {})
    n = state["crash_streak"] = state.get("crash_streak", 0) + 1
    if n == 1 or n % FAIL_ALERT_EVERY == 0:
        try:
            service_alert(f"【监控异常】程序出错（连续 {n} 次）",
                          "本轮未正常完成，请核查运行摘要。")
        except Exception as e2:  # noqa: BLE001
            log(f"告警也发不出去：{type(e2).__name__}")
    save_state(state)


def run_once(health):
    try:
        try:
            snapshot = _latest_enc() if IN_ACTIONS else None
            customers = load_customers(snapshot)
        except Exception as exc:
            raise RosterUnavailable("本轮清单不可验证") from exc
        result = check(customers, snapshot, health)
        health.active = result is not None
        return result
    except StateError:
        raise
    except RosterUnavailable:
        health.stats["config"] = health.stats.get("config", 0) + 1
        state = load_state()
        n = state["roster_failures"] = state.get("roster_failures", 0) + 1
        track_round(state, dt.datetime.now(dt.timezone.utc), CHECK_INTERVAL_MIN, "config")
        log("[config] 清单读取失败或已变更，本轮不使用旧配置，下一轮重新读取")
        if n == 1 or n % FAIL_ALERT_EVERY == 0:
            service_alert("【监控异常】清单同步未完成", "本轮未使用旧清单，暂停发送余票和周期报告。请核查配置。")
        save_state(state)
        return False
    except Exception as e:  # noqa: BLE001
        health.stats["crash"] = health.stats.get("crash", 0) + 1
        log("[health] 本轮发生程序异常")
        crash_alert(e)
        return False


def run_loop():
    """循环查询直到 LOOP_MINUTES 用完。一般异常下一轮重试，状态不可用时停止本次运行。"""
    jitter = float(os.environ.get("JITTER_MAX_SECONDS") or 0)
    if jitter:  # 别总在整点附近请求
        time.sleep(random.uniform(0, jitter))
    start = time.monotonic()
    interval = CHECK_INTERVAL_MIN * 60
    health = RunHealth()
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY") if IN_ACTIONS else None
    all_ok, n = True, 0
    final_retry = False
    while True:
        n += 1
        log(f"===== 第 {n} 轮  {dt.datetime.now(BEIJING):%m-%d %H:%M:%S}（北京时间）")
        try:
            ok = run_once(health)
            health.record(ok)
        except StateError:
            log("[state] 状态不可用，已停止；请检查缓存与磁盘，勿直接重置")
            try:
                sent, _ = service_alert("【监控停止】提醒状态异常",
                                        "未能读取或写入提醒记录。请先核对缓存、磁盘及备份。")
                if not sent:
                    log("[state] 管理员告警未发出")
            except Exception:
                log("[state] 管理员告警未发出")
            return health.finish(log, summary_path, fatal=True)
        if ok is None:
            break
        all_ok = ok and all_ok
        next_at = start + n * interval + random.uniform(-20, 20)
        if final_retry or not LOOP_MINUTES:
            break
        if next_at - start > LOOP_MINUTES * 60:
            if not IN_ACTIONS or not health.allow_final_retry(
                    time.monotonic() - start, next_at - start, interval, LOOP_MINUTES * 60):
                break
            final_retry = True
            log("[health] 末轮首次短暂异常，保留下一个正常间隔复核一次")
        time.sleep(max(5.0, next_at - time.monotonic()))
    # Do not carry the first transient failure into the exit code after recovery.
    if not all_ok and health.last:
        log("::warning::本段存在失败轮次，最终已恢复；请查看运行摘要。")
    # Decide once at the end. A later idle round overrides all earlier activity.
    output = os.environ.get("GITHUB_OUTPUT")
    if IN_ACTIONS and LOOP_MINUTES and output:
        with open(output, "a", encoding="utf-8") as stream:
            stream.write("relay=yes\n" if health.active and not health.idle else "relay=no\n")
    return health.finish(log, summary_path)


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "check"
    if mode == "pubkey":
        # 打印加密用的公钥（公开也没关系），写进仓库的 customers.pub
        log("PUBKEY=" + base64.b64encode(bytes(_private_key().public_key)).decode())
        return

    if mode == "check":
        sys.exit(0 if run_loop() else 1)
    customers = load_customers()

    if mode == "list":
        today = oslo_today()
        active_count = sum(is_active(c, today) for c in customers)
        log(f"清单总数 {len(customers)}，符合启用条件 {active_count}；不代表正在运行")
        return

    if mode == "export":
        # 把完整客户名单（明文）发到管理员邮箱，日志里不打印内容。用于备份 / 交接
        raw = json.dumps({"customers": customers}, ensure_ascii=False, indent=2)
        ok, errors = notify("admin", admin_channels(), f"【客户名单备份】共 {len(customers)} 位",
                            "当前完整客户名单（仓库里 customers.enc 解密后的内容）：\n\n" + raw)
        log("名单已发到管理员邮箱" if ok else f"发送失败：{errors}")
        sys.exit(0 if ok else 1)

    if mode == "test-notify":
        target = sys.argv[2] if len(sys.argv) > 2 else "admin"
        if target == "admin":
            channels = admin_channels()
        elif target == "alerts":
            # 异常提醒的收件邮箱：发一封和真异常同样格式的测试（纯文字、标题无 emoji）
            ok, errors = notify("alerts", alert_channels(), "【测试】监控异常提醒已连通",
                                "这是一条测试消息，不是真的出了问题。\n"
                                "以后官网连续查不通、程序出错、有票提醒发不出去时，都会这样发到这个邮箱。")
            log("测试消息已发送" if ok else f"测试失败：{errors}")
            sys.exit(0 if ok else 1)
        else:
            match = [c for c in customers if c["id"] == target]
            if not match:
                sys.exit(f"找不到客户 {target}")
            channels = match[0].get("notify", {})
        ok, errors = notify(target, channels, "【测试】余票监控提醒已连通",
                            "这是一条测试消息。收到说明提醒渠道没问题，有票时会通过这里通知你。")
        log("测试消息已发送" if ok else f"测试失败：{errors}")
        sys.exit(0 if ok else 1)

    if mode == "preview-mail":
        # 用编的余票数据，把“有票提醒”和“监控报告”两封发到管理员邮箱看效果（不发客户）
        target = sys.argv[2] if len(sys.argv) > 2 else "admin"
        match = [c for c in customers if c["id"] == target]
        c = dict(match[0]) if match else {
            "id": "SAMPLE", "operators": ["hurtigruten", "havila"], "routes": [{"from": "TOS", "to": "SVJ"}],
            "dates": [(dt.date.today() + dt.timedelta(days=50)).isoformat()], "adults": 2,
            "categories": DEFAULT_CATEGORIES, "report_hours": 6}
        c.setdefault("expires", c["dates"][-1])
        r, day = c["routes"][0], c["dates"][0]
        zh = zh_short(r)
        name = f"{PORTS.get(r['from'], (r['from'],))[0]}→{PORTS.get(r['to'], (r['to'],))[0]}"
        hits = [{"op": "havila", "route": f"Havila {name}", "zh": zh, "date": day, "time": "01:30",
                 "ship": "Havila Polaris", "arrive": f"{day} 18:15", "cat": "PolarInside", "code": "I2",
                 "label": "内舱 Inside（无窗，最便宜的舱位）", "price": 1890, "left": 3},
                {"op": "hurtigruten", "route": f"海达路德 {name}", "zh": zh, "date": day, "time": "01:30",
                 "ship": "MS Richard With", "arrive": f"{day} 18:30", "cat": "PolarOutside", "price": 2350}]
        hits = [h for h in hits if h["op"] in c["operators"]] or hits
        now = dt.datetime.now(BEIJING)
        ok0, e0 = notify("admin", admin_channels(), *[("【预览】" + x if i == 0 else x)
                                                      for i, x in enumerate(alarm_text(c, hits))])
        ok1, e1 = notify("admin", admin_channels(), *[("【预览】" + x if i == 0 else x)
                                                      for i, x in enumerate(alert_text(c, hits))])
        ok1, e1 = ok0 and ok1, e0 + e1
        ok2, e2 = notify("admin", admin_channels(), *[("【预览】" + x if i == 0 else x) for i, x in enumerate(
            customer_daily_text(c, {"checks": 72, "alerts": 0, "reports": 2, "last_report_at": now.isoformat()},
                                [], now))])
        log("预览邮件已发到管理员邮箱" if ok1 and ok2 else f"预览发送失败：{e1 + e2}")
        sys.exit(0 if ok1 and ok2 else 1)

    if mode == "selftest":
        # 参数可写：日期、航线（如 BGO-TRD）、或 航线@日期（如 BGO-TRD@2027-01-15）；
        # 前面加 havila: 查 Havila（如 havila:TOS-SVJ@2027-01-11）
        arg = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] != "admin" else ""
        op = "hurtigruten"
        if ":" in arg:
            op, arg = arg.split(":", 1)
            op = op.strip().lower()
            if op not in OPERATORS:
                sys.exit(f"不认识的公司 {op}，只能是 {list(OPERATORS)}")
        route, _, day = arg.rpartition("@") if "@" in arg else (("", "", arg) if arg[:2] == "20" else (arg, "", ""))
        day = day or (oslo_today() + dt.timedelta(days=60)).isoformat()
        frm, _, to = (route or "TOS-SVJ").upper().partition("-")
        cats = list(CATEGORY_INFO) if op == "havila" else DEFAULT_CATEGORIES
        sample = {"id": "SELFTEST", "routes": [{"from": frm, "to": to}], "dates": [day],
                  "adults": 2, "categories": cats, "operators": [op], "accessible": True}
        f = HavilaFetcher() if op == "havila" else Fetcher()
        try:
            voyages = fetch_all({op: f}, [sample])
            hits = hits_for(sample, voyages)
        finally:
            f.close()
        log(f"接口响应：{OPERATORS[op]}，请求 {f.requests_made} 次，结果 {len(hits)} 项")
        return

    sys.exit(f"不认识的命令：{mode}")


if __name__ == "__main__":
    main()
