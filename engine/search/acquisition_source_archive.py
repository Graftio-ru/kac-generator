"""Private, bounded S3 copies of evidence already captured by the ordinary runner."""

from contextlib import contextmanager
from contextvars import ContextVar
import base64
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
from stat import S_ISREG
from threading import Lock
from typing import Literal

from .failure_policy import ResearchControlError
from .session import bounded_timeout

# Keep object keys and receipts compatible with historical envelopes.
PREFIX = "catalogue/capture-inputs/v1"
ARCHIVE_VERSION = 2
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


def _json_object(raw: bytes | str) -> dict:
    """Decode bounded capture metadata and refuse structurally invalid input."""
    try:
        value = json.loads(raw)
    except RecursionError as error:
        raise ValueError("capture_archive_structure") from error
    if type(value) is not dict:
        raise ValueError("capture_archive_structure")
    return value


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


def _member_limit(ref: str) -> int:
    """Apply the smaller seller cap only to an exact allowlisted content path."""
    if type(ref) is str and _SOURCE_PATH.fullmatch(ref):
        return MAX_MEMBER_BYTES
    if type(ref) is str and re.fullmatch(r"seller_references/[a-f0-9]{64}\.json", ref):
        from .whitelist import SELLER_REFERENCE_MAX_BYTES

        return SELLER_REFERENCE_MAX_BYTES
    raise ValueError("capture_archive_member_binding")


def _read_member(root: Path, ref: str, expected: str) -> bytes:
    """Read one scoped regular file without following a directory or file symlink."""
    limit = _member_limit(ref)
    if not _digest(expected):
        raise ValueError("capture_archive_member_binding")
    directory, name = ref.split("/")
    fd = os.open(root / directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(child, "rb") as source:
            info = os.fstat(source.fileno())
            if not S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
                raise ValueError("capture_archive_member_size")
            data = source.read(limit + 1)
    finally:
        os.close(fd)
    if len(data) != info.st_size or _sha256(data) != expected:
        raise ValueError("capture_archive_member_changed")
    return data


def _capture_facts(raw: bytes, reference: dict) -> dict:
    """Validate the snapshot wrapper and original URL/time binding."""
    record = _json_object(raw)
    payload = record["payload"]
    if (type(payload) is not str or type(record["version"]) is not int
            or record["version"] != 1 or record["id"] != reference["card_id"]
            or reference["ref"] != f"captured_inputs/{record['id']}.json"
            or _sha256(raw) != reference["record_sha256"]
            or record["sha256"] != reference["snapshot_sha256"]
            or _sha256(payload.encode()) != record["sha256"]):
        raise ValueError("capture_archive_snapshot_changed")
    facts = _json_object(payload)
    if (facts["url"] != reference["url"]
            or type(facts["captured_at"]) is not type(reference["captured_at"])
            or facts["captured_at"] != reference["captured_at"]):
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


def _seller_member(facts: dict, load) -> tuple[str, bytes]:
    """Accept only the frozen record explicitly bound to these captured input bytes."""
    from .whitelist import decode_seller_reference, seller_reference_path

    claim = facts.get("seller_reference_snapshot")
    path = seller_reference_path(claim)
    checksum = claim["record_sha256"]
    if path != f"seller_references/{checksum}.json":
        raise ValueError("capture_archive_seller_binding")
    raw = load(path, checksum)
    decode_seller_reference(raw, claim, facts["url"], facts["captured_at"])
    return path, raw


@dataclass(frozen=True)
class CaptureReplay:
    """Verified native files and seller context ready for an isolated diagnostic cache."""

    files: dict[str, bytes]
    seller_reference_status: Literal["legacy_unbound", "frozen_absent", "frozen_present"]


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
    record = _json_object(data)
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

            facts = _capture_facts(capture, reference)
            members = _source_files(facts, reference, local_member)
            seller_path, seller_record = _seller_member(facts, local_member)
            members[seller_path] = seller_record
            members[reference["ref"]] = capture
            files = {ref: base64.b64encode(contents).decode("ascii") for ref, contents in members.items()}
            blob = json.dumps({"version": ARCHIVE_VERSION, "job": job, "operation": operation, "files": files},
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


    def read_for_replay(self, job: str, operation: str, reference: dict, receipt: dict) -> CaptureReplay:
        """Return material for a disposable cache without writing it or consulting today's supplier list."""
        files = self.read(job, operation, reference, receipt)
        facts = _capture_facts(files[reference["ref"]], reference)
        claim = facts.get("seller_reference_snapshot")
        if (type(claim) is not dict or not isinstance(claim.get("ref"), str)
                or not claim["ref"].startswith("seller_references/") or claim["ref"] not in files):
            return CaptureReplay(files, "legacy_unbound")

        from ..requisites.supplier import _seller_json
        from .whitelist import decode_seller_reference, seller_reference_context_path

        url, captured_at = facts["url"], facts["captured_at"]
        source = decode_seller_reference(files[claim["ref"]], claim, url, captured_at)
        index = seller_reference_context_path(url, captured_at)
        files[index] = _seller_json(claim).encode()
        return CaptureReplay(files, "frozen_absent" if source is None else "frozen_present")


def verified_members(
    raw: bytes, job: str, operation: str, reference: dict, *, require_current: bool = False,
) -> dict[str, bytes]:
    """Verify legacy objects for reads and require seller-complete envelopes for new transfers."""
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_ARCHIVE_BYTES:
        raise ValueError("capture_archive_length")
    data = _json_object(raw)
    fields = {"job", "operation", "files"}
    if (data.get("job") != job or data.get("operation") != operation
            or type(data.get("files")) is not dict):
        raise ValueError("capture_archive_binding")
    if set(data) == fields:
        if require_current:
            raise ValueError("capture_archive_version")
        current = False
    elif (set(data) == fields | {"version"} and type(data["version"]) is int
          and data["version"] == ARCHIVE_VERSION):
        current = True
    else:
        raise ValueError("capture_archive_version")
    files = data["files"]

    def archived_member(ref, checksum):
        """Decode one closed-schema member and verify its original content hash."""
        limit = _member_limit(ref)
        encoded = files[ref]
        if type(encoded) is not str or len(encoded) > 4 * ((limit + 2) // 3):
            raise ValueError("capture_archive_member_size")
        contents = base64.b64decode(encoded, validate=True)
        if not 0 < len(contents) <= limit or _sha256(contents) != checksum:
            raise ValueError("capture_archive_member_changed")
        return contents

    capture = archived_member(reference["ref"], reference["record_sha256"])
    facts = _capture_facts(capture, reference)
    result = _source_files(facts, reference, archived_member)
    if current:
        seller_path, seller_record = _seller_member(facts, archived_member)
        result[seller_path] = seller_record
    result[reference["ref"]] = capture
    if set(files) != set(result):
        raise ValueError("capture_archive_dependencies")
    return result
