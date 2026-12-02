"""Transactional project records, an append-only event log and content-addressed files."""

import fcntl
import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from .models import Artifact, Event, Job, Project, SourceDocument, new_id, now


class ProjectBusy(RuntimeError):
    pass


def canonical(value) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class ProjectStore:
    def __init__(self, root: Path | str):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "locks").mkdir(exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, state_json TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id TEXT NOT NULL REFERENCES projects(id),
                    kind TEXT NOT NULL, at TEXT NOT NULL, payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_project ON events(project_id, sequence);
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.root / "projects.sqlite", timeout=10)
        db.execute("PRAGMA foreign_keys=ON")
        try:
            yield db
        finally:
            db.close()

    def path(self, relative: str) -> Path:
        target = (self.root / relative).resolve()
        if target == self.root or not target.is_relative_to(self.root):
            raise ValueError("File path escapes the project workspace")
        return target

    def get(self, project_id: str) -> Project:
        with self.connect() as db:
            row = db.execute("SELECT state_json FROM projects WHERE id=?", (project_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown project: {project_id}")
        return Project.model_validate_json(row[0])

    def list_projects(self) -> list[Project]:
        with self.connect() as db:
            return [
                Project.model_validate_json(row[0])
                for row in db.execute("SELECT state_json FROM projects ORDER BY rowid")
            ]

    def create(self, job: Job, base_dir: Path | None = None) -> Project:
        project_id = new_id()
        sources = []
        for source in job.sources:
            original = (base_dir or Path.cwd()) / source.path
            original = original.resolve(strict=True)
            if not original.is_file():
                raise ValueError(f"Source is not a file: {original}")
            content = original.read_bytes()
            digest = hashlib.sha256(content).hexdigest()
            suffix = original.suffix.lower()
            if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
                suffix = ".bin"
            relative = f"projects/{project_id}/sources/{digest}{suffix}"
            self._write(relative, content)
            sources.append(
                SourceDocument(
                    id=source.id,
                    original_name=original.name,
                    revision=source.revision,
                    path=relative,
                    sha256=digest,
                    size_bytes=len(content),
                )
            )
        project = Project(
            id=project_id,
            intent=job.intent,
            sources=sources,
            measurements={m.key: m for m in job.measurements},
            budget=job.budget,
            drawing_request=job.drawing_request,
            drawing_proposal=job.drawing_proposal,
        )
        with self.connect() as db, db:
            db.execute(
                "INSERT INTO projects VALUES (?, ?)", (project.id, project.model_dump_json())
            )
            db.execute(
                "INSERT INTO events(project_id,kind,at,payload_json) VALUES (?,?,?,?)",
                (project.id, "project.created", now(), project.model_dump_json()),
            )
        return project

    def update(
        self,
        project_id: str,
        kind: str,
        mutate: Callable[[Project], Project],
        payload: dict | None = None,
    ) -> Project:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT state_json FROM projects WHERE id=?", (project_id,)
                ).fetchone()
                if row is None:
                    raise KeyError(f"Unknown project: {project_id}")
                original = Project.model_validate_json(row[0])
                changed = mutate(original).model_copy(
                    update={"revision": original.revision + 1, "updated_at": now()}
                )
                # model_copy does not validate updates; revalidate every stored snapshot.
                changed = Project.model_validate_json(changed.model_dump_json())
                db.execute(
                    "UPDATE projects SET state_json=? WHERE id=?",
                    (changed.model_dump_json(), project_id),
                )
                db.execute(
                    "INSERT INTO events(project_id,kind,at,payload_json) VALUES (?,?,?,?)",
                    (project_id, kind, now(), canonical(payload or {})),
                )
                db.commit()
                return changed
            except BaseException:
                db.rollback()
                raise

    def events(self, project_id: str) -> list[Event]:
        self.get(project_id)
        with self.connect() as db:
            return [
                Event(
                    sequence=row[0],
                    project_id=project_id,
                    kind=row[1],
                    at=row[2],
                    payload=json.loads(row[3]),
                )
                for row in db.execute(
                    "SELECT sequence,kind,at,payload_json FROM events WHERE project_id=? ORDER BY sequence",
                    (project_id,),
                )
            ]

    @contextmanager
    def lock(self, project_id: str):
        # A kernel file lock is released if a local executor process dies. This
        # first implementation is single-host/POSIX, not a distributed job queue.
        self.get(project_id)
        if not re.fullmatch(r"[0-9a-f]{32}", project_id):
            raise ValueError("Invalid project identifier")
        with (self.root / "locks" / f"{project_id}.lock").open("a") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ProjectBusy(f"Project {project_id} is already executing") from exc
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def _write(self, relative: str, content: bytes):
        path = self.path(relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + "." + new_id() + ".tmp")
        try:
            temporary.write_bytes(content)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def write_artifact(
        self, project_id: str, task_id: str, input_hash: str, name: str, kind: str, value
    ) -> Artifact:
        content = (canonical(value) + "\n").encode()
        return self.write_blob(project_id, task_id, input_hash, name, kind, content)

    def write_blob(
        self, project_id: str, task_id: str, input_hash: str, name: str, kind: str, content: bytes
    ) -> Artifact:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}", name) or ".." in name:
            raise ValueError("Artifact name must be a simple file name")
        digest = hashlib.sha256(content).hexdigest()
        relative = f"projects/{project_id}/artifacts/{task_id}/{input_hash}/{digest}-{name}"
        self._write(relative, content)
        artifact_id = hashlib.sha256(
            f"{project_id}:{task_id}:{input_hash}:{name}:{digest}".encode()
        ).hexdigest()
        return Artifact(
            id=artifact_id,
            task_id=task_id,
            name=name,
            kind=kind,
            path=relative,
            sha256=digest,
            input_hash=input_hash,
        )

    def read_artifact(self, artifact: Artifact):
        return json.loads(self.read_blob(artifact))

    def read_blob(self, artifact: Artifact) -> bytes:
        path = self.path(artifact.path)
        if file_hash(path) != artifact.sha256:
            raise ValueError(f"Artifact checksum mismatch: {artifact.name}")
        return path.read_bytes()

    def verify_files(self, project: Project):
        for source in project.sources:
            if file_hash(self.path(source.path)) != source.sha256:
                raise ValueError(f"Source checksum mismatch: {source.id}")
        for state in project.tasks.values():
            if state.status == "succeeded" and state.outcome:
                for artifact in state.outcome.artifacts:
                    self.read_blob(artifact)
