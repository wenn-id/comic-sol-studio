"""The sole Comic Sol Web boundary to deterministic project engine state.

All canonical project filesystem operations delegate to the native
``comic-sol studio --root <data_root>`` NDJSON gateway
(:mod:`comic_sol_web.native_client`). This module retains only Web-owned
concerns: the SQLite project registry, owner authorization, opaque project
IDs, idempotency records, and Web revision bookkeeping reconciled against the
engine's canonical state digest.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import shutil
import sqlite3
import stat
import threading
from contextlib import contextmanager
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from uuid import UUID

from comic_sol_web.assets import (
    AssetError,
    _canonical_data_root,
    _make_plain_directory,
)
from comic_sol_web.database import Database
from comic_sol_web.generation.types import GenerationRequest
from comic_sol_web.migrations import APPLICATION_MIGRATIONS, Migration
from comic_sol_web.native_client import (
    HandoffResultError,
    InputResourceLimitError,
    NativeClient,
    NativeGatewayError,
    NativeUnavailableError,
    RasterProcessor,
)
from comic_sol_web.planning.types import PlanRequest, VisualReviewRequest, VisualReviewResult

# Compatibility names: the generation service distinguishes canonical handoff
# rejections from resource-limit failures exactly as the legacy engine did.
_HANDOFF_RESULT_ERROR = HandoffResultError
_INPUT_LIMIT_ERROR = InputResourceLimitError

_PROJECT_ID = re.compile(r"[A-Za-z0-9_-]{32}\Z")
_HANDOFF_JOB_ID = re.compile(r"[0-9a-f]{64}\Z")
_SEGMENT = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_MAX_SOURCE_BYTES = 200 * 1024
_MAX_RASTER_BYTES = 128 * 1024 * 1024

PROJECT_MIGRATION = Migration(
    5,
    (
        """
        CREATE TABLE web_projects (
            project_id TEXT PRIMARY KEY,
            owner_id TEXT NOT NULL,
            storage_name TEXT NOT NULL UNIQUE,
            revision INTEGER NOT NULL CHECK (revision >= 1),
            engine_state TEXT NOT NULL
        )
        """,
        "CREATE INDEX web_projects_owner ON web_projects (owner_id, project_id)",
    ),
)
PROJECT_IDEMPOTENCY_MIGRATION = Migration(
    6,
    (
        """
        CREATE TABLE web_project_creations (
            owner_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            project_id TEXT NOT NULL REFERENCES web_projects(project_id) ON DELETE CASCADE,
            PRIMARY KEY (owner_id, idempotency_key),
            UNIQUE (project_id)
        )
        """,
    ),
)
PROJECT_MIGRATIONS = (
    *APPLICATION_MIGRATIONS,
    PROJECT_MIGRATION,
    PROJECT_IDEMPOTENCY_MIGRATION,
)


class GatewayError(ValueError):
    """A Web project request failed at the application/engine boundary."""


class GatewayInputError(GatewayError):
    """Caller input is not part of the frozen gateway contract."""


class ProjectUnavailableError(GatewayError):
    """A project is absent or unavailable to the requesting application service."""


class StaleProjectRevisionError(GatewayError):
    """A mutation was bound to a superseded project revision."""

    def __init__(self, expected: int, actual: int) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__("project revision is stale")


@dataclass(frozen=True)
class AcceptedRaster:
    payload: bytes
    media_type: str
    sha256: str


@dataclass(frozen=True)
class ProjectSnapshot:
    project_id: str
    revision: int
    root: Path
    status: str
    summary: Mapping[str, object]


class EngineGateway:
    """Resolve opaque Web IDs and call the native Studio gateway."""

    def __init__(self, database: Database, data_root: Path) -> None:
        self.database = database
        configured_root = Path(data_root).expanduser()
        if not configured_root.is_absolute():
            raise GatewayInputError("project data root must be absolute")
        self.data_root = _canonical_data_root(configured_root)
        try:
            _make_plain_directory(self.data_root)
        except AssetError as error:
            raise GatewayInputError("project data root must be a plain directory") from error
        self.projects_root = self._contained(self.data_root, "projects")
        self.projects_root.mkdir(exist_ok=True)
        self.staging_root = self._contained(self.data_root, "staging")
        self.staging_root.mkdir(exist_ok=True)
        self.exports_root = self._contained(self.data_root, "project-exports")
        self.exports_root.mkdir(exist_ok=True)
        binary = NativeClient.resolve_binary()
        NativeClient.probe(binary)
        self._client = NativeClient(binary, self.data_root)
        # ``NativeClient`` spawns on first call and ``studio.meta`` resolves
        # lazily so database-only consumers (auth, migrations) never start the
        # child process.
        self._meta: Mapping[str, object] | None = None
        self._project_locks: dict[str, threading.RLock] = {}
        self._project_locks_guard = threading.Lock()
        self._recover_revisions()

    @classmethod
    def open(cls, data_root: Path) -> "EngineGateway":
        """Initialize storage, migrations, and the gateway from one canonical root."""
        configured_root = Path(data_root).expanduser()
        if not configured_root.is_absolute():
            raise GatewayInputError("project data root must be absolute")
        canonical_root = _canonical_data_root(configured_root)
        try:
            _make_plain_directory(canonical_root)
        except AssetError as error:
            raise GatewayInputError("project data root must be a plain directory") from error
        database = Database(canonical_root / "application.sqlite3")
        from comic_sol_web.migrations import apply_migrations

        apply_migrations(database, PROJECT_MIGRATIONS)
        return cls(database, canonical_root)

    @property
    def meta(self) -> Mapping[str, object]:
        """Cached ``studio.meta`` payload (limits, check IDs, archive suffix)."""
        meta = self._meta
        if meta is None:
            meta = self._client.meta()
            self._meta = meta
        return meta

    @property
    def archive_suffix(self) -> str:
        suffix = self.meta.get("archive_suffix")
        if not isinstance(suffix, str) or not suffix:
            raise GatewayError("native gateway metadata is invalid")
        return suffix

    @property
    def client(self) -> NativeClient:
        return self._client

    @property
    def raster_processor(self) -> RasterProcessor:
        """Shared native raster validator/normalizer bound to this data root."""
        processor = getattr(self, "_raster_processor", None)
        if processor is None:
            processor = RasterProcessor(self._client, self.staging_root)
            self._raster_processor = processor
        return processor

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "EngineGateway":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    # -- native boundary helpers -------------------------------------------------

    def _call(
        self,
        op: str,
        params: Mapping[str, object] | None = None,
        *,
        timeout: float | None = None,
    ):
        try:
            if timeout is None:
                return self._client.call(op, params)
            return self._client.call(op, params, timeout=timeout)
        except NativeUnavailableError as error:
            raise GatewayError("native engine gateway is unavailable") from error

    @staticmethod
    def _data(value: object) -> dict[str, object]:
        if not isinstance(value, dict):
            raise GatewayError("native gateway response is invalid")
        return value

    @staticmethod
    def _contained(root: Path, *parts: str) -> Path:
        """Join validated relative segments without following links."""
        candidate = root
        for part in parts:
            if (
                not part
                or part in {".", ".."}
                or "/" in part
                or "\\" in part
                or (len(part) > 1 and part[1] == ":")
            ):
                raise GatewayInputError("project path is invalid")
            candidate = candidate / part
        return candidate

    def _storage_name(self, row_storage: object) -> str:
        if not isinstance(row_storage, str):
            raise ProjectUnavailableError("project unavailable")
        parts = row_storage.split("/")
        if not 1 <= len(parts) <= 2 or any(_SEGMENT.fullmatch(p) is None for p in parts):
            raise ProjectUnavailableError("project unavailable")
        return row_storage

    def _project_root(self, storage_name: str) -> Path:
        root = self.projects_root
        for part in storage_name.split("/"):
            root = root / part
            try:
                info = root.lstat()
            except OSError as error:
                raise ProjectUnavailableError("project unavailable") from error
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise ProjectUnavailableError("project unavailable")
        return root

    def _snapshot_from_native(
        self,
        project_id: str,
        revision: int,
        root: Path,
        native: Mapping[str, object],
        *,
        extra_summary: Mapping[str, object] | None = None,
    ) -> ProjectSnapshot:
        snap = native.get("snapshot")
        if not isinstance(snap, dict):
            raise GatewayError("native gateway snapshot is invalid")
        engine_project_id = snap.get("engine_project_id")
        status = snap.get("status")
        if engine_project_id != root.name or not isinstance(status, str):
            raise GatewayError("canonical project identity is invalid")
        summary: dict[str, object] = {
            "engine_project_id": engine_project_id,
            "schema_version": snap.get("schema_version"),
            "title": snap.get("title"),
            "page_count": snap.get("page_count"),
            "panel_count": snap.get("panel_count"),
        }
        warnings = snap.get("warnings")
        if isinstance(warnings, list):
            summary["warnings"] = warnings
        if extra_summary:
            summary.update(extra_summary)
        return ProjectSnapshot(project_id, revision, root, status, summary)

    def _engine_state(self, storage_name: str) -> str:
        data = self._data(self._call("project.state_digest", {"storage_name": storage_name}))
        state = data.get("engine_state")
        if not isinstance(state, str):
            raise GatewayError("native gateway state digest is invalid")
        return state

    def _plan_lock(self, project_id: str) -> threading.RLock:
        with self._project_locks_guard:
            lock = self._project_locks.get(project_id)
            if lock is None:
                lock = threading.RLock()
                self._project_locks[project_id] = lock
            return lock

    # -- registry / revision bookkeeping -----------------------------------------

    def _recover_revisions(self) -> None:
        """Reconcile engine commits interrupted before Web revision persistence."""
        with self.database.read() as connection:
            rows = connection.execute(
                "SELECT project_id, owner_id, storage_name, revision, engine_state "
                "FROM web_projects ORDER BY project_id"
            ).fetchall()
        for row in rows:
            storage_name = self._storage_name(row["storage_name"])
            state = self._engine_state(storage_name)
            with self.database.transaction() as connection:
                self._reconcile_row(connection, cast(str, row["project_id"]), state)

    @staticmethod
    def _validate_owner(owner_id: str) -> None:
        if not isinstance(owner_id, str) or not owner_id or len(owner_id) > 64:
            raise GatewayInputError("project owner is invalid")

    @staticmethod
    def _canonical_idempotency_key(idempotency_key: str) -> str:
        if not isinstance(idempotency_key, str):
            raise GatewayInputError("project idempotency key is invalid")
        try:
            parsed = UUID(idempotency_key)
        except ValueError as error:
            raise GatewayInputError("project idempotency key is invalid") from error
        if str(parsed) != idempotency_key.lower():
            raise GatewayInputError("project idempotency key is invalid")
        return str(parsed)

    @staticmethod
    def _validate_project_id(project_id: str) -> None:
        if not isinstance(project_id, str) or _PROJECT_ID.fullmatch(project_id) is None:
            raise ProjectUnavailableError("project unavailable")

    def _allocate_container(self) -> tuple[str, Path, tuple[int, int]]:
        for _attempt in range(64):
            project_id = secrets.token_urlsafe(24)
            # Downstream identifier validators (generation store, agent
            # handoff, assets API) require an alphanumeric first character.
            if not (project_id[0].isascii() and project_id[0].isalnum()):
                continue
            container = self._contained(self.projects_root, project_id)
            try:
                container.mkdir(mode=0o700)
            except FileExistsError:
                continue
            metadata = container.stat(follow_symlinks=False)
            return project_id, container, (metadata.st_dev, metadata.st_ino)
        raise RuntimeError("could not allocate an opaque project ID")

    @staticmethod
    def _cleanup_container(container: Path, identity: tuple[int, int]) -> None:
        try:
            metadata = container.stat(follow_symlinks=False)
        except OSError:
            return
        if (metadata.st_dev, metadata.st_ino) != identity:
            raise RuntimeError("project rollback refused a changed directory identity")
        shutil.rmtree(container)

    @staticmethod
    def _create_parameters(
        request: Mapping[str, object],
    ) -> tuple[str, str, dict[str, object], int]:
        if not isinstance(request, Mapping):
            raise GatewayInputError("project request must be an object")
        allowed = {"title", "prompt", "language", "mode", "page_count"}
        if set(request) - allowed:
            raise GatewayInputError("project request contains unsupported fields")
        title = request.get("title")
        prompt = request.get("prompt")
        language = request.get("language", "en")
        mode = request.get("mode", "short_prompt")
        page_count = request.get("page_count", 2)
        if not isinstance(title, str) or not title.strip():
            raise GatewayInputError("project title is required")
        if not isinstance(prompt, str) or not prompt.strip():
            raise GatewayInputError("project prompt is required")
        if not isinstance(language, str):
            raise GatewayInputError("project language is invalid")
        if mode not in {"short_prompt", "pasted_story"}:
            raise GatewayInputError("project source mode is invalid")
        if (
            isinstance(page_count, bool)
            or not isinstance(page_count, int)
            or not 1 <= page_count <= 4
        ):
            raise GatewayInputError("project page count is invalid")
        try:
            prompt.encode("utf-8")
        except UnicodeEncodeError as error:
            raise GatewayInputError("project prompt is invalid") from error
        return title, prompt, {"language": language, "mode": mode}, page_count

    def _creation_project_id(self, owner_id: str, idempotency_key: str) -> str | None:
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT project_id FROM web_project_creations "
                "WHERE owner_id = ? AND idempotency_key = ?",
                (owner_id, idempotency_key),
            ).fetchone()
        if row is None:
            return None
        project_id = row["project_id"]
        if not isinstance(project_id, str):
            raise ProjectUnavailableError("project unavailable")
        return project_id

    def _record_project(
        self,
        project_id: str,
        owner_id: str,
        storage_name: str,
        revision: int,
        engine_state: str,
        idempotency_key: str,
    ) -> str:
        with self.database.transaction() as connection:
            existing = connection.execute(
                "SELECT project_id FROM web_project_creations "
                "WHERE owner_id = ? AND idempotency_key = ?",
                (owner_id, idempotency_key),
            ).fetchone()
            if existing is not None:
                winner = existing["project_id"]
                if not isinstance(winner, str):
                    raise ProjectUnavailableError("project unavailable")
                return winner
            connection.execute(
                "INSERT INTO web_projects "
                "(project_id, owner_id, storage_name, revision, engine_state) "
                "VALUES (?, ?, ?, ?, ?)",
                (project_id, owner_id, storage_name, revision, engine_state),
            )
            connection.execute(
                "INSERT INTO web_project_creations "
                "(owner_id, idempotency_key, project_id) VALUES (?, ?, ?)",
                (owner_id, idempotency_key, project_id),
            )
        return project_id

    def _row(self, project_id: str) -> sqlite3.Row:
        self._validate_project_id(project_id)
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT project_id, owner_id, storage_name, revision, engine_state "
                "FROM web_projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
        if row is None:
            raise ProjectUnavailableError("project unavailable")
        return row

    def _row_parts(self, project_id: str) -> tuple[sqlite3.Row, str, Path]:
        row = self._row(project_id)
        storage_name = self._storage_name(row["storage_name"])
        return row, storage_name, self._project_root(storage_name)

    def require_owner(self, project_id: str, owner_id: str) -> None:
        self._validate_owner(owner_id)
        row = self._row(project_id)
        if row["owner_id"] != owner_id:
            raise ProjectUnavailableError("project unavailable")

    def current_project(self, owner_id: str) -> ProjectSnapshot | None:
        self._validate_owner(owner_id)
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT project_id FROM web_projects WHERE owner_id = ? "
                "ORDER BY rowid DESC LIMIT 1",
                (owner_id,),
            ).fetchone()
        if row is None:
            return None
        project_id = row["project_id"]
        if not isinstance(project_id, str):
            raise ProjectUnavailableError("project unavailable")
        return self.read_plan(project_id)

    @staticmethod
    def _check_revision(actual: int, expected: int | None) -> None:
        if expected is not None and expected != actual:
            raise StaleProjectRevisionError(expected, actual)

    # -- project lifecycle --------------------------------------------------------

    def create_project(
        self,
        owner_id: str,
        request: Mapping[str, object],
        idempotency_key: str,
    ) -> ProjectSnapshot:
        self._validate_owner(owner_id)
        idempotency_key = self._canonical_idempotency_key(idempotency_key)
        title, source, engine_request, page_count = self._create_parameters(request)
        existing = self._creation_project_id(owner_id, idempotency_key)
        if existing is not None:
            return self.read_plan(existing)
        project_id, container, identity = self._allocate_container()
        try:
            data = self._data(
                self._call(
                    "project.create",
                    {
                        "container": project_id,
                        "title": title,
                        "source_text": source,
                        "request_settings": engine_request,
                        "page_count": page_count,
                    },
                )
            )
            storage_name = self._storage_name(data.get("storage_name"))
            engine_state = data.get("engine_state")
            if not isinstance(engine_state, str):
                raise GatewayError("native gateway response is invalid")
            snapshot = self._snapshot_from_native(
                project_id, 1, self._project_root(storage_name), data
            )
            winner = self._record_project(
                project_id,
                owner_id,
                storage_name,
                1,
                engine_state,
                idempotency_key,
            )
        except BaseException:
            self._cleanup_container(container, identity)
            raise
        if winner != project_id:
            self._cleanup_container(container, identity)
            return self.read_plan(winner)
        return snapshot

    def import_project(
        self,
        owner_id: str,
        archive: Path,
        idempotency_key: str,
    ) -> ProjectSnapshot:
        self._validate_owner(owner_id)
        idempotency_key = self._canonical_idempotency_key(idempotency_key)
        archive_path = Path(archive)
        if archive_path.suffix != self.archive_suffix:
            raise GatewayInputError("unsupported project archive format")
        existing = self._creation_project_id(owner_id, idempotency_key)
        if existing is not None:
            return self.read_plan(existing)
        project_id, container, identity = self._allocate_container()
        staging_name = f"import-{secrets.token_hex(16)}{self.archive_suffix}"
        staged = self._contained(self.staging_root, staging_name)
        try:
            with archive_path.open("rb") as source, staged.open("xb") as target:
                shutil.copyfileobj(source, target, length=1024 * 1024)
            data = self._data(
                self._call(
                    "project.import",
                    {"container": project_id, "staging_archive": staging_name},
                    timeout=600.0,
                )
            )
            storage_name = self._storage_name(data.get("storage_name"))
            engine_state = data.get("engine_state")
            if not isinstance(engine_state, str):
                raise GatewayError("native gateway response is invalid")
            snapshot = self._snapshot_from_native(
                project_id, 1, self._project_root(storage_name), data
            )
            winner = self._record_project(
                project_id,
                owner_id,
                storage_name,
                1,
                engine_state,
                idempotency_key,
            )
        except BaseException:
            self._cleanup_container(container, identity)
            raise
        finally:
            try:
                staged.unlink(missing_ok=True)
            except OSError:
                pass
        if winner != project_id:
            self._cleanup_container(container, identity)
            return self.read_plan(winner)
        return snapshot

    def snapshot(self, project_id: str, expected_revision: int | None = None) -> ProjectSnapshot:
        row, storage_name, root = self._row_parts(project_id)
        revision = cast(int, row["revision"])
        self._check_revision(revision, expected_revision)
        data = self._data(self._call("project.snapshot", {"storage_name": storage_name}))
        return self._snapshot_from_native(project_id, revision, root, {"snapshot": data})

    def _reconcile_row(
        self, connection: sqlite3.Connection, project_id: str, state: str
    ) -> sqlite3.Row:
        """Advance Web revision after a process died following an engine commit."""
        row = connection.execute(
            "SELECT project_id, owner_id, storage_name, revision, engine_state "
            "FROM web_projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        if row is None:
            raise ProjectUnavailableError("project unavailable")
        if row["engine_state"] != state:
            self._set_revision(connection, project_id, cast(int, row["revision"]) + 1)
            self._set_engine_state(connection, project_id, state)
            row = connection.execute(
                "SELECT project_id, owner_id, storage_name, revision, engine_state "
                "FROM web_projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
        return cast(sqlite3.Row, row)

    @staticmethod
    def _set_revision(connection: sqlite3.Connection, project_id: str, revision: int) -> None:
        connection.execute(
            "UPDATE web_projects SET revision = ? WHERE project_id = ?",
            (revision, project_id),
        )

    @staticmethod
    def _set_engine_state(connection: sqlite3.Connection, project_id: str, state: str) -> None:
        connection.execute(
            "UPDATE web_projects SET engine_state = ? WHERE project_id = ?",
            (state, project_id),
        )

    @staticmethod
    def _checked_row(connection: sqlite3.Connection, project_id: str, expected: int) -> sqlite3.Row:
        row = connection.execute(
            "SELECT project_id, owner_id, storage_name, revision, engine_state "
            "FROM web_projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        if row is None:
            raise ProjectUnavailableError("project unavailable")
        EngineGateway._check_revision(cast(int, row["revision"]), expected)
        return row

    def _fresh_state(self, storage_name: str) -> str:
        return self._engine_state(storage_name)

    def read_plan(self, project_id: str, expected_revision: int | None = None) -> ProjectSnapshot:
        row, storage_name, root = self._row_parts(project_id)
        data = self._data(self._call("project.read_plan", {"storage_name": storage_name}))
        state = data.get("engine_state")
        plan = data.get("plan")
        if not isinstance(state, str) or not isinstance(plan, dict):
            raise GatewayError("native gateway response is invalid")
        revision = cast(int, row["revision"])
        with self.database.transaction() as connection:
            reconciled = self._reconcile_row(connection, project_id, state)
            revision = cast(int, reconciled["revision"])
            self._check_revision(revision, expected_revision)
        return self._snapshot_from_native(
            project_id,
            revision,
            root,
            data,
            extra_summary={"plan": plan},
        )

    def planning_input(self, project_id: str, expected_revision: int) -> PlanRequest:
        """Read only the canonical source and request, never exposing its path."""
        row, storage_name, _root = self._row_parts(project_id)
        self._check_revision(cast(int, row["revision"]), expected_revision)
        data = self._data(self._call("project.planning_input", {"storage_name": storage_name}))
        title = data.get("title")
        source = data.get("source")
        language = data.get("language")
        page_count = data.get("page_count")
        if (
            not isinstance(title, str)
            or not isinstance(source, str)
            or not isinstance(language, str)
            or isinstance(page_count, bool)
            or not isinstance(page_count, int)
        ):
            raise GatewayInputError("planning input is invalid")
        return PlanRequest(
            title=title,
            source=source,
            language=language,
            page_count=page_count,
        )

    @contextmanager
    def planning_publication(self, project_id: str) -> Iterator[None]:
        """Serialize lease fencing/publication with other canonical Plan writers."""
        self._row(project_id)
        with self._plan_lock(project_id):
            yield

    def _mutation(
        self,
        project_id: str,
        expected_revision: int,
        op: str,
        params: Mapping[str, object],
        *,
        timeout: float | None = None,
    ) -> tuple[dict[str, object], int, Path]:
        """Run one mutating native op behind revision fencing and reconciliation.

        The per-project lock plus the pre-flight state digest preserves the
        legacy guarantee that a stale ``expected_revision`` fails before any
        canonical bytes change. The post-op digest reconciliation advances the
        Web revision exactly once when the engine state moved.
        """
        with self._plan_lock(project_id):
            row, storage_name, root = self._row_parts(project_id)
            self._check_revision(cast(int, row["revision"]), expected_revision)
            prior_state = self._fresh_state(storage_name)
            with self.database.transaction() as connection:
                reconciled = self._reconcile_row(connection, project_id, prior_state)
                self._check_revision(cast(int, reconciled["revision"]), expected_revision)
            kwargs = {} if timeout is None else {"timeout": timeout}
            try:
                data = self._data(
                    self._call(op, {"storage_name": storage_name, **params}, **kwargs)
                )
            except BaseException:
                # A native op can commit canonical bytes and still report an
                # error (for example accept succeeded but promotion failed).
                # Reconcile once so Web bookkeeping never stays behind the
                # engine generation, mirroring the legacy repair path.
                try:
                    drifted = self._fresh_state(storage_name)
                    with self.database.transaction() as connection:
                        self._reconcile_row(connection, project_id, drifted)
                except BaseException:
                    pass
                raise
            state = data.get("engine_state")
            if not isinstance(state, str):
                state = self._fresh_state(storage_name)
            with self.database.transaction() as connection:
                reconciled = self._reconcile_row(connection, project_id, state)
                revision = cast(int, reconciled["revision"])
            return data, revision, root

    def update_plan(
        self,
        project_id: str,
        expected_revision: int,
        plan: Mapping[str, object],
    ) -> ProjectSnapshot:
        try:
            data, revision, root = self._mutation(
                project_id,
                expected_revision,
                "project.update_plan",
                {"plan": dict(plan)},
                timeout=120.0,
            )
        except NativeGatewayError as error:
            if error.category == "invalid-data":
                raise GatewayInputError(error.message) from error
            raise
        native_plan = data.get("plan")
        if not isinstance(native_plan, dict):
            raise GatewayError("native gateway response is invalid")
        return self._snapshot_from_native(
            project_id,
            revision,
            root,
            data,
            extra_summary={"plan": native_plan},
        )

    def _generation_request(
        self,
        project_id: str,
        revision: int,
        root: Path,
        entry: Mapping[str, object],
    ) -> GenerationRequest:
        job_id = entry.get("job_id")
        subject_kind = entry.get("subject_kind")
        subject_id = entry.get("subject_id")
        prompt = entry.get("prompt")
        if not all(isinstance(value, str) for value in (job_id, subject_kind, subject_id, prompt)):
            raise GatewayError("generation job identity is invalid")
        references_value = entry.get("references")
        if not isinstance(references_value, list):
            raise GatewayError("generation job references are invalid")
        references: list[Path] = []
        for item in references_value:
            if not isinstance(item, Mapping) or not isinstance(item.get("path"), str):
                raise GatewayError("generation job reference is invalid")
            references.append(self._contained_file(root, cast(str, item["path"])))
        width = entry.get("width")
        height = entry.get("height")
        if (
            isinstance(width, bool)
            or not isinstance(width, int)
            or isinstance(height, bool)
            or not isinstance(height, int)
        ):
            raise GatewayError("generation job dimensions are invalid")
        capabilities_value = entry.get("required_capabilities")
        if not isinstance(capabilities_value, list) or not all(
            isinstance(item, str) for item in capabilities_value
        ):
            raise GatewayError("generation job capabilities are invalid")
        return GenerationRequest(
            job_id=cast(str, job_id),
            project_id=project_id,
            project_revision=revision,
            subject_kind=cast(str, subject_kind),
            subject_id=cast(str, subject_id),
            prompt=cast(str, prompt),
            negative_prompt=None,
            references=tuple(references),
            width=width,
            height=height,
            required_capabilities=frozenset(capabilities_value),
        )

    def _contained_file(self, root: Path, relative: str) -> Path:
        """Resolve one engine-relative file path without following links."""
        if (
            not relative
            or relative.startswith("/")
            or "\\" in relative
            or (len(relative) > 1 and relative[1] == ":")
        ):
            raise GatewayError("project-relative path is invalid")
        candidate = root
        parts = relative.split("/")
        for index, part in enumerate(parts):
            if part in {"", ".", ".."}:
                raise GatewayError("project-relative path is invalid")
            candidate = candidate / part
            try:
                info = candidate.lstat()
            except OSError as error:
                raise GatewayError("project-relative path is unavailable") from error
            if stat.S_ISLNK(info.st_mode):
                raise GatewayError("project-relative path is invalid")
            if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
                raise GatewayError("project-relative path is invalid")
        if not stat.S_ISREG(candidate.lstat().st_mode):
            raise GatewayError("project-relative path is invalid")
        return candidate

    def prepare_generation(
        self, project_id: str, expected_revision: int
    ) -> tuple[GenerationRequest, ...]:
        try:
            data, revision, root = self._mutation(
                project_id,
                expected_revision,
                "handoff.prepare",
                {},
                timeout=300.0,
            )
        except NativeGatewayError as error:
            if error.category in {"invalid-data", "invalid-request"}:
                raise GatewayInputError(error.message) from error
            raise
        ready = data.get("ready_requests")
        if not isinstance(ready, list):
            raise GatewayError("native gateway response is invalid")
        return tuple(
            self._generation_request(project_id, revision, root, cast(Mapping[str, object], item))
            for item in ready
            if isinstance(item, Mapping)
        )

    def _staged_raster_name(self, raster: Path) -> str:
        candidate = Path(raster)
        if not candidate.is_absolute():
            raise GatewayInputError("raster staging path must be absolute")
        try:
            relative = candidate.relative_to(self.staging_root)
        except (OSError, ValueError) as error:
            raise GatewayInputError("raster is outside the contained staging root") from error
        if relative.name != relative.as_posix() or not relative.name:
            raise GatewayInputError("raster staging path must be a flat staging file")
        staged = self._contained(self.staging_root, relative.name)
        try:
            info = staged.lstat()
        except OSError as error:
            raise GatewayInputError("raster staging path is not a file") from error
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise GatewayInputError("raster staging path is not a file")
        if info.st_size > _MAX_RASTER_BYTES:
            raise InputResourceLimitError(
                {"error": {"code": "CS-SEC-002", "message": "raster exceeds the byte bound"}}
            )
        return relative.name

    def submit_raster(
        self,
        project_id: str,
        expected_revision: int,
        job_id: str,
        raster: Path,
        media_type: str,
        capabilities_used: Mapping[str, object],
    ) -> ProjectSnapshot:
        if media_type != "image/png":
            raise GatewayInputError("handoff raster media type must be image/png")
        staged_name = self._staged_raster_name(raster)
        capability_keys = {"dimensions", "localized_edit", "reference_images"}
        if set(capabilities_used) != capability_keys or not all(
            isinstance(capabilities_used[key], bool) for key in capability_keys
        ):
            raise GatewayInputError("raster capability metadata is invalid")
        data, revision, root = self._mutation(
            project_id,
            expected_revision,
            "handoff.submit_raster",
            {
                "job_id": job_id,
                "staging_raster": staged_name,
                "media_type": media_type,
                "capabilities_used": dict(capabilities_used),
            },
            timeout=300.0,
        )
        return self._snapshot_from_native(project_id, revision, root, data)

    def accepted_raster(
        self,
        project_id: str,
        expected_revision: int,
        job_id: str,
    ) -> AcceptedRaster:
        """Read the current canonical panel raster bound to an accepted handoff job."""
        if not isinstance(job_id, str) or _HANDOFF_JOB_ID.fullmatch(job_id) is None:
            raise GatewayInputError("accepted raster job identifier is invalid")
        row, storage_name, _root = self._row_parts(project_id)
        self._check_revision(cast(int, row["revision"]), expected_revision)
        staging_name = f"accepted-{secrets.token_hex(16)}.png"
        try:
            data = self._data(
                self._call(
                    "handoff.accepted_raster",
                    {
                        "storage_name": storage_name,
                        "job_id": job_id,
                        "staging_output": staging_name,
                    },
                    timeout=300.0,
                )
            )
        except NativeUnavailableError:
            raise
        except NativeGatewayError as error:
            raise ProjectUnavailableError("accepted raster unavailable") from error
        digest = data.get("sha256")
        if not isinstance(digest, str):
            raise GatewayError("accepted raster digest binding is invalid")
        payload = (self.staging_root / staging_name).read_bytes()
        try:
            (self.staging_root / staging_name).unlink(missing_ok=True)
        except OSError:
            pass
        if hashlib.sha256(payload).hexdigest() != digest:
            raise GatewayError("accepted raster digest mismatch")
        if len(payload) > _MAX_RASTER_BYTES:
            raise ProjectUnavailableError("accepted raster unavailable")
        return AcceptedRaster(payload=payload, media_type="image/png", sha256=digest)

    def run_qa(self, project_id: str, expected_revision: int) -> ProjectSnapshot:
        row, storage_name, root = self._row_parts(project_id)
        revision = cast(int, row["revision"])
        self._check_revision(revision, expected_revision)
        data = self._data(self._call("project.run_qa", {"storage_name": storage_name}))
        qa = data.get("qa")
        plan = data.get("plan")
        if not isinstance(qa, dict) or not isinstance(plan, dict):
            raise GatewayError("native gateway response is invalid")
        return self._snapshot_from_native(
            project_id,
            revision,
            root,
            data,
            extra_summary={"qa": qa, "plan": plan},
        )

    # -- visual review ------------------------------------------------------------

    @staticmethod
    def _thaw(value: object) -> object:
        if isinstance(value, Mapping):
            return {key: EngineGateway._thaw(item) for key, item in value.items()}
        if isinstance(value, (tuple, list)):
            return [EngineGateway._thaw(item) for item in value]
        if isinstance(value, frozenset | set):
            return sorted((EngineGateway._thaw(item) for item in value), key=repr)
        return value

    @staticmethod
    def _review_params(review: VisualReviewResult) -> dict[str, object]:
        if not isinstance(review, VisualReviewResult):
            raise GatewayInputError("visual review result is invalid")
        return {
            "checks": cast(list[object], EngineGateway._thaw(review.checks)),
            "character_assessments": cast(
                list[object], EngineGateway._thaw(review.character_assessments)
            ),
        }

    def _staging_output_name(self) -> str:
        return f"review-{secrets.token_hex(16)}.png"

    def _read_staged(self, name: str) -> bytes:
        path = self._contained(self.staging_root, name)
        try:
            payload = path.read_bytes()
        except OSError as error:
            raise GatewayError("staged review raster is unavailable") from error
        finally:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        if not payload or len(payload) > _MAX_RASTER_BYTES:
            raise GatewayError("staged review raster is invalid")
        return payload

    @staticmethod
    def _input_boundary_error(error: NativeGatewayError) -> GatewayInputError:
        """Map canonical invalid-data rejections to the public input error."""
        return GatewayInputError(error.message)

    def panel_review_input(
        self, project_id: str, expected_revision: int, panel_id: str
    ) -> VisualReviewRequest:
        row, storage_name, _root = self._row_parts(project_id)
        self._check_revision(cast(int, row["revision"]), expected_revision)
        staging_name = self._staging_output_name()
        try:
            data = self._data(
                self._call(
                    "review.panel_input",
                    {
                        "storage_name": storage_name,
                        "panel_id": panel_id,
                        "staging_output": staging_name,
                    },
                    timeout=120.0,
                )
            )
        except NativeUnavailableError:
            raise
        except (HandoffResultError, InputResourceLimitError):
            raise
        except NativeGatewayError as error:
            raise self._input_boundary_error(error) from error
        raster = self._read_staged(staging_name)
        context = data.get("context")
        check_ids = data.get("check_ids")
        subject_id = data.get("subject_id")
        if (
            not isinstance(context, dict)
            or not isinstance(check_ids, list)
            or not isinstance(subject_id, str)
        ):
            raise GatewayError("native gateway response is invalid")
        return VisualReviewRequest(
            "panel",
            subject_id,
            raster,
            context,
            tuple(str(item) for item in check_ids),
        )

    def publish_panel_review(
        self, project_id: str, expected_revision: int, panel_id: str, review: VisualReviewResult
    ) -> ProjectSnapshot:
        params = self._review_params(review)
        data, revision, root = self._mutation(
            project_id,
            expected_revision,
            "review.publish_panel",
            {"panel_id": panel_id, **params},
            timeout=300.0,
        )
        return self._snapshot_from_native(project_id, revision, root, data)

    def prepare_pages(self, project_id: str, expected_revision: int) -> ProjectSnapshot:
        try:
            data, revision, root = self._mutation(
                project_id,
                expected_revision,
                "pages.prepare",
                {},
                timeout=600.0,
            )
        except NativeUnavailableError:
            raise
        except (HandoffResultError, InputResourceLimitError):
            raise
        except NativeGatewayError as error:
            raise self._input_boundary_error(error) from error
        return self._snapshot_from_native(project_id, revision, root, data)

    def page_review_input(
        self, project_id: str, expected_revision: int, page_number: int
    ) -> VisualReviewRequest:
        row, storage_name, _root = self._row_parts(project_id)
        self._check_revision(cast(int, row["revision"]), expected_revision)
        staging_name = self._staging_output_name()
        try:
            data = self._data(
                self._call(
                    "review.page_input",
                    {
                        "storage_name": storage_name,
                        "page_number": page_number,
                        "staging_output": staging_name,
                    },
                    timeout=120.0,
                )
            )
        except NativeUnavailableError:
            raise
        except (HandoffResultError, InputResourceLimitError):
            raise
        except NativeGatewayError as error:
            raise self._input_boundary_error(error) from error
        raster = self._read_staged(staging_name)
        subject_id = data.get("subject_id")
        check_ids = data.get("subjective_check_ids")
        context = {
            "project_id": project_id,
            **{key: value for key, value in data.items() if key != "staging_output"},
        }
        if not isinstance(subject_id, str) or not isinstance(check_ids, list):
            raise GatewayError("native gateway response is invalid")
        return VisualReviewRequest(
            "page",
            subject_id,
            raster,
            context,
            tuple(str(item) for item in check_ids),
        )

    def publish_page_review(
        self, project_id: str, expected_revision: int, page_number: int, review: VisualReviewResult
    ) -> ProjectSnapshot:
        params = self._review_params(review)
        data, revision, root = self._mutation(
            project_id,
            expected_revision,
            "review.publish_page",
            {"page_number": page_number, **params},
            timeout=120.0,
        )
        return self._snapshot_from_native(project_id, revision, root, data)

    def finalize(self, project_id: str, expected_revision: int) -> tuple[ProjectSnapshot, Path]:
        try:
            data, revision, root = self._mutation(
                project_id,
                expected_revision,
                "project.finalize",
                {},
                timeout=600.0,
            )
        except NativeUnavailableError:
            raise
        except (HandoffResultError, InputResourceLimitError):
            raise
        except NativeGatewayError as error:
            raise self._input_boundary_error(error) from error
        relative = data.get("pdf_relative_path")
        if not isinstance(relative, str):
            raise GatewayError("native gateway response is invalid")
        snapshot = self._snapshot_from_native(project_id, revision, root, data)
        return snapshot, self._contained_file(root, relative)

    def export(
        self,
        project_id: str,
        expected_revision: int,
        formats: tuple[str, ...],
    ) -> Mapping[str, Path]:
        if not formats or len(set(formats)) != len(formats):
            raise GatewayInputError("export formats must be unique and non-empty")
        if not set(formats) <= {"archive", "pdf"}:
            raise GatewayInputError("unsupported project export format")
        row, storage_name, root = self._row_parts(project_id)
        revision = cast(int, row["revision"])
        self._check_revision(revision, expected_revision)
        data = self._data(
            self._call(
                "project.export",
                {
                    "storage_name": storage_name,
                    "formats": list(formats),
                    "export_dir_name": project_id,
                    "revision": revision,
                },
                timeout=600.0,
            )
        )
        state = data.get("engine_state")
        if isinstance(state, str):
            with self.database.transaction() as connection:
                self._reconcile_row(connection, project_id, state)
        outputs = data.get("outputs")
        if not isinstance(outputs, dict):
            raise GatewayError("native gateway response is invalid")
        result: dict[str, Path] = {}
        if "pdf" in formats:
            pdf = outputs.get("pdf")
            relative = pdf.get("relative_path") if isinstance(pdf, dict) else None
            if not isinstance(relative, str):
                raise GatewayError("project export did not return a PDF path")
            result["pdf"] = self._contained_file(root, relative)
        if "archive" in formats:
            archive = outputs.get("archive")
            relative = archive.get("export_relative_path") if isinstance(archive, dict) else None
            if not isinstance(relative, str):
                raise GatewayError("archive export did not return an output path")
            parts = relative.split("/")
            if len(parts) != 2:
                raise GatewayError("archive export path is invalid")
            result["archive"] = self._contained_file(self.exports_root, "/".join(parts))
        return result

    # -- generation service boundary ----------------------------------------------

    def committed_promotion(
        self,
        project_id: str,
        job_id: str,
        expected_checksum: str,
    ) -> tuple[Mapping[str, object] | None, int]:
        """Prove the canonical engine already retained this job's raster.

        Returns ``(details, current_revision)`` where ``details`` is the native
        receipt binding or ``None`` when no committed promotion exists.
        """
        row, storage_name, _root = self._row_parts(project_id)
        revision = cast(int, row["revision"])
        data = self._data(
            self._call(
                "handoff.committed_promotion",
                {
                    "storage_name": storage_name,
                    "job_id": job_id,
                    "expected_checksum": expected_checksum,
                },
            )
        )
        details = data.get("details")
        return (
            cast(Mapping[str, object], details) if isinstance(details, dict) else None,
            revision,
        )

    def agent_bindings(
        self, project_id: str, expected_revision: int | None = None
    ) -> Mapping[str, object] | None:
        """Return canonical handoff agent bindings for package issuance."""
        row, storage_name, _root = self._row_parts(project_id)
        revision = cast(int, row["revision"])
        self._check_revision(revision, expected_revision)
        data = self._data(self._call("handoff.inspect", {"storage_name": storage_name}))
        bindings = data.get("agent_bindings")
        if not isinstance(bindings, dict):
            return None
        return bindings
