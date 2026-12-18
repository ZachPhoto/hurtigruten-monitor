"""Read-only external check of scheduled run coverage. No email, customer files or secrets."""
import datetime as dt
import json
import sys
import urllib.request

URL = ("https://api.github.com/repos/lukaphoto2024-alt/hurtigruten-monitor/"
       "actions/workflows/monitor.yml/runs?branch=main&per_page=30")


def assess(runs, now):
    scheduled = [r for r in runs if r["event"] == "schedule" and r["head_branch"] == "main"]
    if not scheduled:
        return 2, "未见定时运行记录，无法判断调度状态"
    # A queued run or a manual test must not conceal a stalled worker.
    overdue = False
    for run in scheduled:
        if run["status"] == "in_progress":
            started = dt.datetime.fromisoformat(run["run_started_at"])
            if dt.timedelta() <= now - started <= dt.timedelta(minutes=140):
                return 0, "定时任务运行中；不代表查询成功"
            overdue = True
    if overdue:
        return 1, "定时任务运行时间异常，请检查"
    if any(r["event"] == "workflow_dispatch" and r["head_branch"] == "main"
           and r["status"] == "in_progress" for r in runs):
        return 2, "仅看到手动任务运行，不能证明定时监控是否正常"
    completed = [r for r in scheduled if r["status"] == "completed"]
    if not completed:
        return 2, "没有可确认的近期运行或结束时间"
    last = max(completed, key=lambda r: r["updated_at"])
    if last["conclusion"] != "success":
        return 1, "上次定时任务未成功，且未见新的运行中任务"
    gap = now - dt.datetime.fromisoformat(last["updated_at"])
    if gap < dt.timedelta():
        return 2, "时间异常，无法判断"
    if gap >= dt.timedelta(minutes=15):
        return 1, "定时任务已结束至少 15 分钟，未见接续；请检查是否主动暂停或无活动任务"
    return 0, "上次运行刚结束，处于接续等待期"


def main():
    try:
        if sys.argv[1:] == ["--stdin"]:
            runs = json.load(sys.stdin)["workflow_runs"]
        else:
            with urllib.request.urlopen(URL, timeout=10) as response:
                runs = json.load(response)["workflow_runs"]
        code, message = assess(runs, dt.datetime.now(dt.timezone.utc))
    except (OSError, ValueError, KeyError, TypeError):
        code, message = 2, "无法读取或解析 GitHub 状态，不能判断是否停机"
    print(message)
    return code


if __name__ == "__main__":
    sys.exit(main())
