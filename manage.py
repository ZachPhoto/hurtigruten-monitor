#!/usr/bin/env python3
"""接单管理小工具（在自己电脑上运行，客户资料只存在本地 customers.json，不进仓库）。

  python manage.py add              按问卷一步步录入新客户
  python manage.py list             查看所有客户
  python manage.py pause C001       暂停（客户已订到 / 退款）
  python manage.py resume C001      恢复
  python manage.py remove C001      删除
  python manage.py seal             把 customers.json 加密成 customers.enc（提交到仓库后几分钟内生效，推荐）
  python manage.py order '<订单JSON>' [--dispatch]
                                    【推荐，任何 agent 都能用】把订单加密成一串乱码；加 --dispatch 直接交给
                                    GitHub Actions“录入/修改客户”去执行（需要 gh 已登录或 GH_TOKEN）。
                                    订单格式见 orders.py 开头和 HANDOVER.md。不需要本地 customers.json。
  python manage.py push             （旧办法）把 customers.json 上传到 GitHub Secret CUSTOMERS_JSON
                                    （需要已安装并登录 GitHub CLI：gh auth login）

请勿把明文提交至仓库。已有密文时必须先核对完整明文清单再进行本地编辑。
"""
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

from safety import atomic_write, checked_payload, editable, next_id, validate_ids

HERE = Path(__file__).resolve().parent
FILE = HERE / "customers.json"
sys.path.insert(0, str(HERE))
from monitor import PORTS as _PORTS  # noqa: E402


def _plain(name):
    t = name.strip().lower()
    for a, b in (("ø", "o"), ("oe", "o"), ("æ", "ae"), ("å", "a"), ("aa", "a")):
        t = t.replace(a, b)
    return t


# 港口名（挪威语、去掉特殊字母的写法、中文）→ 代码
PORTS = {}
for _code, (_no, _zh) in _PORTS.items():
    PORTS[_plain(_no)] = _code
    PORTS[_zh.split("（")[0]] = _code
    PORTS[_code.lower()] = _code
# 常见的其他中文译名 / 简称
for _alias, _code in {
    "北角": "HVG", "斯沃尔韦尔": "SVJ", "斯沃尔沃": "SVJ", "斯沃尔维尔": "SVJ", "罗弗敦": "SVJ",
    "博多": "BOO", "博德": "BOO", "特罗姆索": "TOS", "特罗姆斯": "TOS", "特罗姆瑟": "TOS",
    "卑尔根": "BGO", "希尔克内斯": "KKN", "基尔克内斯": "KKN", "希尔科内斯": "KKN",
    "特隆赫姆": "TRD", "特隆海姆": "TRD", "奥勒松": "AES", "哈默弗斯特": "HFT", "哈默菲斯特": "HFT",
    "霍宁斯沃格": "HVG", "斯坦松": "STU", "哈尔斯塔": "HRD", "哈尔斯塔德": "HRD",
}.items():
    PORTS[_alias] = _code
CATS = {"1": "PolarInside", "2": "PolarOutside", "3": "ArcticSuperior", "4": "ExpeditionSuite", "5": "DECK"}


def load():
    return editable(FILE)


