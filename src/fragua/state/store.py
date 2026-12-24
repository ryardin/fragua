"""Registro local del trabajo: quién trabaja cada issue, en qué estado está y qué eventos ya vio.

Vive en SQLite, en la carpeta de estado del usuario. Cada operación es una transacción
`BEGIN IMMEDIATE`, así dos procesos que comparten el archivo no se pisan.

- **Lease:** un solo dueño por issue, con vencimiento. El dueño lo renueva mientras trabaja.
- **Fencing token:** cada adquisición recibe un número mayor que todos los anteriores de ese
  issue. Una corrida con un número viejo ya no puede escribir, aunque crea que sigue siendo dueña.
- **Versión:** cada cambio de estado indica qué versión leyó; si otro escribió antes, falla.
- **Checkpoint:** por dónde iba el trabajo de un issue, para retomarlo si Fragua se detiene. Si
  quedó viejo se archiva; se borra cuando el issue se cierra o pasa el plazo.
"""

import json
import sqlite3
from collections.abc import Callable, Generator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

from pydantic import JsonValue

from fragua.errors import FraguaError
from fragua.obs.trace import RunContext

SCHEMA_VERSION: Final = 3
_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS leases (
    repo TEXT NOT NULL,
    issue INTEGER NOT NULL,
    owner TEXT NOT NULL,
    token INTEGER NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (repo, issue)
);
CREATE TABLE IF NOT EXISTS fencing (
    repo TEXT NOT NULL,
    issue INTEGER NOT NULL,
    last_token INTEGER NOT NULL,
    PRIMARY KEY (repo, issue)
);
CREATE TABLE IF NOT EXISTS items (
    repo TEXT NOT NULL,
    issue INTEGER NOT NULL,
    state TEXT NOT NULL,
    version INTEGER NOT NULL,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (repo, issue)
);
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS checkpoints (
    repo TEXT NOT NULL,
    issue INTEGER NOT NULL,
    data TEXT NOT NULL,
    saved_at TEXT NOT NULL,
    PRIMARY KEY (repo, issue)
);
CREATE TABLE IF NOT EXISTS archived (
    repo TEXT NOT NULL,
    issue INTEGER NOT NULL,
    data TEXT NOT NULL,
    saved_at TEXT NOT NULL,
    archived_at TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (repo, issue, archived_at)
);
"""


class LeaseLost(FraguaError):
    """La corrida ya no es dueña del issue: venció su lease o lo tomó otra."""


class StaleFencingToken(LeaseLost):
    def __init__(self, key: "Key", token: int, newest: int) -> None:
        self.key, self.token, self.newest = key, token, newest
        super().__init__(
            f"{key.repo}#{key.issue}: otra corrida lo tomó (token {newest}; el de esta es {token})"
        )


class VersionConflict(FraguaError):
    pass


@dataclass(frozen=True)
class Key:
    repo: str
    issue: int

    @classmethod
    def of(cls, repo: str, issue: int) -> "Key":
        # GitHub no distingue mayúsculas en owner/repo.
        return cls(repo.lower(), issue)


@dataclass(frozen=True)
class Lease:
    key: Key
    owner: str
    token: int
    expires_at: datetime


@dataclass(frozen=True)
class Item:
    key: Key
    state: str
    version: int
    data: Mapping[str, JsonValue]
    updated_at: datetime


@dataclass(frozen=True)
class Checkpoint:
    key: Key
    data: Mapping[str, JsonValue]
    saved_at: datetime


@dataclass(frozen=True)
class Archived:
    key: Key
    data: Mapping[str, JsonValue]
    saved_at: datetime
    archived_at: datetime
    reason: str


UNFINISHED: Final = ("in-progress", "paused")
"""Estados de un issue que una corrida empezó y no terminó."""


@dataclass(frozen=True)
class WorkState:
    path: Path

    def __post_init__(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction() as db:
            found = db.execute("PRAGMA user_version").fetchone()[0]
            if found > SCHEMA_VERSION:
                raise FraguaError(
                    f"{self.path} es de una versión más nueva de Fragua. Actualizá Fragua"
                )
            # `executescript` cerraría la transacción: cada tabla se crea por separado.
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @contextmanager
    def _transaction(self) -> Generator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=30, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")

    # Leases

    def acquire(self, key: Key, owner: str, ttl: timedelta, now: datetime) -> Lease | None:
        """Toma el issue si nadie lo tiene, o si el lease anterior venció. Si no, None."""
        with self._transaction() as db:
            current = db.execute(
                "SELECT expires_at FROM leases WHERE repo = ? AND issue = ?",
                (key.repo, key.issue),
            ).fetchone()
            if current is not None and datetime.fromisoformat(current[0]) > now:
                return None
            row = db.execute(
                "SELECT last_token FROM fencing WHERE repo = ? AND issue = ?",
                (key.repo, key.issue),
            ).fetchone()
            token = (row[0] if row else 0) + 1
            db.execute(
                "INSERT INTO fencing VALUES (?, ?, ?) ON CONFLICT (repo, issue) "
                "DO UPDATE SET last_token = excluded.last_token",
                (key.repo, key.issue, token),
            )
            lease = Lease(key, owner, token, now + ttl)
            db.execute(
                "INSERT OR REPLACE INTO leases VALUES (?, ?, ?, ?, ?)",
                (key.repo, key.issue, owner, token, lease.expires_at.isoformat()),
            )
            return lease

    def renew(self, lease: Lease, ttl: timedelta, now: datetime) -> Lease:
        with self._transaction() as db:
            self._check(db, lease, now)
            renewed = Lease(lease.key, lease.owner, lease.token, now + ttl)
            db.execute(
                "UPDATE leases SET expires_at = ? WHERE repo = ? AND issue = ?",
                (renewed.expires_at.isoformat(), lease.key.repo, lease.key.issue),
            )
            return renewed

    def release(self, lease: Lease) -> None:
        """Libera el issue. Si ya lo tomó otra corrida, no toca su lease."""
        with self._transaction() as db:
            db.execute(
                "DELETE FROM leases WHERE repo = ? AND issue = ? AND token = ?",
                (lease.key.repo, lease.key.issue, lease.token),
            )

    def alive(self, now: datetime) -> frozenset[str]:
        """Las corridas que tienen un lease vigente."""
        with self._transaction() as db:
            rows = db.execute("SELECT owner, expires_at FROM leases").fetchall()
        return frozenset(owner for owner, expires in rows if datetime.fromisoformat(expires) > now)

    def check(self, lease: Lease, now: datetime) -> None:
        """Falla si la corrida ya no puede escribir sobre el issue."""
        with self._transaction() as db:
            self._check(db, lease, now)

    def _check(self, db: sqlite3.Connection, lease: Lease, now: datetime) -> None:
        key = lease.key
        newest = db.execute(
            "SELECT last_token FROM fencing WHERE repo = ? AND issue = ?", (key.repo, key.issue)
        ).fetchone()
        if newest is not None and newest[0] > lease.token:
            raise StaleFencingToken(key, lease.token, newest[0])
        current = db.execute(
            "SELECT token, expires_at FROM leases WHERE repo = ? AND issue = ?",
            (key.repo, key.issue),
        ).fetchone()
        if current is None or current[0] != lease.token:
            raise LeaseLost(f"{key.repo}#{key.issue}: la corrida ya no tiene el lease")
        if datetime.fromisoformat(current[1]) <= now:
            raise LeaseLost(f"{key.repo}#{key.issue}: el lease venció sin renovarse")

    # Estado de cada issue

    def item(self, key: Key) -> Item | None:
        with self._transaction() as db:
            row = db.execute(
                "SELECT state, version, data, updated_at FROM items WHERE repo = ? AND issue = ?",
                (key.repo, key.issue),
            ).fetchone()
        if row is None:
            return None
        return Item(key, row[0], row[1], json.loads(row[2]), datetime.fromisoformat(row[3]))

    def save(
        self,
        lease: Lease,
        state: str,
        data: Mapping[str, JsonValue],
        expected_version: int,
        now: datetime,
    ) -> Item:
        """Guarda el estado si la versión es la que se leyó (0: el issue no tenía estado)."""
        key = lease.key
        encoded = json.dumps(data, sort_keys=True)
        with self._transaction() as db:
            self._check(db, lease, now)
            if expected_version == 0:
                changed = db.execute(
                    "INSERT OR IGNORE INTO items VALUES (?, ?, ?, 1, ?, ?)",
                    (key.repo, key.issue, state, encoded, now.isoformat()),
                ).rowcount
            else:
                changed = db.execute(
                    "UPDATE items SET state = ?, version = version + 1, data = ?, updated_at = ? "
                    "WHERE repo = ? AND issue = ? AND version = ?",
                    (state, encoded, now.isoformat(), key.repo, key.issue, expected_version),
                ).rowcount
            if changed != 1:
                raise VersionConflict(
                    f"{key.repo}#{key.issue}: el estado cambió desde que se leyó "
                    f"(versión {expected_version})"
                )
        return Item(key, state, expected_version + 1, data, now)

    def unfinished(self, now: datetime) -> list[Item]:
        """Issues que quedaron a medias y nadie trabaja: el más viejo primero."""
        with self._transaction() as db:
            rows = db.execute(
                "SELECT items.repo, items.issue, state, version, data, updated_at, expires_at "
                "FROM items LEFT JOIN leases "
                "ON leases.repo = items.repo AND leases.issue = items.issue "
                "WHERE state IN (?, ?) ORDER BY updated_at, items.repo, items.issue",
                UNFINISHED,
            ).fetchall()
        return [
            Item(
                Key(repo, issue), state, version, json.loads(data), datetime.fromisoformat(updated)
            )
            for repo, issue, state, version, data, updated, expires in rows
            if expires is None or datetime.fromisoformat(expires) <= now
        ]

    def waiting(self, state: str, now: datetime) -> list[Item]:
        """Issues en un estado que nadie está trabajando ahora: el más viejo primero."""
        with self._transaction() as db:
            rows = db.execute(
                "SELECT items.repo, items.issue, state, version, data, updated_at, expires_at "
                "FROM items LEFT JOIN leases "
                "ON leases.repo = items.repo AND leases.issue = items.issue "
                "WHERE state = ? ORDER BY updated_at, items.repo, items.issue",
                (state,),
            ).fetchall()
        return [
            Item(
                Key(repo, issue), state, version, json.loads(data), datetime.fromisoformat(updated)
            )
            for repo, issue, state, version, data, updated, expires in rows
            if expires is None or datetime.fromisoformat(expires) <= now
        ]

    # Checkpoints

    def keep(self, lease: Lease, data: Mapping[str, JsonValue], now: datetime) -> None:
        """Guarda por dónde va el trabajo del issue, en lugar del checkpoint anterior."""
        key = lease.key
        with self._transaction() as db:
            self._check(db, lease, now)
            db.execute(
                "INSERT OR REPLACE INTO checkpoints VALUES (?, ?, ?, ?)",
                (key.repo, key.issue, json.dumps(data, sort_keys=True), now.isoformat()),
            )

    def checkpoint(self, key: Key) -> Checkpoint | None:
        with self._transaction() as db:
            row = db.execute(
                "SELECT data, saved_at FROM checkpoints WHERE repo = ? AND issue = ?",
                (key.repo, key.issue),
            ).fetchone()
        if row is None:
            return None
        return Checkpoint(key, json.loads(row[0]), datetime.fromisoformat(row[1]))

    def checkpoints(self) -> list[Checkpoint]:
        """Los checkpoints con algo guardado."""
        with self._transaction() as db:
            rows = db.execute(
                "SELECT repo, issue, data, saved_at FROM checkpoints WHERE data != '{}' "
                "ORDER BY repo, issue"
            ).fetchall()
        return [
            Checkpoint(Key(repo, issue), json.loads(data), datetime.fromisoformat(saved))
            for repo, issue, data, saved in rows
        ]

    def archive(self, lease: Lease, reason: str, now: datetime) -> Archived | None:
        """Aparta el checkpoint del issue: ya no se retoma, pero queda a la vista un tiempo."""
        key = lease.key
        with self._transaction() as db:
            self._check(db, lease, now)
            row = db.execute(
                "SELECT data, saved_at FROM checkpoints WHERE repo = ? AND issue = ?",
                (key.repo, key.issue),
            ).fetchone()
            if row is None or row[0] == "{}":
                return None
            db.execute(
                "INSERT OR REPLACE INTO archived VALUES (?, ?, ?, ?, ?, ?)",
                (key.repo, key.issue, row[0], row[1], now.isoformat(), reason),
            )
            db.execute(
                "DELETE FROM checkpoints WHERE repo = ? AND issue = ?", (key.repo, key.issue)
            )
        return Archived(key, json.loads(row[0]), datetime.fromisoformat(row[1]), now, reason)

    def archived(self, since: datetime) -> list[Archived]:
        """Los checkpoints archivados desde `since`, el más viejo primero."""
        with self._transaction() as db:
            rows = db.execute(
                "SELECT repo, issue, data, saved_at, archived_at, reason FROM archived "
                "ORDER BY archived_at, repo, issue"
            ).fetchall()
        found = [
            Archived(
                Key(repo, issue),
                json.loads(data),
                datetime.fromisoformat(saved),
                datetime.fromisoformat(at),
                reason,
            )
            for repo, issue, data, saved, at, reason in rows
        ]
        return [entry for entry in found if entry.archived_at >= since]

    def forget(self, key: Key, now: datetime, lease: Lease | None = None) -> bool:
        """Borra el checkpoint de un issue que ya no se va a retomar.

        Sin `lease`, solo si nadie trabaja el issue; con él, solo si la corrida sigue siendo dueña.
        """
        with self._transaction() as db:
            if lease is not None:
                self._check(db, lease, now)
            elif self._held(db, key, now):
                return False
            return (
                db.execute(
                    "DELETE FROM checkpoints WHERE repo = ? AND issue = ?", (key.repo, key.issue)
                ).rowcount
                == 1
            )

    def purge(self, now: datetime, days: timedelta, archived_days: timedelta) -> int:
        """Borra los checkpoints viejos y los archivados más viejos todavía.

        No toca los de issues a medias: esos se archivan al retomarlos, con un aviso en el issue.
        """
        removed = 0
        with self._transaction() as db:
            rows = db.execute(
                "SELECT checkpoints.repo, checkpoints.issue, saved_at, state FROM checkpoints "
                "LEFT JOIN items "
                "ON items.repo = checkpoints.repo AND items.issue = checkpoints.issue"
            ).fetchall()
            for repo, issue, saved, state in rows:
                key = Key(repo, issue)
                if datetime.fromisoformat(saved) > now - days or state in UNFINISHED:
                    continue
                if self._held(db, key, now):
                    continue
                db.execute("DELETE FROM checkpoints WHERE repo = ? AND issue = ?", (repo, issue))
                removed += 1
            old = db.execute("SELECT repo, issue, archived_at FROM archived").fetchall()
            for repo, issue, at in old:
                if datetime.fromisoformat(at) <= now - archived_days:
                    db.execute(
                        "DELETE FROM archived WHERE repo = ? AND issue = ? AND archived_at = ?",
                        (repo, issue, at),
                    )
                    removed += 1
        return removed

    def _held(self, db: sqlite3.Connection, key: Key, now: datetime) -> bool:
        row = db.execute(
            "SELECT expires_at FROM leases WHERE repo = ? AND issue = ?", (key.repo, key.issue)
        ).fetchone()
        return row is not None and datetime.fromisoformat(row[0]) > now

    # Eventos de GitHub

    def first_time(self, event_id: str, now: datetime) -> bool:
        """Registra el evento y dice si es la primera vez que se ve."""
        with self._transaction() as db:
            return (
                db.execute(
                    "INSERT OR IGNORE INTO events VALUES (?, ?)", (event_id, now.isoformat())
                ).rowcount
                == 1
            )

    def seen(self, event_id: str) -> bool:
        with self._transaction() as db:
            return (
                db.execute("SELECT 1 FROM events WHERE id = ?", (event_id,)).fetchone() is not None
            )


def fenced[T](
    state: WorkState, lease: Lease, run: RunContext, now: datetime, action: Callable[[], T]
) -> T:
    """Ejecuta una escritura externa solo si la corrida sigue siendo dueña del issue."""
    try:
        state.check(lease, now)
    except StaleFencingToken as exc:
        run.emit("stale_fencing_token", {"token": exc.token, "newest": exc.newest})
        raise
    except LeaseLost as exc:
        run.emit("lease_lost", {"reason": str(exc)})
        raise
    return action()
