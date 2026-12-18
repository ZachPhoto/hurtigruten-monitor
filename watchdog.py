"""Read-only scheduling diagnostics, independent of ticket and notification clients."""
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


def assess(runs, now):
    items = [(r, kind(r)) for r in runs]
    checks = [(r, k) for r, k in items if k and k not in {"测试通知", "非查询任务", "未知触发"}]
    waiting = any(r.get("status") in WAITING and k for r, k in items)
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
        if steps and steps.get("Run monitor", {}).get("status") != "in_progress":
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
    last, label = max(history, key=lambda pair: pair[0]["updated_at"])
    gap = now - dt.datetime.fromisoformat(last["updated_at"])
    if gap < dt.timedelta():
        return 2, "时间异常，无法判断"
    if last.get("conclusion") == "cancelled":
        return 2, label + "已取消，请确认是否主动暂停"
    if last.get("conclusion") != "success":
        return 1, label + "未成功，未确认新的查询在运行"
    if gap >= dt.timedelta(minutes=15):
        suffix = "下一任务仍排队" if waiting else "未见接续"
        return 1, label + "已结束至少 15 分钟，" + suffix + "；请排除主动暂停或无活动任务"
    return 0, label + "刚结束，处于接续等待期" + ("；有任务排队" if waiting else "")


def _get(url):
    with urllib.request.urlopen(url, timeout=10) as response:
        return json.load(response)


def enrich(runs, fetch):
    # Bound metadata requests. Never follow URLs supplied by run data or read logs.
    budget = 4
    for run in runs:
        if not budget:
            break
        if run.get("head_branch") != "main" or run.get("status") in WAITING or "jobs" in run:
            continue
        if run.get("event") == "workflow_dispatch" or run.get("status") == "in_progress":
            ident = run.get("id")
            if type(ident) is not int or ident <= 0:
                continue
            budget -= 1
            run["jobs"] = fetch(API + f"runs/{ident}/jobs")["jobs"]
    return runs


def main():
    try:
        if sys.argv[1:] == ["--stdin"]:
            runs = json.load(sys.stdin)["workflow_runs"]
        else:
            runs = enrich(_get(URL)["workflow_runs"], _get)
        code, message = assess(runs, dt.datetime.now(dt.timezone.utc))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        code, message = 2, "无法读取或解析 GitHub 状态，不能判断是否停机"
    print(message)
    return code


if __name__ == "__main__":
    sys.exit(main())
