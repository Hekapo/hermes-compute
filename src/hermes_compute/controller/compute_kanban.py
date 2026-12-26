"""Standalone Compute queue over the installed Hermes 1.0.7 Kanban API (Linux)."""

import fcntl
import json
import os
import re
import secrets
import stat
import time
from contextlib import contextmanager
from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

_ASSIGNEE = "compute-external-v1"
_MARKER = "compute-queue-v1"
_KEY_PREFIX = _MARKER + ":"
_RECIPE = re.compile(r"[a-z][a-z0-9_-]{0,47}")
_HEX64 = re.compile(r"[a-f0-9]{64}")
_OWNER = re.compile(r"compute-external/([a-f0-9]{32})/[a-f0-9]{32}")
_HEX32 = re.compile(r"[a-f0-9]{32}")
_RECEIPT_FIELDS = frozenset("status exit clean attempt snapshot operation sha256 size".split())


class _LocalOwner(str):
    def __repr__(self):
        return "<local Compute owner>"

    __str__ = __repr__


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


class QueueBusy(BlockingIOError):
    """Another local adapter call is operating on this root."""


class Queue:
    Busy = QueueBusy

    def __init__(self, root: Path):
        root = Path(root)
        if not (root.is_absolute() and root.is_dir() and root.resolve(strict=True) == root):
            raise ValueError("Compute root must be an existing absolute, canonical directory")
        if (root / "board").is_dir():
            # The live board lives in ROOT/board. Opening the state root here
            # would silently create a second empty database next to it.
            raise ValueError("Compute queue root must be the board directory (ROOT/board)")
        self._root = root
        self._db = root / "compute-kanban.db"
        with self._connect() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS compute_offline '
                         '(task_id TEXT PRIMARY KEY, observed INTEGER NOT NULL)')

    @contextmanager
    def _connect(self):
        # The directory flock covers checks plus stock API calls that cannot be
        # composed inside a SQLite transaction. No extra DB or lock file.
        fd = os.open(self._root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise PermissionError("Compute root must be owner-controlled")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise QueueBusy("Compute queue is busy") from None
            for suffix in ("", "-wal", "-shm", "-journal", ".init.lock"):
                path = self._db.with_name(self._db.name + suffix)
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
                    raise PermissionError("unsafe Compute database or sidecar")
                if not suffix and info.st_mode & 0o077:
                    raise PermissionError("Compute database permissions must be private")
            try:
                dbfd = os.open(self._db, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(dbfd)
            with kbc.connect_closing(db_path=self._db) as conn:
                yield conn
        finally:
            os.close(fd)

    @staticmethod
    def _view(task):
        if task is None or (task.assignee, task.tenant, task.created_by) != (
            _ASSIGNEE,
            _MARKER,
            _MARKER,
        ):
            raise KeyError("unknown Compute task")
        if (
            task.workspace_kind != "scratch"
            or task.workspace_path is not None
            or task.project_id is not None
            or task.completion_contract != "local-only"
        ):
            raise KeyError("unknown Compute task")
        key = task.idempotency_key
        if not isinstance(key, str) or not key.startswith(_KEY_PREFIX):
            raise KeyError("unknown Compute task")
        key = key[len(_KEY_PREFIX) :]
        try:
            body = json.loads(task.body)
            recipe, snapshot = body["recipe"], body["snapshot"]
            if key.startswith("chat:"):
                _, bound, key = key.split(":")
                if bound != body.get("origin"):
                    raise ValueError
            if (
                set(body) - {"origin", "automatic"} != {"recipe", "snapshot"}
                or ("automatic" in body and (body["automatic"] is not True or "origin" in body))
                or ("origin" in body and not _matches(_HEX64, body["origin"]))
                or not _matches(_RECIPE, recipe)
                or not _matches(_HEX64, snapshot)
                or not _matches(_HEX64, key)
            ):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise KeyError("unknown Compute task") from None
        return dict(task_id=task.id, recipe=recipe, snapshot=snapshot, key=key, status=task.status)

    def enqueue(self, recipe: str, snapshot: str, key: str, *, origin=None, automatic=False, scoped=False) -> str:
        body = dict(recipe=recipe, snapshot=snapshot)
        if type(automatic) is not bool or (automatic and origin is not None):
            raise ValueError("invalid automatic submission")
        if automatic:
            body["automatic"] = True
        if origin is not None:
            if not _matches(_HEX64, origin):
                raise ValueError("invalid review origin")
            body["origin"] = origin
        if not (_matches(_RECIPE, recipe) and _matches(_HEX64, snapshot) and _matches(_HEX64, key)):
            raise ValueError("invalid Compute recipe, snapshot or key")
        if type(scoped) is not bool or (scoped and origin is None):
            raise ValueError("invalid chat scope")
        # Preserve existing cards. A second approved chat gets its own execution, never the first result.
        native_key = _KEY_PREFIX + (f"chat:{origin}:" if scoped else "") + key
        # Stock create_task checks before its own transaction and has no UNIQUE
        # constraint. Its supported nested savepoint composes with write_txn.
        with self._connect() as conn, kbc.write_txn(conn):
            hits = conn.execute(
                "SELECT id FROM tasks WHERE idempotency_key = ? LIMIT 2", (native_key,)
            ).fetchall()
            if len(hits) > 1:
                raise ValueError("duplicate native rows for Compute key")
            if hits:
                task_id = hits[0]["id"]
                try:
                    task = kb.get_task(conn, task_id)
                    current = self._view(task)
                    if origin is not None and json.loads(task.body).get("origin") != origin:
                        raise ValueError("different review origin")
                except KeyError:
                    raise ValueError("Compute key collides with an unrelated task") from None
                if (current["recipe"], current["snapshot"]) != (recipe, snapshot):
                    raise ValueError("Compute key already refers to different inputs")
                return task_id
            return kb.create_task(
                conn,
                title=f"Compute: {recipe}",
                body=json.dumps(body),
                assignee=_ASSIGNEE,
                created_by=_MARKER,
                tenant=_MARKER,
                workspace_kind="scratch",
                board=kb.DEFAULT_BOARD,
                completion_contract="local-only",
                idempotency_key=native_key,
            )

    def observe_offline(self, task_id, offline):
        # A failed probe is transient. Do not claim, block or append events on every poll.
        with self._connect() as conn, kbc.write_txn(conn):
            if self._view(kb.get_task(conn, task_id))['status'] != 'ready':
                return
            if not offline:
                conn.execute('DELETE FROM compute_offline WHERE task_id=?', (task_id,))
                return
            conn.execute('INSERT INTO compute_offline VALUES (?, ?) ON CONFLICT(task_id) '
                         'DO UPDATE SET observed=excluded.observed '
                         'WHERE observed NOT BETWEEN excluded.observed-30 AND excluded.observed',
                         (task_id, int(time.time())))

    def _public_view(self, conn, task):
        view = self._view(task)
        if view['status'] == 'ready' and conn.execute(
            'SELECT 1 FROM compute_offline WHERE task_id=? AND ?-observed BETWEEN 0 AND 90',
            (task.id, int(time.time())),
        ).fetchone():
            view['reason'] = 'no_online_device'
        return view

    def recent(self):
        with self._connect() as conn:
            rows = kb.list_tasks(
                conn, assignee=_ASSIGNEE, tenant=_MARKER, order_by="created-desc", limit=30
            )
            result = []
            for task in rows:
                try:
                    result.append(self._public_view(conn, task))
                except KeyError:
                    continue
            return result

    def get(self, task_id: str, *, origin=None) -> dict:
        with self._connect() as conn:
            task = kb.get_task(conn, task_id)
            view = self._public_view(conn, task)
            if origin is not None and json.loads(task.body).get("origin") != origin:
                raise ValueError("different review origin")
            return view

    @staticmethod
    def _expired(task):
        return task.claim_expires is None or task.claim_expires <= int(time.time())

    @staticmethod
    def _block_task(conn, task, reason):
        if not kb.block_task(
            conn, task.id, kind="needs_input", reason=reason, expected_run_id=task.current_run_id
        ):
            raise RuntimeError("Compute block was refused")

    def _quarantine_expired(self, conn, task):
        if (
            task.status == "running"
            and task.current_run_id is not None
            and task.worker_pid is None
            and _matches(_OWNER, task.claim_lock)
            and self._expired(task)
        ):
            self._block_task(conn, task, "Compute lease expired; worker outcome unknown")

    def _is_new_ready(self, conn, task):
        if task.status != "ready":
            return False
        if (
            task.current_run_id is not None
            or task.started_at is not None
            or kb.latest_run(conn, task.id) is not None
        ):
            # Native reclaim/unblock may return a used card to ready. Never
            # hand it off again. A reason here would synthesize a spurious run.
            self._block_task(conn, task, None)
            return False
        return True

    @staticmethod
    def _assert_detached(conn, task):
        if conn.execute(
            "SELECT 1 FROM task_links WHERE parent_id = ? OR child_id = ? LIMIT 1", (task.id, task.id)
        ).fetchone():
            raise RuntimeError("Compute tasks cannot have Kanban dependencies")

    def ready(self) -> list[dict]:
        with self._connect() as conn:
            result = []
            for status in ("running", "ready"):
                for task in kb.list_tasks(conn, assignee=_ASSIGNEE, tenant=_MARKER, status=status):
                    try:
                        view = self._public_view(conn, task)
                    except KeyError:
                        continue
                    if status == "running":
                        self._quarantine_expired(conn, task)
                    elif self._is_new_ready(conn, task):
                        # Preserve the first submission's intent. Retries cannot force a waiting decision.
                        if json.loads(task.body).get("automatic"):
                            view["automatic"] = True
                        result.append(view)
            return result

    def claim(self, task_id: str) -> dict:
        with self._connect() as conn:
            task = kb.get_task(conn, task_id)
            view = self._view(task)
            self._quarantine_expired(conn, task)
            if not self._is_new_ready(conn, task):
                raise RuntimeError("Compute task is not ready for a first claim")
            self._assert_detached(conn, task)
            # Keep chat binding out of public queue views and result metadata.
            body = json.loads(task.body)
            if "origin" in body:
                view["origin"] = body["origin"]
            attempt = secrets.token_hex(16)
            owner = f"compute-external/{attempt}/{secrets.token_hex(16)}"
            with kbc.write_txn(conn):
                conn.execute('DELETE FROM compute_offline WHERE task_id=?', (task_id,))
            claimed = kb.claim_task(conn, task_id, claimer=owner, expect_assignee=_ASSIGNEE)
            if claimed is None or claimed.current_run_id is None or claimed.claim_lock != owner:
                raise RuntimeError("Compute claim was not acquired")
            return dict(
                view,
                status="running",
                run_id=claimed.current_run_id,
                owner=_LocalOwner(owner),
                attempt=attempt,
            )

    def _active(self, conn, claim):
        if not isinstance(claim, dict):
            raise RuntimeError("invalid Compute claim")
        task_id, run_id, owner = (claim.get(k) for k in ("task_id", "run_id", "owner"))
        match = _OWNER.fullmatch(owner) if isinstance(owner, str) else None
        if (
            not isinstance(task_id, str)
            or type(run_id) is not int
            or match is None
            or match[1] != claim.get("attempt")
        ):
            raise RuntimeError("invalid Compute claim")
        task = kb.get_task(conn, task_id)
        if task is None:
            raise RuntimeError("unknown claim")
        view = self._view(task)
        if (
            task.status != "running"
            or task.current_run_id != run_id
            or task.claim_lock != owner
            or task.claim_expires is None
            or task.claim_expires <= int(time.time())
            or any(claim.get(k) != v for k, v in view.items())
        ):
            raise RuntimeError("stale or foreign Compute claim")
        return task, run_id, owner

    def heartbeat(self, claim: dict) -> None:
        with self._connect() as conn:
            task, run_id, owner = self._active(conn, claim)
            if not kb.heartbeat_claim(conn, task.id, claimer=owner) or not kbd.heartbeat_worker(
                conn, task.id, expected_run_id=run_id
            ):
                raise RuntimeError("Compute heartbeat was refused")

    def finish(self, claim: dict, receipt: dict) -> None:
        data = dict(receipt) if isinstance(receipt, dict) else {}
        if data.keys() != _RECEIPT_FIELDS:
            raise ValueError("invalid Compute receipt fields")
        operation = data["operation"]
        if (
            data["status"] != "done"
            or type(data["exit"]) is not int
            or data["exit"] != 0
            or data["clean"] is not True
            or not _matches(_HEX32, data["attempt"])
            or not _matches(_HEX64, data["snapshot"])
            or not _matches(_HEX64, data["sha256"])
            or type(data["size"]) is not int
            or data["size"] <= 0
            or not isinstance(operation, str)
            or not operation.strip()
            or not operation.isprintable()
            or len(operation) > 128
            or _OWNER.search(operation)
        ):
            raise ValueError("invalid Compute receipt")
        with self._connect() as conn:
            task, run_id, owner = self._active(conn, claim)
            if data["attempt"] != claim["attempt"] or data["snapshot"] != self._view(task)["snapshot"]:
                raise ValueError("receipt does not match Compute attempt or snapshot")
            # complete_task schedules a board-wide recompute and workspace
            # cleanup AFTER commit. Do not invoke it on an unsafe mixed board.
            self._assert_detached(conn, task)
            for status in ("todo", "blocked", "scheduled"):
                for peer in kb.list_tasks(conn, status=status):
                    try:
                        self._view(peer)
                    except KeyError:
                        raise RuntimeError("Compute completion could affect an unrelated card") from None
            if self._expired(task):
                raise RuntimeError("stale Compute claim")
            if not kb.complete_task(
                conn,
                task.id,
                summary="Compute result accepted",
                metadata=data,
                expected_run_id=run_id,
                fire_lifecycle_hook=False,
            ):
                raise RuntimeError("Compute completion was refused")

    def block(self, claim: dict, reason: str) -> None:
        if (
            not isinstance(reason, str)
            or not reason.strip()
            or not reason.isprintable()
            or len(reason) > 512
            or _OWNER.search(reason)
        ):
            raise ValueError("invalid Compute block reason")
        with self._connect() as conn:
            task, _, _ = self._active(conn, claim)
            self._block_task(conn, task, reason)

    def block_reason(self, task_id: str):
        """Reason of the newest block that no later unblock or retry has cleared."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'blocked' "
                "AND id > COALESCE((SELECT MAX(id) FROM task_events WHERE task_id = ? "
                "AND kind IN ('unblocked', 'compute_retry')), 0) "
                "ORDER BY id DESC LIMIT 1",
                (task_id, task_id),
            ).fetchone()
        if row is None or row["payload"] is None:
            return None
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            return None
        reason = payload.get("reason") if isinstance(payload, dict) else None
        if not isinstance(reason, str) or not reason.isprintable() or len(reason) > 512:
            return None
        return reason

    def retry(self, task_id: str) -> dict:
        """Operator-approved requeue of a blocked card. The attempt journal is
        archived into compute_run_archive instead of being deleted, then the
        card returns to ready with first-claim semantics restored."""
        with self._connect() as conn, kbc.write_txn(conn):
            task = kb.get_task(conn, task_id)
            if task is None:
                raise KeyError("unknown Compute task")
            view = self._view(task)
            if task.status != "blocked":
                raise RuntimeError("Compute retry needs a blocked task")
            self._assert_detached(conn, task)
            columns = [row[1] for row in conn.execute("PRAGMA table_info(task_runs)")]
            if not columns or not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", c) for c in columns):
                raise RuntimeError("unexpected task_runs schema")
            stored = [row[1] for row in conn.execute("PRAGMA table_info(compute_run_archive)")]
            if stored and stored != columns:
                raise RuntimeError("compute_run_archive schema drift; migrate the archive first")
            joined = ", ".join(columns)
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS compute_run_archive AS "
                f"SELECT {joined} FROM task_runs WHERE 0"
            )
            conn.execute(
                f"INSERT INTO compute_run_archive ({joined}) "
                f"SELECT {joined} FROM task_runs WHERE task_id = ?",
                (task_id,),
            )
            archived_runs = conn.execute(
                "DELETE FROM task_runs WHERE task_id = ?", (task_id,)
            ).rowcount
            moved = conn.execute(
                "UPDATE tasks SET status = 'ready', started_at = NULL, claim_lock = NULL, "
                "claim_expires = NULL, current_run_id = NULL, worker_pid = NULL, "
                "consecutive_failures = 0, last_failure_error = NULL, block_kind = NULL, "
                "block_recurrences = 0 "
                "WHERE id = ? AND status = 'blocked'",
                (task_id,),
            ).rowcount
            if moved != 1:
                raise RuntimeError("Compute retry was refused")
            kb._append_event(conn, task_id, "compute_retry", {"archived_runs": archived_runs})
            return dict(view, status="ready", archived_runs=archived_runs)
