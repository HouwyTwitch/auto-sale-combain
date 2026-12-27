"""
Зашифрованное хранилище на SQLite.

Схема ключей:
  * случайный ключ данных (DEK, 256 бит) шифрует аккаунты и сессии (AES-256-GCM);
  * DEK хранится зашифрованным ключом из мастер-пароля (scrypt);
  * при включённом автоматическом запуске рядом лежит вторая копия DEK,
    защищённая Windows DPAPI (расшифрует только тот же пользователь Windows)
    или, в Linux, ключом из файла с доступом только для пользователя программы.

Мастер-пароль нигде не сохраняется и не восстанавливается.
"""

from __future__ import annotations

import errno
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from . import winapi

MIN_PASSWORD = 8
_SCRYPT = {"n": 2**17, "r": 8, "p": 1}

DEFAULT_SETTINGS: dict[str, Any] = {
    "port": 8787,
    "session_hours": 12,
    "log_level": "INFO",
    # Начальное значение задаёт установщик (служба Ubuntu), дальше — настройки панели.
    "lan": os.environ.get("COMBAIN_LAN") == "1",
}

# Сделка завершена — её состояние больше не отслеживается.
FINAL_DEAL_STATUSES = ("accepted", "failed")


class WrongPassword(Exception):
    pass


class VaultLocked(Exception):
    pass


def _seal(key: bytes, data: bytes, aad: str) -> bytes:
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, data, aad.encode())


def _open(key: bytes, blob: bytes, aad: str) -> bytes:
    return AESGCM(key).decrypt(blob[:12], blob[12:], aad.encode())


