"""Private, bounded S3 copies of evidence already captured by the ordinary runner."""

from contextlib import contextmanager
from contextvars import ContextVar
import base64
import hashlib
import json
import os
from pathlib import Path
import re
from stat import S_ISREG
from threading import Lock

from .failure_policy import ResearchControlError
from .session import bounded_timeout

PREFIX = "catalogue/capture-inputs/v1"
MAX_MEMBER_BYTES = 4 * 1024 * 1024
MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
MAX_ATTEMPTS_PER_INVOCATION = 8
MAX_ATTEMPTS_PER_PRODUCT_SUPPLIER = 2
STORAGE_BUDGET_SECONDS = 6
UNAVAILABLE_STATES = frozenset({"pending", "unconfigured", "limit", "incomplete", "no_budget", "unconfirmed", "transfer_unconfirmed"})
_remote_archive = ContextVar("capture_archive_control", default=None)
_SOURCE_PATH = re.compile(r"(?:captured_inputs|rendered_cards|http_cards|main_facts)/[a-f0-9]{32}\.json")


@contextmanager
def archive_control_session(transfer):
    """Bind the job's asynchronous handoff to native acquisition workers."""
    token = _remote_archive.set(transfer)
    try:
        yield
    finally:
        _remote_archive.reset(token)


def configured_archive(root: Path):
    """Route new captures to CONTROL when enabled, otherwise keep the legacy S3 writer."""
    from ..config import settings
    if settings.s3_capture_source_archive_via_control:
        return CaptureSourceArchive(root, None, "", transfer=_remote_archive.get())

    return configured_archive_writer(root)


def configured_archive_writer(root: Path):
    """Use the explicit S3 writer credentials on whichever service owns publication."""
    from .catalogue_storage import ScreenshotStorageConfigurationError, create_image_store

    try:
        transport = create_image_store(root, capture_archive=True)
    except ScreenshotStorageConfigurationError:
        return CaptureSourceArchive(root, None, "")
    return CaptureSourceArchive(root, transport.client, transport.bucket)


def _sha256(data: bytes) -> str:
    """Hash exact bytes before they become storage evidence."""
    return hashlib.sha256(data).hexdigest()


def _digest(value: object) -> bool:
    """Accept only SHA-256 values suitable for a content-addressed object."""
    return type(value) is str and re.fullmatch("[a-f0-9]{64}", value) is not None


def _object_key(job: str, operation: str, record_sha256: str) -> str:
    """Derive a private key from a job, operation and capture hash, never a URI."""
    if (not re.fullmatch("[a-f0-9]{12}", job) or not re.fullmatch("[a-f0-9]{32}", operation)
            or not _digest(record_sha256)):
        raise ValueError("capture_archive_binding")
    return f"{PREFIX}/{job}/{operation}/{record_sha256}.json"


def valid_receipt(receipt: object) -> bool:
    """Validate the closed journal status, including records without an available object."""
    if type(receipt) is not dict:
        return False
    status = receipt.get("status")
    if type(status) is not str:
        return False
    if status in UNAVAILABLE_STATES:
        return set(receipt) == {"status"}
    return (status == "stored" and set(receipt) == {"status", "bytes", "sha256"}
            and type(receipt["bytes"]) is int and 0 < receipt["bytes"] <= MAX_ARCHIVE_BYTES
            and _digest(receipt["sha256"]))


