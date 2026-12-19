"""Bounded, privacy-safe diagnostics for a single monitor process."""
import datetime as dt
from collections import Counter


class QueryFailure(RuntimeError):
    """Only a category from the allowlist can leave the query layer."""


REASONS = {"timeout": "超时", "rate": "限流", "response": "返回格式异常",
           "network": "连接异常", "http": "HTTP 异常", "other": "其他异常"}
SOURCES = {"hurtigruten": "Hurtigruten", "havila": "Havila"}


def category(exc):
    if isinstance(exc, QueryFailure) and str(exc) in REASONS:
        return str(exc)
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return "response"
    return "other"


def incident(stats, source, reason):
    if source not in SOURCES:
        return
    key = reason if reason in REASONS else "other"
    counts = stats.setdefault("source_faults", {}).setdefault(source, {})
    counts[key] = counts.get(key, 0) + 1


def fault_lines(stats):
    lines = []
    for source, name in SOURCES.items():
        counts = stats.get("source_faults", {}).get(source, {})
        parts = [f"{label} {counts[k]} 次" for k, label in REASONS.items()
                 if type(counts.get(k)) is int and counts[k] > 0]
        if parts:
            lines.append(f"{name}：" + "，".join(parts))
    return lines


def gap_notice(previous, now):
    last = dt.datetime.fromisoformat(previous).astimezone(now.tzinfo)
    seconds = int((now - last).total_seconds())
    return (f"北京时间 {last:%m-%d %H:%M:%S} 至 {now:%m-%d %H:%M:%S}，"
            f"两轮开始相隔 {seconds // 60} 分 {seconds % 60} 秒。"
            "此为检查间隔，不等于实际停机时长；期间余票情况未知。请核查接力和定时记录。")


class RunHealth:
    """No identifiers, free-text errors, HTTP payloads or itinerary fields in summaries."""

    def __init__(self):
        self.counts = Counter()
        self.stats = {}
        self.last = None
        self.idle = False
        self.active = False  # Only set after a verified check, never by config/crash handlers.

    def record(self, result):
        if result is None:
            self.idle = True
            return
        self.counts[result] += 1
        self.last = result

    def allow_final_retry(self, elapsed, scheduled, interval, limit):
        # A single isolated failure on the boundary should not force a ten-minute
        # relay backoff. Only use the next regular slot when there is headroom.
        return (self.last is False and self.counts[False] == 1 and self.counts[True] > 0
                and not self.stats.get("crash") and not self.stats.get("config")
                and not any(row.get("rate") for row in self.stats.get("source_faults", {}).values())
                and 0 < interval <= 300 and 0 < limit < scheduled <= limit + interval + 20
                and elapsed < scheduled <= 121 * 60)

    def finish(self, log, summary_path, fatal=False):
        success = not fatal and self.last is not False
        if fatal:
            status = "状态异常，已停止"
        elif not success:
            status = "结束时仍有未恢复的异常"
        elif self.counts[False]:
            status = "曾有异常，最后一轮已完整查询"
        elif self.idle:
            status = "无活动任务，正常结束"
        else:
            status = "查询完成"
        lines = [f"监控：{status}", f"完整轮次 {self.counts[True]}，异常轮次 {self.counts[False]}"]
        lines.extend(fault_lines(self.stats))
        for key, label in (("config", "配置未确认"), ("crash", "程序异常"), ("gaps", "长间隔")):
            if self.stats.get(key):
                lines.append(f"{label} {self.stats[key]} 次")
        log("[health] " + "；".join(lines))
        if summary_path:
            try:
                with open(summary_path, "a", encoding="utf-8") as stream:
                    stream.write("### 监控运行摘要\n\n" + "\n".join("- " + line for line in lines) + "\n")
            except OSError:
                log("[health] 摘要不可写，已保留日志统计")
        return success