def derive_key(password: str, salt: bytes) -> bytes:
    """Медленная операция (~0,3 с) — вызывать вне event loop."""
    return Scrypt(salt=salt, length=32, **_SCRYPT).derive(password.encode("utf-8"))


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._dek: bytes | None = None
        self._db = sqlite3.connect(path, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute("PRAGMA secure_delete=ON")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS accounts (
                id TEXT PRIMARY KEY, created REAL NOT NULL, payload BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS state (
                account_id TEXT NOT NULL, key TEXT NOT NULL, payload BLOB NOT NULL,
                PRIMARY KEY (account_id, key)
            );
            CREATE TABLE IF NOT EXISTS deals (
                account_id TEXT NOT NULL, market TEXT NOT NULL, ext_id TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '', price REAL, offer_id TEXT,
                status TEXT NOT NULL, error TEXT,
                created REAL NOT NULL, updated REAL NOT NULL,
                PRIMARY KEY (account_id, market, ext_id)
            );
            CREATE INDEX IF NOT EXISTS deals_updated ON deals (updated DESC);
            -- имя ключа в версии 1.0.0
            UPDATE meta SET key='dek_auto' WHERE key='dek_dpapi';
            """
        )

    def close(self) -> None:
        self._dek = None
        self._db.close()

    # ── meta ──────────────────────────────────────────────────────────────────

    def _meta(self, key: str) -> bytes | None:
        row = self._db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return bytes(row["value"]) if row else None

    def _set_meta(self, key: str, value: bytes | None) -> None:
        if value is None:
            self._db.execute("DELETE FROM meta WHERE key=?", (key,))
        else:
            self._db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    # ── ключи ─────────────────────────────────────────────────────────────────

    @property
    def initialized(self) -> bool:
        return self._meta("dek") is not None

    @property
    def locked(self) -> bool:
        return self._dek is None

    @property
    def auto_unlock(self) -> bool:
        return self._meta("dek_auto") is not None

    @property
    def salt(self) -> bytes:
        return self._meta("salt") or b""

    def initialize(self, kek: bytes, salt: bytes) -> None:
        if self.initialized:
            raise RuntimeError("Хранилище уже создано")
        self._dek = os.urandom(32)
        self._write_wrapped(kek, salt)

    def _write_wrapped(self, kek: bytes, salt: bytes) -> None:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            self._set_meta("salt", salt)
            self._set_meta("dek", _seal(kek, self._key(), "dek"))
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def unlock(self, kek: bytes) -> None:
        """Проверить пароль и открыть хранилище."""
        try:
            self._dek = _open(kek, self._meta("dek") or b"", "dek")
        except (InvalidTag, ValueError):
            raise WrongPassword from None

    @property
    def _unlock_file(self) -> Path:
        return self.path.with_name("unlock.key")

    def try_auto_unlock(self) -> bool:
        blob = self._meta("dek_auto")
        if not blob:
            return False
        if winapi.IS_WINDOWS:
            dek = winapi.unprotect(blob)
        else:
            try:
                dek = _open(self._unlock_file.read_bytes(), blob, "dek_auto")
            except (InvalidTag, ValueError):
                raise OSError(errno.EINVAL, "файл unlock.key не подходит к этой базе") from None
        if len(dek) != 32:
            return False
        self._dek = dek
        return True

    def set_auto_unlock(self, enabled: bool) -> None:
        """
        Разрешить запуск без пароля.

        В Windows ключ защищает DPAPI. В Linux её аналога для служб нет: ключ
        лежит в отдельном файле, который может прочитать только пользователь
        программы. База без этого файла по-прежнему не расшифровывается.
        """
        blob = None
        if enabled and winapi.IS_WINDOWS:
            blob = winapi.protect(self._key())
        elif enabled:
            key = os.urandom(32)
            blob = _seal(key, self._key(), "dek_auto")
            self._unlock_file.unlink(missing_ok=True)
            fd = os.open(self._unlock_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(key)
        self._set_meta("dek_auto", blob)
        if not enabled:
            self._unlock_file.unlink(missing_ok=True)

    def change_password(self, old_kek: bytes, new_kek: bytes, new_salt: bytes) -> None:
        self.unlock(old_kek)
        self._write_wrapped(new_kek, new_salt)

    def _key(self) -> bytes:
        if self._dek is None:
            raise VaultLocked
        return self._dek

    # ── настройки ─────────────────────────────────────────────────────────────

    def settings(self) -> dict[str, Any]:
        raw = self._meta("settings")
        return {**DEFAULT_SETTINGS, **(json.loads(raw) if raw else {})}

    def save_settings(self, values: dict[str, Any]) -> None:
        self._set_meta("settings", json.dumps({**self.settings(), **values}).encode())

    # ── аккаунты ──────────────────────────────────────────────────────────────

    def accounts(self) -> list[dict]:
        rows = self._db.execute("SELECT id, payload FROM accounts ORDER BY created, id").fetchall()
        return [json.loads(_open(self._key(), bytes(r["payload"]), f"account:{r['id']}")) for r in rows]

    def save_account(self, account: dict) -> None:
        blob = _seal(
            self._key(), json.dumps(account, ensure_ascii=False).encode(), f"account:{account['id']}"
        )
        self._db.execute(
            "INSERT INTO accounts VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
            (account["id"], time.time(), blob),
        )

    def delete_account(self, account_id: str) -> None:
        for table, col in (("accounts", "id"), ("state", "account_id"), ("deals", "account_id")):
            self._db.execute(f"DELETE FROM {table} WHERE {col}=?", (account_id,))

    # ── сессии и служебное состояние ботов ────────────────────────────────────

    def load_state(self, account_id: str, key: str, default: Any = None) -> Any:
        row = self._db.execute(
            "SELECT payload FROM state WHERE account_id=? AND key=?", (account_id, key)
        ).fetchone()
        if not row:
            return default
        return json.loads(_open(self._key(), bytes(row["payload"]), f"state:{account_id}:{key}"))

    def save_state(self, account_id: str, key: str, value: Any) -> None:
        if value is None:
            self._db.execute("DELETE FROM state WHERE account_id=? AND key=?", (account_id, key))
            return
        blob = _seal(self._key(), json.dumps(value).encode(), f"state:{account_id}:{key}")
        self._db.execute("INSERT OR REPLACE INTO state VALUES (?, ?, ?)", (account_id, key, blob))

    # ── сделки ────────────────────────────────────────────────────────────────

    def record_deal(
        self, account_id: str, market: str, ext_id: str, status: str, *,
        title: str | None = None, price: float | None = None,
        offer_id: str | None = None, error: str | None = None,
    ) -> None:
        now = time.time()
        self._db.execute(
            """
            INSERT INTO deals (account_id, market, ext_id, title, price, offer_id, status, error, created, updated)
            VALUES (:a, :m, :e, COALESCE(:title, ''), :price, :offer, :status, :error, :now, :now)
            ON CONFLICT (account_id, market, ext_id) DO UPDATE SET
                title = COALESCE(:title, title), price = COALESCE(:price, price),
                offer_id = COALESCE(:offer, offer_id), status = :status, error = :error, updated = :now
            -- «new» только регистрирует сделку и не откатывает более позднее состояние
            WHERE :status != 'new'
              AND (status != :status OR error IS NOT :error OR offer_id IS NOT COALESCE(:offer, offer_id))
            """,
            {
                "a": account_id, "m": market, "e": str(ext_id), "title": title, "price": price,
                "offer": str(offer_id) if offer_id else None, "status": status,
                "error": error[:500] if error else None, "now": now,
            },
        )

    def open_deals(self, account_id: str, max_age: float = 15 * 86400) -> list[dict]:
        """Незавершённые сделки, по которым уже есть обмен Steam."""
        marks = ",".join("?" * len(FINAL_DEAL_STATUSES))
        return [
            dict(r) for r in self._db.execute(
                f"SELECT * FROM deals WHERE account_id=? AND offer_id IS NOT NULL "
                f"AND status NOT IN ({marks}) AND created > ?",
                (account_id, *FINAL_DEAL_STATUSES, time.time() - max_age),
            )
        ]

    def deals(
        self, *, account_id: str = "", market: str = "", status: str = "",
        search: str = "", limit: int = 50, offset: int = 0,
    ) -> tuple[list[dict], int]:
        where, args = ["1=1"], []
        for col, val in (("account_id", account_id), ("market", market), ("status", status)):
            if val:
                where.append(f"{col}=?")
                args.append(val)
        if search:
            where.append("(instr(title, ?) OR ext_id=? OR offer_id=?)")
            args += [search, search, search]
        cond = " AND ".join(where)
        total = self._db.execute(f"SELECT COUNT(*) FROM deals WHERE {cond}", args).fetchone()[0]
        rows = self._db.execute(
            f"SELECT * FROM deals WHERE {cond} ORDER BY created DESC LIMIT ? OFFSET ?",
            (*args, limit, offset),
        ).fetchall()
        return [dict(r) for r in rows], total

    def deal_stats(self, since: float) -> dict[str, int]:
        """Счётчики для обзора: за период и текущие незавершённые."""
        row = self._db.execute(
            """
            SELECT
              COALESCE(SUM(created >= :s), 0) AS created,
              COALESCE(SUM(status = 'accepted' AND updated >= :s), 0) AS accepted,
              COALESCE(SUM(status IN ('new','sent','confirmed')), 0) AS waiting,
              COALESCE(SUM(status IN ('error','failed') AND updated >= :s), 0) AS problems
            FROM deals
            """,
            {"s": since},
        ).fetchone()
        return dict(row)

    # ── резервная копия ───────────────────────────────────────────────────────

    def backup(self) -> bytes:
        """Согласованная копия базы. Секреты в ней остаются зашифрованными."""
        fd, name = tempfile.mkstemp(suffix=".db", dir=self.path.parent)
        os.close(fd)
        try:
            dst = sqlite3.connect(name)
            try:
                self._db.backup(dst)
                # Копия ключа для этого ПК на другом компьютере бесполезна.
                dst.execute("DELETE FROM meta WHERE key='dek_auto'")
                dst.commit()
                dst.execute("PRAGMA journal_mode=DELETE")
            finally:
                dst.close()
            return Path(name).read_bytes()
        finally:
            os.unlink(name)
