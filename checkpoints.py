"""Authenticated state files and optional single-host durable checkpoints."""
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from nacl.exceptions import CryptoError
from nacl.secret import SecretBox

from safety import atomic_write, checked_state


MAGIC = b"monitor-state-v1\x00"


class Checkpoints:
    def __init__(self, key_material, database=None):
        key = hashlib.blake2b(MAGIC, key=key_material, digest_size=SecretBox.KEY_SIZE).digest()
        self.box = SecretBox(key)
        self.database = Path(database) if database else None
        self.version = None
        self.loaded = False
        self.first = True

    def decode(self, payload):
        if not payload.startswith(MAGIC):
            raise ValueError("提醒记录格式错误")
        try:
            return checked_state(self.box.decrypt(payload[len(MAGIC):]))
        except CryptoError:
            raise ValueError("提醒记录认证失败，不重置") from None

    def read(self, path, log):
        self.loaded = False
        state = self._read(path, log)
        self.loaded = True
        return state

    def _read(self, path, log):
        first, self.first = self.first, False
        if self.database:
            # A missing mount must not silently create a new empty database.
            if not self.database.parent.is_dir():
                raise ValueError("持久目录不可用")
            if self.database.resolve() == path.resolve():
                raise ValueError("状态文件和持久库不能共用路径")
            if self.database.exists():
                with closing(sqlite3.connect(self.database)) as conn:
                    row = conn.execute("SELECT version, payload FROM snapshot WHERE id=1").fetchone()
                if not row:
                    raise ValueError("缺少持久记录")
                version, payload = row
                if self.version is not None and version != self.version:
                    raise ValueError("已有其他任务更改记录")
                state = self.decode(payload)
                self.version = version
                return state
            if not first:
                raise ValueError("持久记录丢失")
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            if not first or self.database:
                raise ValueError("未恢复已有记录，禁止初始化持久库") from None
            log("[state] 启动时无缓存，首次运行或缓存已过期，提醒可能重复")
            return checked_state(None, allow_new=True)
        if raw.startswith(MAGIC):
            state = self.decode(raw)
            if self.database:
                self._save(path, state)
            return state
        # Only accept legacy JSON on initial load; migrate before processing events.
        if not first:
            raise ValueError("运行期间不接受明文回退")
        state = checked_state(raw)
        self._save(path, state)
        return state

    def save(self, path, state):
        if not self.loaded:
            raise ValueError("仅允许在成功读取后写入")
        self._save(path, state)

    def _save(self, path, state):
        raw = json.dumps(state, ensure_ascii=False).encode("utf-8")
        checked_state(raw)
        payload = MAGIC + bytes(self.box.encrypt(raw))
        if self.database:
            if self.version is not None and not self.database.exists():
                raise ValueError("持久记录丢失")
            with closing(sqlite3.connect(self.database)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                if self.version is None:
                    conn.execute("CREATE TABLE snapshot (id INTEGER PRIMARY KEY, version INTEGER, payload BLOB)")
                    conn.execute("INSERT INTO snapshot VALUES (1, 1, ?)", (payload,))
                else:
                    cursor = conn.execute("UPDATE snapshot SET version=version+1, payload=? "
                                          "WHERE id=1 AND version=?", (payload, self.version))
                    if cursor.rowcount != 1:
                        raise ValueError("拒绝旧任务覆盖新记录")
            self.version = (self.version or 0) + 1
        atomic_write(path, payload)
