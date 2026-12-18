"""接单（录入 / 修改客户）——任何能访问本仓库的 agent 都能做，不需要任何本地明文客户名单。

流程：
  1. agent 把用户发来的客户信息写成“订单” JSON（明文只在 agent 自己的环境里）；
  2. python manage.py order '<订单 JSON>'   用公钥 customers.pub 加密成一串乱码（谁都能加密，只有 Actions 能解密）；
  3. 把这串乱码交给 GitHub Actions 工作流“录入/修改客户”（customers.yml）。它在 Actions 里：
     解密订单 + 解密现有 customers.enc → 合并 → 重新加密 → 直接提交到 main → 给客户发测试邮件 → 把最新完整名单发到管理员邮箱备份。

订单格式（单个对象，或多个对象组成的列表，按顺序执行）：
  {"action": "add", "customer": {...}}                 新增；没写 id 就自动编号（C002、C003…）；id 已存在则整条替换
  {"action": "update", "id": "C001", "set": {...}}     只改部分字段，如 {"report_hours": 3} 或 {"dates": ["2027-02-10"]}
  {"action": "pause" | "resume" | "remove", "id": "C001"}

customer 字段和 customers.example.json 一样，另外为了方便，允许这些“口语化”写法（会自动转成标准格式）：
  routes:     ["特罗姆瑟 斯沃尔维尔", "TOS-BOO"] 或 [{"from": "TOS", "to": "SVJ"}]
  operators:  "海达路德" / "havila" / "两家" 或 ["hurtigruten", "havila"]
  categories: "1235"（1 内舱 2 外舱 3 高级外舱 4 套房 5 大厅）或标准代码列表
  notify:     也可以直接写 "email": ["a@qq.com"]（放在 customer 顶层）
"""
import base64
import datetime as dt
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import monitor  # noqa: E402
from safety import atomic_write, existing_roster, next_id, validate_ids  # noqa: E402

CAT_NUM = {"1": "PolarInside", "2": "PolarOutside", "3": "ArcticSuperior", "4": "ExpeditionSuite", "5": "DECK"}
CAT_ALL = set(CAT_NUM.values())
OPS_WORDS = {
    "hurtigruten": ["hurtigruten"], "海达路德": ["hurtigruten"], "1": ["hurtigruten"],
    "havila": ["havila"], "哈维拉": ["havila"], "2": ["havila"],
    "两家": ["hurtigruten", "havila"], "both": ["hurtigruten", "havila"], "3": ["hurtigruten", "havila"],
}
DEFAULTS = {"adults": 2, "operators": ["hurtigruten"], "categories": monitor.DEFAULT_CATEGORIES,
            "accessible": False, "max_alerts": 0, "paused": False, "report_hours": 6, "quiet_hours": True,
            "note": ""}


class OrderError(ValueError):
    pass


def _port(name):
    from manage import port  # 港名（中文 / 挪威语 / 代码）→ 代码
    return port(name)


def _routes(v):
    out = []
    for r in (v if isinstance(v, list) else [v]):
        if isinstance(r, dict):
            out.append({"from": _port(r["from"]), "to": _port(r["to"])})
        else:
            parts = str(r).replace("→", " ").replace("-", " ").replace("，", " ").replace(",", " ").split()
            if len(parts) != 2:
                raise OrderError(f"航线“{r}”看不懂，写成“特罗姆瑟 斯沃尔维尔”或“TOS-SVJ”")
            out.append({"from": _port(parts[0]), "to": _port(parts[1])})
    if not out:
        raise OrderError("至少要一段航线")
    for r in out:
        if r["from"] == r["to"]:
            raise OrderError(f"起点终点相同：{r['from']}")
    return out


def _operators(v):
    if isinstance(v, str):
        if v.strip().lower() not in OPS_WORDS:
            raise OrderError(f"operators “{v}” 看不懂，用 海达路德 / havila / 两家")
        return OPS_WORDS[v.strip().lower()]
    ops = [o.strip().lower() for o in v]
    bad = [o for o in ops if o not in monitor.OPERATORS]
    if bad or not ops:
        raise OrderError(f"operators 写错了：{v}")
    return ops


def _categories(v):
    if isinstance(v, str):
        cats = [CAT_NUM[x] for x in v if x in CAT_NUM]
    else:
        cats = [CAT_NUM.get(str(x), x) for x in v]
    bad = [c for c in cats if c not in CAT_ALL]
    if bad or not cats:
        raise OrderError(f"categories 写错了：{v}（可用 {sorted(CAT_ALL)} 或数字 1-5）")
    return list(dict.fromkeys(cats))