def _read_member(root: Path, ref: str, expected: str) -> bytes:
    """Read one scoped regular file without following a directory or file symlink."""
    if type(ref) is not str or not _SOURCE_PATH.fullmatch(ref) or not _digest(expected):
        raise ValueError("capture_archive_member_binding")
    directory, name = ref.split("/")
    fd = os.open(root / directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(child, "rb") as source:
            info = os.fstat(source.fileno())
            if not S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_MEMBER_BYTES:
                raise ValueError("capture_archive_member_size")
            data = source.read(MAX_MEMBER_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) != info.st_size or _sha256(data) != expected:
        raise ValueError("capture_archive_member_changed")
    return data


def _capture_facts(raw: bytes, reference: dict) -> dict:
    """Validate the snapshot wrapper and original URL/time binding."""
    record = json.loads(raw)
    payload = record["payload"]
    if (record["version"] != 1 or record["id"] != reference["card_id"]
            or reference["ref"] != f"captured_inputs/{record['id']}.json"
            or _sha256(raw) != reference["record_sha256"]
            or record["sha256"] != reference["snapshot_sha256"]
            or _sha256(payload.encode()) != record["sha256"]):
        raise ValueError("capture_archive_snapshot_changed")
    facts = json.loads(payload)
    if facts["url"] != reference["url"] or facts["captured_at"] != reference["captured_at"]:
        raise ValueError("capture_archive_source_changed")
    return facts


def _source_files(facts: dict, reference: dict, load) -> dict[str, bytes]:
    """Read the exact snapshot dependencies. No-price DOM may be linked only by its frame."""
    frame_refs = {}
    owner_refs = {}
    add_frame = frame_refs.setdefault
    if facts.get("main_facts"):
        frame = facts["main_facts"]
        add_frame(frame["ref"], frame["sha256"])
    for field, directory in (("http_source", "http_cards"), ("rendered_source", "rendered_cards")):
        owner = facts.get(field)
        if not owner:
            continue
        _add_owner(owner_refs, owner, directory)
        if owner.get("main_facts"):
            frame = owner["main_facts"]
            if add_frame(frame["ref"], frame["sha256"]) != frame["sha256"]:
                raise ValueError("capture_archive_frame_binding")

    members = {}
    for ref, expected in frame_refs.items():
        if not ref.startswith("main_facts/"):
            raise ValueError("capture_archive_frame_scope")
        contents = load(ref, expected)
        frame = _validate_dependency(contents, (expected, None), reference)
        if frame.get("rendered_source"):
            _add_owner(owner_refs, frame["rendered_source"], "rendered_cards")
        members[ref] = contents
    if not owner_refs:
        raise ValueError("capture_archive_owner_missing")
    for ref, hashes in owner_refs.items():
        contents = load(ref, hashes[0])
        _validate_dependency(contents, hashes, reference)
        members[ref] = contents
    return members


def _add_owner(owners: dict, owner: dict, directory: str) -> None:
    """Restrict owner references to native DOM paths and preserve independent hashes."""
    ref = owner["ref"]
    hashes = (owner["record_sha256"], owner["body_sha256"])
    if (type(ref) is not str or not ref.startswith(directory + "/")
            or not all(_digest(value) for value in hashes)
            or owners.setdefault(ref, hashes) != hashes):
        raise ValueError("capture_archive_owner_binding")


def _validate_dependency(data: bytes, hashes: tuple[str, str | None], reference: dict) -> dict:
    """Verify an owned body or frame without reinterpreting its quotation."""
    expected, body_hash = hashes
    if _sha256(data) != expected:
        raise ValueError("capture_archive_dependency_changed")
    record = json.loads(data)
    if record["observed_at"] != reference["captured_at"]:
        raise ValueError("capture_archive_observation_changed")
    if body_hash is not None:
        if (record["url"] != reference["url"] or record["body_sha256"] != body_hash
                or _sha256(base64.b64decode(record["body_base64"], validate=True)) != body_hash):
            raise ValueError("capture_archive_body_changed")
    elif record.get("role") != "main_card_facts" or record["document_url"] != reference["url"]:
        raise ValueError("capture_archive_frame_changed")
    return record


class CaptureSourceArchive:
    """Store a bounded set of verified capture files per acquisition invocation."""

    def __init__(self, root: Path, client, bucket: str, *, transfer=None):
        """Share one budget across the job's acquisition workers."""
        self.root = root.resolve()
        self.client = client
        self.bucket = bucket
        self.transfer = transfer
        self._attempts = 0
        self._attempts_by_product_supplier: dict[tuple[str, str], int] = {}
        self._lock = Lock()

    def retain(
        self, job: str, operation: str, reference: dict, *, product_id: str, supplier_host: str,
    ) -> dict:
        """Package validated source bytes for the configured archive transport.

        A CONTROL transfer only acknowledges admission to the runner-local send
        queue here. Legacy writes charge both attempt ceilings before preparation
        and return stored only after an acknowledged conditional S3 write.
        """
        if self.transfer is None:
            if self.client is None or not self.bucket:
                return {"status": "unconfigured"}
            if bounded_timeout(STORAGE_BUDGET_SECONDS) < STORAGE_BUDGET_SECONDS:
                return {"status": "no_budget"}
            scope = (product_id, supplier_host)
            with self._lock:
                attempts = self._attempts_by_product_supplier.get(scope, 0)
                if (self._attempts >= MAX_ATTEMPTS_PER_INVOCATION
                        or attempts >= MAX_ATTEMPTS_PER_PRODUCT_SUPPLIER):
                    return {"status": "limit"}
                self._attempts += 1
                self._attempts_by_product_supplier[scope] = attempts + 1
        else:
            bounded_timeout(0)
        try:
            key = _object_key(job, operation, reference["record_sha256"])
            capture = _read_member(self.root, reference["ref"], reference["record_sha256"])
            def local_member(ref, checksum):
                """Open a hash-pinned dependency in the existing capture cache."""
                return _read_member(self.root, ref, checksum)

            members = _source_files(_capture_facts(capture, reference), reference, local_member)
            members[reference["ref"]] = capture
            files = {ref: base64.b64encode(contents).decode("ascii") for ref, contents in members.items()}
            blob = json.dumps({"job": job, "operation": operation, "files": files},
                              separators=(",", ":"), sort_keys=True).encode("ascii")
            if len(blob) > MAX_ARCHIVE_BYTES:
                return {"status": "limit"}
        except (OSError, ValueError, TypeError, KeyError):
            return {"status": "incomplete"}
        if self.transfer is not None:
            accepted = self.transfer.enqueue(job, operation, reference, blob)
            return {"status": "transfer_unconfirmed" if accepted else "limit"}
        try:
            if bounded_timeout(STORAGE_BUDGET_SECONDS) < STORAGE_BUDGET_SECONDS:
                return {"status": "no_budget"}
            reply = self.client.put_object(Bucket=self.bucket, Key=key, Body=blob,
                ContentType="application/json", IfNoneMatch="*", Metadata={"sha256": _sha256(blob)})
            if reply.get("ResponseMetadata", {}).get("HTTPStatusCode") not in (200, 201, 204):
                return {"status": "unconfirmed"}
        except ResearchControlError:
            raise
        except Exception:
            # No automatic retry or ready reference after a missing acknowledgement.
            return {"status": "unconfirmed"}
        return {"status": "stored", "sha256": _sha256(blob), "bytes": len(blob)}

    def read(self, job: str, operation: str, reference: dict, receipt: dict) -> dict[str, bytes]:
        """Read verified bytes from a confirmed private object with no local-cache dependency."""
        if not valid_receipt(receipt) or receipt["status"] != "stored":
            raise ValueError("capture_archive_unconfirmed")
        if self.client is None or not self.bucket:
            raise ValueError("capture_archive_unconfigured")
        key = _object_key(job, operation, reference["record_sha256"])
        reply = self.client.get_object(Bucket=self.bucket, Key=key)
        stream = reply["Body"]
        try:
            length = reply.get("ContentLength")
            if type(length) is not int or length != receipt["bytes"]:
                raise ValueError("capture_archive_length")
            raw = stream.read(receipt["bytes"] + 1)
        finally:
            stream.close()
        if len(raw) != receipt["bytes"] or _sha256(raw) != receipt["sha256"]:
            raise ValueError("capture_archive_changed")
        return verified_members(raw, job, operation, reference)


def verified_members(raw: bytes, job: str, operation: str, reference: dict) -> dict[str, bytes]:
    """Verify the exact archive envelope and all capture dependencies without local cache."""
    data = json.loads(raw)
    if set(data) != {"job", "operation", "files"} or data["job"] != job or data["operation"] != operation:
        raise ValueError("capture_archive_binding")
    files = data["files"]
    capture = base64.b64decode(files[reference["ref"]], validate=True)
    def archived_member(ref, checksum):
        """Decode a declared member and verify its original record hash."""
        if not _SOURCE_PATH.fullmatch(ref):
            raise ValueError("capture_archive_member_binding")
        contents = base64.b64decode(files[ref], validate=True)
        if not 0 < len(contents) <= MAX_MEMBER_BYTES or _sha256(contents) != checksum:
            raise ValueError("capture_archive_member_changed")
        return contents

    result = _source_files(_capture_facts(capture, reference), reference, archived_member)
    result[reference["ref"]] = capture
    if set(files) != set(result):
        raise ValueError("capture_archive_dependencies")
    return result
