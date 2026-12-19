"""Network-free policy for freshness checks, alert retries and reporting."""
import datetime as dt
import hashlib
import json

from incidents import fault_lines


class RosterUnavailable(RuntimeError):
    pass


def current_roster(fetch):
    try:
        blob = fetch().strip()
        if not blob:
            raise ValueError("missing snapshot")
        return blob
    except (OSError, ValueError, RuntimeError) as exc:
        raise RosterUnavailable("不能确认最新清单") from exc


def confirm_roster(expected, fetch):
    if expected != current_roster(fetch):
        raise RosterUnavailable("查询期间清单已变更")


def destinations(channels):
    # One transport per attempt: a second channel's success must not hide an email failure.
    result = {}
    for name, values in channels.items():
        if name not in {"email", "pushplus", "wecom", "serverchan"}:
            continue
        for value in values if isinstance(values, list) else [values]:
            if not value:
                continue
            token = hashlib.sha256(json.dumps([name, value]).encode()).hexdigest()
            result[token] = {name: [value] if name == "email" else value}
    return result


def increment(stats, name):
    stats[name] = stats.get(name, 0) + 1


def track_round(state, now, interval, result):
    now = now.replace(microsecond=0)
    stats = state.setdefault("period", {})
    when = now.isoformat(timespec="seconds")
    stats.setdefault("start", when)
    segment = dt.datetime.fromisoformat(stats.setdefault("segment", when))
    if stats.get("previous"):
        gap = (now - dt.datetime.fromisoformat(stats["previous"])).total_seconds()
        stats["max_gap"] = max(stats.get("max_gap", 0), gap)
    stats["previous"] = when
    increment(stats, result)
    increment(stats, "rounds")
    # Integrate capped time between observations, rather than counting two close
    # samples on opposite sides of a five-minute boundary as ten minutes covered.
    if result == "complete":
        if stats.get("last_complete"):
            seconds = (now - dt.datetime.fromisoformat(stats["last_complete"])).total_seconds()
            stats["covered"] = stats.get("covered", 0) + min(max(seconds, 0), interval * 60)
        stats["last_complete"] = when
    stats["elapsed"] = stats.get("elapsed", 0) + max(0, (now - segment).total_seconds())
    stats["segment"] = when
    return stats


def summary(stats, pending, threshold):
    elapsed = stats.get("elapsed", 0)
    covered = stats.get("covered", 0)
    coverage = f"{min(100, covered / elapsed * 100):.1f}%" if elapsed and stats.get("rounds", 0) > 1 else "样本不足"
    gap = stats.get("max_gap")
    longest = f"{gap / 60:.1f} 分钟" if gap is not None else "样本不足"
    failures = stats.get("partial", 0) + stats.get("failed", 0)
    problems = []
    if failures:
        problems.append("核查查询失败")
    if stats.get("config", 0):
        problems.append("核查清单同步")
    if stats.get("delivery_errors", 0) or pending:
        problems.append("核查提醒投递")
    if (gap or 0) >= threshold * 60:
        problems.append("核查运行空档")
    lines = [f"本期已记录 {stats.get('rounds', 0)} 轮；估算完整查询覆盖率 {coverage}",
             f"完整 {stats.get('complete', 0)} 轮；部分失败 {stats.get('partial', 0)} 轮；"
             f"全部失败 {stats.get('failed', 0)} 轮；清单不可用或变更跳过 {stats.get('config', 0)} 轮",
             f"余票提醒（详情首次提交成功）{stats.get('alerts', 0)} 次；补发尝试 {stats.get('retries', 0)} 次",
             f"双消息投递失败 {stats.get('delivery_errors', 0)} 次，其中邮件 {stats.get('mail_errors', 0)} 次；"
             f"待补发批次 {pending}",
             f"最长相邻检查间隔 {longest}；覆盖率仅估算已记录首末轮之间的时间，不代表连续有票或邮件到达。"]
    lines.extend(fault_lines(stats))
    return lines, problems


def prune_pending(records, ids, active):
    for cid in list(records):
        if cid not in ids:
            del records[cid]
        elif cid not in active:
            records[cid].pop("pending", None)


def plan(st, available, failed, source, targets, limit):
    """Group offers per alert, retaining per-destination progress only for eligible offers."""
    prev = st["seen"]
    fresh = {key for key, price in available.items() if key not in prev or
             (price is not None and prev[key] is not None and price < prev[key])}
    st["seen"] = {**{k: p for k, p in prev.items() if source(k) in failed}, **available}
    queue = []
    for batch in st.get("pending", []):
        # A new lower price is a new event. Do not resurrect a stale description.
        batch["keys"] = [k for k in batch["keys"] if k in st["seen"] and k not in fresh]
        batch["todo"] = {t: legs for t, legs in batch["todo"].items() if t in targets}
        if batch["keys"] and batch["todo"]:
            queue.append(batch)
    reserved = sum(not b["counted"] for b in queue)
    if fresh and not targets:
        for key in fresh:
            st["seen"].pop(key, None)
    if fresh and (not limit or st.get("alerts", 0) + reserved < limit) and targets:
        queue.append({"keys": sorted(fresh), "counted": False, "attempts": 0,
                      "todo": {token: ["short", "detail"] for token in targets}})
    st["pending"] = queue
    return queue


def deliver_pending(st, available, targets, send, persist, stats, when):
    """Send only unfinished parts of still-confirmed offers; checkpoint each outcome."""
    warn = False
    for batch in list(st["pending"]):
        if not all(key in available for key in batch["keys"]):
            continue  # Unknown source: wait for a complete observation of this batch.
        batch["attempts"] += 1
        for leg in ("short", "detail"):
            for token, todo in list(batch["todo"].items()):
                if leg not in todo:
                    continue
                if batch["attempts"] > 1:
                    increment(stats, "retries")
                channel = targets[token]
                ok = send(leg, batch["keys"], channel)
                if ok:
                    todo.remove(leg)
                    if not todo:
                        del batch["todo"][token]
                    if leg == "detail" and not batch["counted"]:
                        batch["counted"] = True
                        st["alerts"] = st.get("alerts", 0) + 1
                        st["last_alert"] = when
                        increment(stats, "alerts")
                else:
                    increment(stats, "delivery_errors")
                    if "email" in channel:
                        increment(stats, "mail_errors")
                    warn |= batch["attempts"] == 1 or batch["attempts"] % 18 == 0
                if not batch["todo"]:
                    st["pending"].remove(batch)
                persist()
    return warn