def _dates(v):
    ds = [v] if isinstance(v, str) else list(v)
    ds = [d.strip() for s in ds for d in str(s).replace("，", ",").split(",") if d.strip()]
    if not ds:
        raise OrderError("至少要一个出发日期")
    for d in ds:
        try:
            dt.date.fromisoformat(d)
        except ValueError:
            raise OrderError(f"日期“{d}”格式不对，要 YYYY-MM-DD") from None
    return sorted(set(ds))


def _notify(c):
    n = dict(c.get("notify") or {})
    for k in ("email", "serverchan", "pushplus", "wecom"):
        if k in c:
            n[k] = c.pop(k)
    if isinstance(n.get("email"), str):
        n["email"] = [e.strip() for e in n["email"].replace("，", ",").split(",") if e.strip()]
    n = {k: v for k, v in n.items() if v}
    for e in n.get("email", []):
        if "@" not in e:
            raise OrderError("有个提醒邮箱格式不对")
    if not n:
        raise OrderError("至少要一个提醒渠道（通常是客户的 QQ 邮箱）")
    return n


def normalize(c, partial=False):
    """把口语化写法转成标准格式并检查。partial=True 时只处理给出的字段（update 用）。"""
    c = dict(c)
    out = {}
    if any(k in c for k in ("notify", "email", "serverchan", "pushplus", "wecom")) or not partial:
        out["notify"] = _notify(c)
    conv = {"routes": _routes, "operators": _operators, "categories": _categories, "dates": _dates}
    for k, v in c.items():
        if k in ("notify", "email", "serverchan", "pushplus", "wecom"):
            continue
        if k in conv:
            out[k] = conv[k](v)
        elif k in ("adults", "max_alerts", "report_hours"):
            if not isinstance(v, int) or isinstance(v, bool) or v < 0 or (k == "adults" and v < 1):
                raise OrderError(f"{k} 要填非负整数")
            out[k] = v
        elif k in ("accessible", "paused", "quiet_hours"):
            if not isinstance(v, bool):
                raise OrderError(f"{k} 要填 true / false")
            out[k] = v
        elif k == "expires":
            try:
                out[k] = dt.date.fromisoformat(str(v)).isoformat()
            except ValueError:
                raise OrderError("expires 格式不对，要 YYYY-MM-DD") from None
        elif k in ("id", "note"):
            out[k] = str(v).strip()
        else:
            raise OrderError(f"不认识的字段 {k}")
    if not partial:
        for k in ("routes", "dates"):
            if k not in out:
                raise OrderError(f"缺少 {k}")
        for k, v in DEFAULTS.items():
            out.setdefault(k, v)
        dates = out["dates"]
        if not isinstance(dates, list) or not dates:
            raise OrderError("至少需要一个出发日期")
        out.setdefault("expires", max(dates))
    return out


def apply(data, orders):
    """把订单应用到客户名单上。返回 (新名单, 变更说明列表, 需要发测试邮件的客户编号)。"""
    customers = data["customers"]
    validate_ids(customers)
    changes, test_ids = [], []
    for o in (orders if isinstance(orders, list) else [orders]):
        action = o.get("action")
        if action == "add":
            c = normalize(o.get("customer") or {})
            c = {"id": c.get("id") or next_id(customers), **{k: v for k, v in c.items() if k != "id"}}
            old = [i for i, x in enumerate(customers) if x["id"] == c["id"]]
            if old:
                customers[old[0]] = c
                changes.append(f"{c['id']} 整条替换")
            else:
                customers.append(c)
                changes.append(f"{c['id']} 新增")
            test_ids.append(c["id"])
            continue
        cid = str(o.get("id", "")).strip()
        idx = [i for i, x in enumerate(customers) if x["id"] == cid]
        if not idx:
            raise OrderError(f"找不到客户 {cid or '（没写 id）'}")
        i = idx[0]
        if action == "update":
            patch = normalize(o.get("set") or {}, partial=True)
            patch.pop("id", None)
            if not patch:
                raise OrderError("update 没有要改的字段（写在 set 里）")
            customers[i].update(patch)
            changes.append(f"{cid} 修改 {', '.join(patch)}")
            if "notify" in patch:
                test_ids.append(cid)
        elif action in ("pause", "resume"):
            customers[i]["paused"] = action == "pause"
            changes.append(f"{cid} {'暂停' if action == 'pause' else '恢复'}")
        elif action == "remove":
            customers.pop(i)
            changes.append(f"{cid} 删除")
        else:
            raise OrderError(f"不认识的 action：{action}（只能是 add/update/pause/resume/remove）")
    remaining = validate_ids(customers)
    return data, changes, [cid for cid in dict.fromkeys(test_ids) if cid in remaining]


