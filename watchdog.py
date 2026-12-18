"""Read-only scheduling diagnostics, independent of ticket and notification clients."""
import argparse
import datetime as dt
import json
import sys
import urllib.request

API = "https://api.github.com/repos/lukaphoto2024-alt/hurtigruten-monitor/actions/"
URL = API + "workflows/monitor.yml/runs?branch=main&per_page=30"
WAITING = {"queued", "pending", "waiting", "requested"}


def _steps(run):
    return {s["name"]: s for j in run.get("jobs", []) for s in j.get("steps", [])}


def kind(run):
    if run.get("head_branch") != "main":
        return None
    if run.get("event") == "schedule":
        return "定时查询"
    if run.get("event") != "workflow_dispatch":
        return None
    # The API often omits dispatch inputs. Restore state only runs in check mode.
    mode = (run.get("inputs") or {}).get("mode")
    restore = _steps(run).get("Restore state", {}).get("conclusion")
    if mode == "test-notify":
        return "测试通知"
    if mode not in (None, "", "check") or restore == "skipped":
        return "非查询任务"
    if mode != "check" and restore not in ("success", "failure"):
        return "未知触发"
    actor = run.get("triggering_actor") or run.get("actor") or {}
    if actor.get("login") == "github-actions[bot]":
        return "自动接力查询（推断）"
    return "手动查询" if actor.get("type") == "User" else "触发查询（来源未确认）"


def _is_check(label):
    return label not in (None, "测试通知", "非查询任务", "未知触发")


def coverage_gaps(runs, now):
    """Bounded observation only. Count intervals between actual worker steps, not queue times."""
    spans = []
    uncertain = []
    for run in runs:
        label = kind(run)
        if not label or run.get("status") in WAITING or label in {"测试通知", "非查询任务"}:
            continue
        step = _steps(run).get("Run monitor", {})
        if step.get("conclusion") == "skipped":
            continue
        if not _is_check(label) or not step.get("started_at"):
            # Missing step evidence can conceal a running worker. Do not bridge it.
            if not run.get("created_at"):
                return [], False
            left = dt.datetime.fromisoformat(run["created_at"])
            right = dt.datetime.fromisoformat(run["updated_at"]) if (
                run.get("status") == "completed" and run.get("updated_at")) else now
            uncertain.append((left, right))
            continue
        start = dt.datetime.fromisoformat(step["started_at"])
        if step.get("completed_at"):
            end = dt.datetime.fromisoformat(step["completed_at"])
        elif step.get("status") == "in_progress":
            end = now
        else:
            uncertain.append((start, now))
            continue
        if end < start or start > now:
            return [], False
        spans.append((start, end))
    end = None
    gaps = []
    for left, right in sorted(spans):
        if end is not None and left > end:
            if not any(a < left and b > end for a, b in uncertain):
                gaps.append((end, left))
        end = max(end, right) if end else right
    return gaps, bool(len(spans) >= 2 and not uncertain)


def history_text(runs, now):
    gaps, complete = coverage_gaps(runs, now)
    zone = dt.timezone(dt.timedelta(hours=8))
    lines = ["北京时间，已核实步骤间隔（不代表逐轮查询成功）"]
    for left, right in gaps:
        seconds = int((right - left).total_seconds())
        lines.append(f"{left.astimezone(zone):%m-%d %H:%M:%S} → "
                     f"{right.astimezone(zone):%m-%d %H:%M:%S}：{seconds // 60}分{seconds % 60}秒")
    if not complete:
        lines.append("步骤记录不足，未核实的区间不作结论")
    if any(right - left >= dt.timedelta(minutes=15) for left, right in gaps):
        lines.append("历史存在至少 15 分钟的接续空档；请核实是否主动暂停")
    return "\n".join(lines)


