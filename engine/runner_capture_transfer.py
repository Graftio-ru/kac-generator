"""Asynchronous transfer of immutable runner captures to the durable CONTROL queue."""

from contextlib import suppress
from hashlib import sha256
import os
import re
import sqlite3
from pathlib import Path
from queue import Empty, Full, Queue
from tempfile import NamedTemporaryFile
from threading import BoundedSemaphore, Event, Lock, Thread
from time import time

from .runner_control import DispatchError
from .search.acquisition_source_archive import MAX_ARCHIVE_BYTES, _object_key, verified_members

MAX_CONTROL_PENDING = 64
MAX_RUNNER_PENDING = 4
POLL_SECONDS = 2
RETRY_SECONDS = 60
MAX_RETRY_EXPONENT = 6


class RunnerCaptureTransfer:
    """Bound the optional sender independently from native acquisition and lease RPCs."""

    def __init__(self, client, job, token, fence):
        """Keep this job's live credentials solely in the sender process."""
        self.client, self.job, self.token, self.fence = client, job, token, fence
        self.pending = Queue(maxsize=MAX_RUNNER_PENDING)
        self.stop = Event()
        self.sender = Thread(target=self._send, name="runner-capture-transfer", daemon=True)
        self.sender.start()

    def enqueue(self, job, operation, reference, raw):
        """Queue one capture without waiting; true means only runner-local acceptance."""
        if job != self.job or self.stop.is_set():
            return False
        try:
            self.pending.put_nowait((operation, reference.copy(), raw))
        except Full:
            return False
        return True

    def _send(self):
        """Use a single bounded request per capture and never repeat a lost ACK."""
        while not self.stop.is_set():
            try:
                operation, reference, raw = self.pending.get(timeout=0.2)
            except Empty:
                continue
            if self.stop.is_set():
                break
            with suppress(Exception):
                self.client.put_capture_source(
                    self.job, self.token, self.fence, operation, reference, raw
                )

    def close(self):
        """Stop admitting sends immediately; never make native reports wait for a request."""
        self.stop.set()
        while True:
            try:
                self.pending.get_nowait()
            except Empty:
                return


class ControlCaptureSpool:
    """Keep the bytes outside the dispatch transaction and register a short fenced receipt."""

    def __init__(self, root: Path):
        """Use one protected subdirectory and bound the concurrent staging work."""
        self.root = root
        self.staging = BoundedSemaphore(2)
        self.allocate = Lock()

    def recover(self, store):
        """Remove unregistered or uploaded spool blobs before the single web process accepts traffic."""
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        pending = store.capture_spool_filenames()
        for path in self.root.iterdir():
            if re.fullmatch(r"capture-[a-z0-9_]+\.blob", path.name) and path.name not in pending:
                path.unlink()

    def accept(self, store, job, token, fence, operation, reference, checksum, raw):
        """Validate, sync the blob, then let CONTROL atomically acknowledge its owned reference."""
        if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_ARCHIVE_BYTES:
            raise ValueError("capture_archive_length")
        if sha256(raw).hexdigest() != checksum:
            raise ValueError("capture_archive_changed")
        key = _object_key(job, operation, reference["record_sha256"])
        verified_members(raw, job, operation, reference, require_current=True)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.allocate:
            if sum(1 for _ in self.root.glob("capture-*.blob")) >= MAX_CONTROL_PENDING + 2:
                raise DispatchError("runner_capture_spool_full")
            output = NamedTemporaryFile(dir=self.root, prefix="capture-", suffix=".blob", delete=False)
        with output:
            path = Path(output.name)
            try:
                output.write(raw)
                output.flush()
                os.fsync(output.fileno())
                directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
        try:
            created = store.register_capture_source(job, token, fence, operation, key,
                                                    checksum, len(raw), path.name,
                                                    limit=MAX_CONTROL_PENDING)
        except DispatchError:
            path.unlink(missing_ok=True)
            raise
        # An uncertain registration exception leaves the file recoverable.
        if not created:
            path.unlink(missing_ok=True)
        return {"accepted": True, "sha256": checksum}

    def upload_one(self, store, client, bucket, *, now=time):
        """Publish one ready blob, reconciling a possibly committed PUT before a later retry."""
        item = store.next_capture_source(now())
        if item is None:
            return False
        key, checksum = item["object_key"], item["sha256"]
        retry_delay = RETRY_SECONDS * 2 ** min(item["attempts"], MAX_RETRY_EXPONENT)
        path = self.root / item["filename"]
        try:
            with path.open("rb") as source:
                raw = source.read(item["size"] + 1)
            if len(raw) != item["size"] or sha256(raw).hexdigest() != checksum:
                raise ValueError("capture_archive_spool_changed")
        except (FileNotFoundError, ValueError):
            path.unlink(missing_ok=True)
            store.lose_capture_source(key)
            return True
        except OSError:
            store.defer_capture_source(key, now() + retry_delay, "spool_unavailable")
            return True
        try:
            response = client.put_object(Bucket=bucket, Key=key, Body=raw,
                                         ContentType="application/json", IfNoneMatch="*",
                                         Metadata={"sha256": checksum})
            stored = response.get("ResponseMetadata", {}).get("HTTPStatusCode") in (200, 201, 204)
        except Exception:
            stored = self._object_matches(client, bucket, key, checksum, item["size"])
        if stored:
            store.finish_capture_source(key)
            path.unlink(missing_ok=True)
        else:
            store.defer_capture_source(key, now() + retry_delay, "s3_unconfirmed")
        return True

    @staticmethod
    def _object_matches(client, bucket, key, checksum, size):
        """Verify exact immutable bytes after a lost or precondition-rejected reply."""
        try:
            response = client.get_object(Bucket=bucket, Key=key)
            body = response["Body"]
            try:
                raw = body.read(size + 1)
            finally:
                body.close()
            return len(raw) == size and sha256(raw).hexdigest() == checksum
        except Exception:
            return False


def work_capture_spool(spool, store, client, bucket, stop):
    """Resume persisted CONTROL work at startup without runner or dispatch ownership."""
    while not stop.is_set():
        worked = False
        try:
            worked = spool.upload_one(store, client, bucket)
        except (OSError, ValueError, sqlite3.OperationalError):
            pass
        if not worked:
            stop.wait(POLL_SECONDS)
