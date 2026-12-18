"""Pure policy and local file guards. No network, credentials or monitor imports."""
import base64
import datetime as dt
import json
import re
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def complete(operators, failed):
    return bool(operators) and set(operators).isdisjoint(failed)


def report_subject(failed, warning=False):
    if failed or warning:
        return "【日报】监控异常或结果不完整"
    return "【日报】余票监控运行正常"


def validate_ids(rows):
    if not isinstance(rows, list):
        raise ValueError("客户清单必须是数组")
    ids = set()
    for row in rows:
        value = row.get("id") if isinstance(row, dict) else None
        if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
            raise ValueError("客户编号缺失或包含空白")
        if value in ids:
            raise ValueError("客户编号重复，拒绝覆盖")
        ids.add(value)
    return ids


def next_id(rows):
    used = validate_ids(rows)
    n = max((int(k[1:]) for k in used if k.startswith("C") and k[1:].isdecimal()), default=0)
    return f"C{n + 1:03d}"


def roster(data):
    if isinstance(data, list):
        data = {"customers": data}
    if not isinstance(data, dict) or "customers" not in data:
        raise ValueError("名单结构无效")
    validate_ids(data["customers"])
    return data


def existing_roster(path, decrypt):
    # Order updates must start from a readable, valid encrypted roster, never a new list.
    blob = Path(path).read_text(encoding="utf-8").strip()
    if not blob:
        raise ValueError("原名单密文为空")
    return roster(json.loads(decrypt(blob)))


def editable(path):
    path = Path(path)
    if not path.exists():
        if path.with_suffix(".enc").exists():
            raise ValueError("已有密文但缺少完整明文清单，拒绝从空清单开始")
        return {"customers": []}
    return roster(json.loads(path.read_text(encoding="utf-8")))


def checked_payload(data):
    if not validate_ids(data["customers"]):
        raise ValueError("拒绝生成空客户密文；停用请用暂停")
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


def atomic_write(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def checked_state(raw, allow_new=False):
    if raw is None:
        if allow_new:
            return {"customers": {}}
        raise ValueError("未恢复提醒状态；禁止静默初始化")
    obj = json.loads(raw)
    if not isinstance(obj, dict) or not isinstance(obj.get("customers"), dict):
        raise ValueError("提醒状态无效")
    for record in obj["customers"].values():
        if not isinstance(record, dict) or not isinstance(record.get("seen"), dict):
            raise ValueError("提醒记录无效")
    return obj


class StateReader:
    """Allow an absent cache only at startup. Never reset mid-run or on invalid content."""

    def __init__(self):
        self.first = True

    def read(self, path, log):
        initial, self.first = self.first, False
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            if not initial:
                raise ValueError("运行中状态文件丢失") from None
            log("[state] 启动未找到缓存，可能是首次运行或记录已丢失，可能重复提醒")
            return checked_state(None, allow_new=True)
        return checked_state(raw)


# Private destination sealed to the repository's existing public key. Not an order.
# Keep the ciphertext in reviewed code, never load it from a customer record.
_OWNER_DESTINATION = "lDCvi3dxNmFRFZ/worpGDar715/+2hYE8JTxuzEuwg/fDtStERDnstBrqPvPMJFT0IEZ9cdFCJmwtH4NW77GF8fPWu4IhUJni8n79V4V/MWmIPrh"
_OWNER_CONTEXT = b"owner-alert-only/v1\x00"


def alert_channels(private_key):
    """Only the pinned encrypted recipient; failure must not select another destination."""
    from nacl.public import SealedBox

    try:
        raw = SealedBox(private_key()).decrypt(base64.b64decode(_OWNER_DESTINATION, validate=True))
        if not raw.startswith(_OWNER_CONTEXT):
            return {}
        return owner_channels(raw[len(_OWNER_CONTEXT):].decode("ascii"))
    except Exception:
        # No exception text: addresses, key material and payloads must not enter logs.
        return {}


def owner_channels(sender):
    """Never take a recipient from an order, a notification list, or a fallback channel."""
    if not isinstance(sender, str) or len(sender) > 254:
        return {}
    local, _, domain = sender.partition("@")
    if (not re.fullmatch(r"[a-zA-Z0-9_+.-]{1,64}", local)
            or local.startswith(".") or local.endswith(".") or ".." in local):
        return {}
    label = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    if not re.fullmatch(rf"{label}(?:\.{label})+", domain):
        return {}
    return {"email": [sender]}


def record_round(state, now, interval_minutes):
    """Report a gap once when the next active round starts, not as an in-outage alarm."""
    previous = state.get("last_active_round")
    state["last_active_round"] = now.isoformat(timespec="seconds")
    if not previous:
        return False
    elapsed = (now - dt.datetime.fromisoformat(previous)).total_seconds()
    return elapsed >= max(15, 3 * interval_minutes) * 60


def operational_message(who, title):
    """Map legacy automatic alarms to private notices, never forwarding a customer body."""
    if who != "admin":
        return None
    if title.startswith("【监控异常】"):
        return title, "检查未正常完成，请查看运行记录。未确认的结果不代表无票。"
    if title.startswith("【监控恢复】"):
        return title, "此前异常的查询已恢复。"
    if title.startswith("【发送失败】"):
        return "【发送失败】有余票提醒未能送达", "请核查发信服务。下一轮将重新检查。"
    return None
