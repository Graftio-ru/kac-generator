"""Publish only saved research reports after the owning worker has safely drained."""

from contextlib import closing, suppress
from dataclasses import dataclass
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile

from .runner_protocol import CATALOGUE_REFRESH_ACTOR, ORDINARY_CARD_CHECKPOINTS, canonical, command, digest, identifier, manifest

_REPORT_NAMES = {
    "supplier-research-summary.xlsx": "supplier-research-partial-summary.xlsx",
    "supplier-research-package.zip": "supplier-research-partial-package.zip",
}
_REPORT_TYPES = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/zip",
)
_ELIGIBLE = """
SELECT d.id, d.fence, d.sequence, d.input, d.request_sha, d.snapshot
FROM dispatch AS d
JOIN runner_drained_work AS proof ON proof.job=d.id AND proof.fence=d.fence
LEFT JOIN runner_lease_reports AS report ON report.job=d.id
WHERE d.state='uncertain' AND d.outcome='runner_lease_lost'
  AND d.cancel=0 AND d.source_seal=? AND (d.lease<=? OR d.deadline<=?)
  AND d.snapshot IS NOT NULL AND (d.manifest IS NULL OR d.manifest='[]')
  AND d.actor IS NOT ?
  AND report.job IS NULL
  AND EXISTS (SELECT 1 FROM lifecycle WHERE singleton=1 AND phase='STOPPED' AND action='stop')
  AND NOT EXISTS (SELECT 1 FROM dispatch WHERE state IN ('claimed','started'))
"""


@dataclass(frozen=True)
class DrainedCheckpoint:
    """Bind the recovery to the exact persisted request and checkpoint bytes."""

    job: str
    fence: int
    sequence: int
    request: str
    request_sha: str
    snapshot: str


def _next_checkpoint(control):
    """Read a single eligible checkpoint without acquiring the writer lock."""
    with closing(sqlite3.connect(control.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=4)) as database:
        now = control.clock()
        row = database.execute(
            _ELIGIBLE + " ORDER BY d.rowid LIMIT 1", (control.seal, now, now, CATALOGUE_REFRESH_ACTOR)
        ).fetchone()
    return DrainedCheckpoint(*row) if row else None


def _eligible_snapshot(checkpoint):
    """Decode only current, bound research input and its last saved snapshot."""
    identifier(checkpoint.job)
    request = json.loads(checkpoint.request)
    from .runner_protocol import SELECTED_CARD_PHOTO

    if digest(request) != checkpoint.request_sha or command(request)["kind"] not in {"research", SELECTED_CARD_PHOTO}:
        raise ValueError("unbound_recovery_request")
    snapshot = json.loads(checkpoint.snapshot)
    if type(snapshot) is not dict or snapshot.get("job_id") != checkpoint.job:
        raise ValueError("unbound_recovery_snapshot")
    return request, snapshot


def _report_blobs(files):
    """Prepare exactly two bounded, separately named recovery downloads."""
    if len(files) != 2 or tuple(content_type for _, content_type, _ in files) != _REPORT_TYPES:
        raise ValueError("bad_recovery_report_pair")
    entries = []
    blobs = []
    for name, content_type, content in files:
        if type(content) is not bytes or not content:
            raise ValueError("bad_recovery_report_bytes")
        target = _REPORT_NAMES.get(name, name)
        if target not in _REPORT_NAMES.values():
            raise ValueError("bad_recovery_report_name")
        entries.append(dict(name=target, content_type=content_type, bytes=len(content),
                            sha256=sha256(content).hexdigest()))
        blobs.append(content)
    if [entry["name"] for entry in entries] != list(_REPORT_NAMES.values()):
        raise ValueError("bad_recovery_report_order")
    return manifest(entries), blobs


def _write_file(folder, checksum, raw):
    """Store immutable bytes atomically and return the new path, if created."""
    destination = folder / checksum
    if destination.is_symlink():
        raise ValueError("unsafe_recovery_report_path")
    if destination.exists():
        if destination.stat().st_size != len(raw) or destination.read_bytes() != raw:
            raise ValueError("recovery_report_content_conflict")
        return None
    name = None
    try:
        with NamedTemporaryFile(dir=folder, prefix=".recovery-", delete=False) as stream:
            name = Path(stream.name)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, destination)
    finally:
        if name is not None:
            with suppress(FileNotFoundError):
                name.unlink()
    return destination


def _publish(control, checkpoint, entries, blobs):
    """Register the exact pair in one transaction without changing execution state."""
    with control.tx() as database:
        now = control.clock()
        row = database.execute(
            _ELIGIBLE + " AND d.id=?", (control.seal, now, now, CATALOGUE_REFRESH_ACTOR, checkpoint.job)
        ).fetchone()
        if not row or DrainedCheckpoint(*row) != checkpoint:
            return False
        status = "ready" if entries else "unavailable"
        if entries:
            names = (entries[0]["name"], entries[1]["name"])
            conflict = database.execute(
                "SELECT 1 FROM artifacts WHERE job=? AND name IN (?,?)", (checkpoint.job, *names)
            ).fetchone()
            if conflict:
                entries = []
                status = "unavailable"
        if entries:
            directory = control.root / "artifacts" / checkpoint.job
            if directory.parent.is_symlink() or directory.is_symlink():
                raise ValueError("unsafe_recovery_report_directory")
            directory.mkdir(parents=True, exist_ok=True)
            created = []
            try:
                for entry, raw in zip(entries, blobs):
                    path = _write_file(directory, entry["sha256"], raw)
                    if path is not None:
                        created.append(path)
                    database.execute(
                        "INSERT INTO artifacts(job,name,payload) VALUES (?,?,?)",
                        (checkpoint.job, entry["name"], canonical(entry).decode()),
                    )
                descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
                database.execute(
                    "UPDATE dispatch SET manifest=? WHERE id=?",
                    (canonical(entries).decode(), checkpoint.job),
                )
            except Exception:
                for path in created:
                    path.unlink(missing_ok=True)
                raise
        database.execute(
            "INSERT INTO runner_lease_reports(job,fence,sequence,status) VALUES (?,?,?,?)",
            (checkpoint.job, checkpoint.fence, checkpoint.sequence, status),
        )
        return True


def recover_drained_report(control):
    """Build at most one saved pair for an expired, drained job with runner off."""
    with (control.root / ".lease-report.lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        checkpoint = _next_checkpoint(control)
        if checkpoint is None:
            return
        from .runner_saved_reports import build_lease_loss_reports

        try:
            request, snapshot = _eligible_snapshot(checkpoint)
            report_authority = {'fence': checkpoint.fence} if ORDINARY_CARD_CHECKPOINTS in snapshot else {}
            entries, blobs = _report_blobs(build_lease_loss_reports(request, snapshot, **report_authority))
        except (ValueError, TypeError, KeyError, OverflowError):
            _publish(control, checkpoint, [], [])
            return
        _publish(control, checkpoint, entries, blobs)