def save(data):
    validate_ids(data["customers"])
    atomic_write(FILE, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
    print("已保存明文。核对完整清单后再用 seal 加密，勿提交明文。")


REPO = "lukaphoto2024-alt/hurtigruten-monitor"


def ask(q, default="", check=None):
    """提问；填错了会提示并让你重填，不会把前面填好的内容弄丢。"""
    while True:
        a = input(f"{q}{f' [{default}]' if default else ''}：").strip() or default
        if check is None:
            return a
        try:
            return check(a)
        except (ValueError, KeyError) as e:
            print(f"  填写有误：{e}，请重新填。")


def port(name):
    code = PORTS.get(_plain(name)) or PORTS.get(name.strip()) or PORTS.get(name.strip().split("（")[0])
    if not code:
        raise ValueError(f"不认识的港口“{name}”。可用港口：" +
                         "、".join(f"{v[1].split('（')[0]}({k})" for k, v in _PORTS.items()))
    return code


def _route(line):
    parts = line.replace("→", " ").replace("-", " ").replace("，", " ").replace(",", " ").split()
    if len(parts) != 2:
        raise ValueError("起点和终点之间用空格隔开，如“特罗姆瑟 斯沃尔维尔”")
    return {"from": port(parts[0]), "to": port(parts[1])}


def _dates(text):
    ds = [d.strip() for d in text.replace("，", ",").split(",") if d.strip()]
    if not ds:
        raise ValueError("至少填一个日期")
    for d in ds:
        dt.date.fromisoformat(d)
    return sorted(ds)


def _int(text):
    n = int(text)
    if n < 0:
        raise ValueError("不能是负数")
    return n


def add():
    data = load()
    cid = ask("客户编号", next_id(data["customers"]))
    validate_ids([*data["customers"], {"id": cid}])
    note = ask("备注（小红书昵称、订单号、金额，只你自己看）")
    routes = []
    print("航线：每行一段，起点和终点用空格隔开，中文/挪威语/代码都行，如 “特罗姆瑟 斯沃尔维尔”、“Tromso Svolvaer”、“TOS SVJ”，空行结束")
    while True:
        line = input("  航线：").strip()
        if not line:
            if routes:
                break
            print("  至少填一段航线。")
            continue
        try:
            routes.append(_route(line))
            print(f"    已记录 {routes[-1]['from']} → {routes[-1]['to']}")
        except ValueError as e:
            print(f"  填写有误：{e}，请重新填这一行。")
    print("盯哪家：1 海达路德 Hurtigruten  2 哈维拉 Havila  3 两家都盯")
    operators = ask("选择", "1", lambda a: {"1": ["hurtigruten"], "2": ["havila"],
                                            "3": ["hurtigruten", "havila"]}[a])
    dates = ask("出发日期（挪威当地的开船日期；凌晨 1:30 开的船就填当天，多个用逗号，如 2027-02-09,2027-02-10）",
                check=_dates)
    adults = ask("人数（同住一间）", "2", _int)
    print("舱型：1 内舱无窗  2 外舱有窗  3 高级外舱  4 套房  5 大厅座位")
    print("  （Havila：1=Interior 内舱，2=Seaview 海景舱，4=套房，5=甲板位/躺椅；3 对 Havila 无效）")
    cats = [CATS[x] for x in ask("要盯哪些（如 1235）", "1235") if x in CATS]
    notify = {
        "email": [e.strip() for e in ask("提醒邮箱（多个用逗号，可空）").split(",") if e.strip()],
        "serverchan": ask("Server酱 SendKey（可空）"),
        "pushplus": ask("PushPlus token（可空）"),
        "wecom": ask("企业微信群机器人 key（可空）"),
    }
    notify = {k: v for k, v in notify.items() if v}
    while not notify:
        print("  至少要填一个提醒渠道。")
        notify = {k: v for k, v in {
            "email": [e.strip() for e in ask("提醒邮箱（多个用逗号）").split(",") if e.strip()],
            "serverchan": ask("Server酱 SendKey（可空）"),
        }.items() if v}
    data["customers"].append({
        "id": cid, "note": note, "operators": operators, "routes": routes, "dates": sorted(dates), "adults": adults,
        "categories": cats or list(CATS.values())[:3] + ["DECK"], "accessible": ask("Havila 无障碍舱也提醒吗（y/n）", "n").lower() == "y",
        "notify": notify, "expires": ask("服务截止日期", max(dates), lambda d: dt.date.fromisoformat(d).isoformat()),
        "max_alerts": ask("最多提醒几次（0=不限）", "0", _int), "paused": False,
        "report_hours": ask("几小时给客户发一次监控报告（如 3、6、12、24；0=不发）", "6", _int),
        "quiet_hours": ask("夜里 23–8 点不发监控报告吗（y=勿扰 / n=全天都发）", "y").lower() != "n",
    })
    save(data)
    print(f"建议上传后在 GitHub Actions 里手动运行一次 test-notify {cid}，确认客户能收到。")


def set_paused(cid, paused):
    data = load()
    for c in data["customers"]:
        if c["id"] == cid:
            c["paused"] = paused
            save(data)
            return
    sys.exit(f"找不到 {cid}")


def remove(cid):
    data = load()
    before = len(data["customers"])
    data["customers"] = [c for c in data["customers"] if c["id"] != cid]
    if len(data["customers"]) == before:
        sys.exit(f"找不到 {cid}")
    save(data)


def push():
    raw = checked_payload(load()).decode("utf-8")
    # 指定仓库，在哪个文件夹运行都能推（需要已安装 GitHub CLI 并 gh auth login）
    subprocess.run(["gh", "secret", "set", "CUSTOMERS_JSON", "--repo", REPO, "--body", raw], check=True, cwd=HERE)
    print("已更新 GitHub Secret CUSTOMERS_JSON。")
    # 正在跑的查询循环读的是旧客户列表：停掉它，马上重新开一段，新客户立刻生效
    try:
        out = subprocess.run(["gh", "run", "list", "--repo", REPO, "--workflow", "monitor.yml",
                              "--status", "in_progress", "--json", "databaseId", "-q", ".[].databaseId"],
                             check=True, capture_output=True, text=True).stdout.split()
        for run_id in out:
            subprocess.run(["gh", "run", "cancel", run_id, "--repo", REPO], check=False)
        subprocess.run(["gh", "workflow", "run", "monitor.yml", "--repo", REPO, "-f", "mode=check"], check=True)
        print("已重启云端监控，新客户资料马上生效（1~2 分钟后可在 GitHub Actions 里看到）。")
    except (subprocess.CalledProcessError, FileNotFoundError):
        print("自动重启监控没成功：请到 GitHub Actions 手动运行一次 check，否则最晚 2 小时后才生效。")


def seal():
    """用仓库里的公钥 customers.pub 加密客户资料。公钥谁都能看，只有 GitHub Actions 能解密。"""
    import base64
    from nacl.public import PublicKey, SealedBox
    pub = PublicKey(base64.b64decode((HERE / "customers.pub").read_text().strip()))
    raw = checked_payload(load())
    encrypted = base64.b64encode(SealedBox(pub).encrypt(raw))
    atomic_write(HERE / "customers.enc", encrypted + b"\n")
    print("已生成 customers.enc。提交并推到 main 后，云端监控几分钟内就会用上新资料。")


def order(args):
    import orders
    dispatch = "--dispatch" in args
    args = [a for a in args if a != "--dispatch"]
    if not args:
        sys.exit("用法：python manage.py order '<订单JSON>' 或 order @订单文件.json [--dispatch]")
    text = Path(args[0][1:]).read_text(encoding="utf-8") if args[0].startswith("@") else args[0]
    try:
        blob = orders.seal_order(json.loads(text))
    except (ValueError, KeyError) as e:
        sys.exit(f"订单有误：{e}")
    if not dispatch:
        print(blob)
        print("\n把上面这串（已加密）交给工作流 customers.yml 的 order 输入，例如：", file=sys.stderr)
        print(f"gh api -X POST repos/{REPO}/actions/workflows/customers.yml/dispatches "
              f"-f ref=main -f 'inputs[order]=<上面那串>'", file=sys.stderr)
        return
    subprocess.run(["gh", "api", "-X", "POST", f"repos/{REPO}/actions/workflows/customers.yml/dispatches",
                    "-f", "ref=main", "-f", f"inputs[order]={blob}"], check=True)
    print("已提交给 GitHub Actions“录入/修改客户”。1~2 分钟后看运行结果：\n"
          f"gh api 'repos/{REPO}/actions/workflows/customers.yml/runs?per_page=1' -q '.workflow_runs[0] | .html_url, .status, .conclusion'")


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    arg = sys.argv[2] if len(sys.argv) > 2 else None
    if cmd == "add":
        add()
    elif cmd == "list":
        subprocess.run([sys.executable, str(HERE / "monitor.py"), "list"], check=False)
    elif cmd in ("pause", "resume") and arg:
        set_paused(arg, cmd == "pause")
    elif cmd == "remove" and arg:
        remove(arg)
    elif cmd == "order":
        order(sys.argv[2:])
    elif cmd == "seal":
        seal()
    elif cmd == "push":
        push()
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