# ---------------------------------------------------------------- 加密

def _pub():
    from nacl.public import PublicKey
    return PublicKey(base64.b64decode((HERE / "customers.pub").read_text().strip()))


def seal_bytes(raw: bytes) -> str:
    from nacl.public import SealedBox
    return base64.b64encode(SealedBox(_pub()).encrypt(raw)).decode()


def seal_order(order) -> str:
    """agent 端：检查订单格式，然后加密。明文不离开本机。"""
    for o in (order if isinstance(order, list) else [order]):  # 先在本地检查一遍，早发现错误
        if o.get("action") == "add":
            normalize(o.get("customer") or {})
        elif o.get("action") == "update":
            normalize(o.get("set") or {}, partial=True)
        elif o.get("action") not in ("pause", "resume", "remove"):
            raise OrderError(f"不认识的 action：{o.get('action')}")
    return seal_bytes(json.dumps(order, ensure_ascii=False).encode("utf-8"))


def _mask_all(obj):
    """公开仓库的日志所有人可见：把订单 / 名单里的邮箱、key、备注统统打码。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("notify", "note", "email", "serverchan", "pushplus", "wecom"):
                for s in (v.values() if isinstance(v, dict) else [v]):
                    for item in (s if isinstance(s, list) else [s]):
                        if isinstance(item, str) and item.strip():
                            monitor.mask(item.strip())
            else:
                _mask_all(v)
    elif isinstance(obj, list):
        for v in obj:
            _mask_all(v)


def apply_in_actions(blob: str | list[str]):
    """Actions 端：解密订单和现有名单 → 合并 → 重新加密写回 customers.enc。"""
    from nacl.public import SealedBox
    try:
        box = SealedBox(monitor._private_key())
        order = []
        for item in ([blob] if isinstance(blob, str) else blob):
            decoded = json.loads(box.decrypt(base64.b64decode(item.strip())))
            order.extend(decoded if isinstance(decoded, list) else [decoded])
        if not order:
            sys.exit("空订单，未修改名单")
    except Exception:  # noqa: BLE001
        sys.exit("订单解密失败：订单要用仓库当前的 customers.pub 加密（python manage.py order ...）")
    _mask_all(order)
    enc_file = HERE / "customers.enc"
    try:
        data = existing_roster(enc_file, monitor.decrypt_customers)
    except (OSError, ValueError, RuntimeError):
        sys.exit("原名单缺失、损坏、编号冲突或无法解密；已中止，未创建新名单")
    _mask_all(data)
    try:
        data, changes, test_ids = apply(data, order)
    except (ValueError, KeyError, TypeError, AttributeError):
        sys.exit("订单格式或编号无效；未保存本次变更")
    raw = json.dumps(data, ensure_ascii=False, indent=2)
    atomic_write(enc_file, (seal_bytes(raw.encode("utf-8")) + "\n").encode("ascii"))
    return data, changes, test_ids, raw


def actions_main():
    """customers.yml 调用：python orders.py apply。
    订单来源：环境变量 ORDER（手动/接口触发），或仓库 orders/ 目录里的 *.enc 文件（agent 只能推代码时用），处理完删除。"""
    blob = os.environ.get("ORDER", "").strip()
    files = sorted((HERE / "orders").glob("*.enc")) if (HERE / "orders").is_dir() else []
    blobs = [blob] if blob else [f.read_text().strip() for f in files]
    if not blobs:
        sys.exit("没有收到订单（ORDER 为空，orders/ 里也没有 *.enc）")
    # Validate the entire batch, including later files, before replacing the roster once.
    _, changes, test_ids, raw = apply_in_actions(blobs)
    if not blob:
        for f in files:
            f.unlink()
    monitor.log(f"本次变更 {len(changes)} 项，详情见管理员通知")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"changes={'；'.join(changes)}\n")
            f.write(f"test_ids={' '.join(test_ids)}\n")
    # 把最新完整名单（明文）发到管理员邮箱：既是通知，也是备份；任何 agent 丢了上下文都能从这里恢复
    ok, _ = monitor.notify("admin", monitor.admin_channels(), "【客户资料已更新】" + "；".join(changes),
                           "本次变更：" + "；".join(changes) + "\n\n最新完整客户名单（已加密存入仓库 customers.enc，这里是备份）：\n\n" + raw)
    monitor.log("已把最新名单备份发到管理员邮箱" if ok else "管理员邮箱备份没发出去（不影响名单更新）")


if __name__ == "__main__":
    if sys.argv[1:2] == ["apply"]:
        actions_main()
    else:
        print(__doc__)