def assess(runs, now):
    items = [(r, kind(r)) for r in runs]
    checks = [(r, k) for r, k in items if _is_check(k)]
    waiting = any(r.get("status") in WAITING and (_is_check(k) or k == "未知触发") for r, k in items)
    for run, label in checks:
        if run["status"] != "in_progress":
            continue
        age = now - dt.datetime.fromisoformat(run["run_started_at"])
        steps = _steps(run)
        if age < dt.timedelta():
            return 2, "时间异常，无法判断"
        if age > dt.timedelta(minutes=140):
            return 1, label + "超过任务时限，请检查"
        if any(steps.get(step, {}).get("conclusion") == "failure"
               for step in ("Run monitor", "Restore state", "Relay next run")):
            return 1, label + "的监控、恢复或接力步骤失败"
        worker = steps.get("Run monitor", {})
        if worker.get("completed_at"):
            elapsed = now - dt.datetime.fromisoformat(worker["completed_at"])
            if elapsed >= dt.timedelta(minutes=15):
                return 1, label + "查询步骤已结束至少 15 分钟，任务仍在收尾"
        if steps and worker.get("status") != "in_progress":
            return 2, label + "正在准备或收尾，未确认查询中"
        return 0, label + "运行中；不代表本轮查询成功或邮件送达" + ("；另有排队任务" if waiting else "")
    if any(k == "未知触发" and r.get("status") == "in_progress" for r, k in items):
        return 2, "有未确认用途的手动触发，不能判断查询是否接续"
    history = [(r, k) for r, k in checks if r.get("status") == "completed"]
    if not history:
        if waiting:
            return 2, "任务排队中，未确认开始查询"
        if any(k in {"测试通知", "非查询任务"} for _, k in items):
            return 2, "只看到测试通知或非查询任务，不能证明监控正常"
        return 2, "没有足够的查询运行记录"
    def ended(pair):
        run, _ = pair
        completed = _steps(run).get("Run monitor", {}).get("completed_at")
        return dt.datetime.fromisoformat(completed or run["updated_at"])

    last, label = max(history, key=ended)
    gap = now - ended((last, label))
    if gap < dt.timedelta():
        return 2, "时间异常，无法判断"
    if last.get("conclusion") == "cancelled":
        return 2, label + "已取消，请确认是否主动暂停"
    if last.get("conclusion") != "success":
        steps = _steps(last)
        for name, cause in (("Restore state", "恢复状态"), ("Run monitor", "监控执行"),
                            ("Save state", "保存状态"), ("Relay next run", "接力启动")):
            if steps.get(name, {}).get("conclusion") in ("failure", "timed_out"):
                return 1, f"{label}的{cause}步骤失败，未确认新的查询在运行"
        return 1, label + "未成功，未确认新的查询在运行"
    if gap >= dt.timedelta(minutes=15):
        suffix = "下一任务仍排队" if waiting else "未见接续"
        return 1, label + "已结束至少 15 分钟，" + suffix + "；请排除主动暂停或无活动任务"
    return 0, label + "刚结束，处于接续等待期" + ("；有任务排队" if waiting else "")


def _get(url):
    with urllib.request.urlopen(url, timeout=10) as response:
        return json.load(response)


def enrich(runs, fetch, history=False):
    # Bound metadata requests. Never follow URLs supplied by run data or read logs.
    budget = 8 if history else 4
    for run in runs:
        if not budget:
            break
        if run.get("head_branch") != "main" or run.get("status") in WAITING or "jobs" in run:
            continue
        if history or run.get("event") == "workflow_dispatch" or run.get("status") == "in_progress":
            ident = run.get("id")
            if type(ident) is not int or ident <= 0:
                continue
            budget -= 1
            run["jobs"] = fetch(API + f"runs/{ident}/jobs")["jobs"]
    return runs


def main():
    parser = argparse.ArgumentParser(description="只读监控运行检查")
    parser.add_argument("--stdin", action="store_true", help="只分析传入的 GitHub 元数据，不联网")
    parser.add_argument("--history", action="store_true", help="另列已核实的历史接续间隔")
    args = parser.parse_args()
    try:
        if args.stdin:
            runs = json.load(sys.stdin)["workflow_runs"]
        else:
            runs = enrich(_get(URL)["workflow_runs"], _get, args.history)
        now = dt.datetime.now(dt.timezone.utc)
        code, message = assess(runs, now)
        if args.history:
            message += "\n" + history_text(runs, now)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        code, message = 2, "无法读取或解析 GitHub 状态，不能判断是否停机"
    print(message)
    return code


if __name__ == "__main__":
    sys.exit(main())
