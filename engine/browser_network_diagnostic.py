"""Private, one-navigation NetLog lifecycle; never expose or persist raw trace bytes.

The caller owns one diagnostic Browser instance. Only the closed summary crosses
CONTROL; Chromium's private tmpfs trace is removed after browser shutdown.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import time

from .browser_netlog_summary import MAX_BYTES, classify, receipt, validate


class NetworkDiagnostic:
    """Observe one native goto without changing its settings or recovery behavior."""

    def __init__(self, *, expected_url: str | None = None) -> None:
        """Initialize an inactive observer, optionally pinned to one admitted target URL."""
        self.expected_url = expected_url
        self.directory: Path | None = None
        self.path: Path | None = None
        self.loaded = False
        self.context_confirmed = False
        self.started: int | None = None
        self.cutoff: int | None = None
        self.url: str | None = None
        self.outcome = 'stopped'
        self.phase = 'not_started'
        self.navigation_count = 0
        self.incompatible = False
        self.summary: dict | None = None

    def launch_args(self) -> list[str]:
        """Allocate private Linux tmpfs output or fail closed before any supplier wire."""
        root = Path('/dev/shm')
        if sys.platform != 'linux' or root.parent.is_symlink() or root.is_symlink() or not root.is_dir() or self.directory is not None:
            raise ValueError('network_diagnostic_tmpfs_unavailable')
        # Linux tmpfs magic, checked without launching a process or inspecting mounts.
        import ctypes
        buffer = ctypes.create_string_buffer(256)
        if ctypes.CDLL(None, use_errno=True).statfs(bytes(root), buffer) != 0:
            raise ValueError('network_diagnostic_tmpfs_unavailable')
        if int.from_bytes(buffer.raw[:ctypes.sizeof(ctypes.c_long)], byteorder='little') != 0x01021994:
            raise ValueError('network_diagnostic_tmpfs_unavailable')
        self.directory = Path(tempfile.mkdtemp(prefix='kac-netlog-', dir=root))
        os.chmod(self.directory, 0o700)
        self.path = self.directory / 'trace.json'
        self.phase = 'browser_start'
        return [f'--log-net-log={self.path}', '--net-log-capture-mode=Default', '--net-log-max-size-mb=8']

    def context_ready(self, loaded: bool) -> None:
        """Record that successful context creation actually applied the saved-state file."""
        self.loaded = loaded
        self.context_confirmed = True
        self.phase = 'context_ready'

    def begin(self, url: str, timeout_ms: int, *, compatible: bool) -> None:
        """Pin the actual native timeout and clock immediately before the single goto."""
        self.navigation_count += 1
        if not compatible:
            # A separate persistent context did not apply this Browser storage-state file.
            self.loaded = False
        self.incompatible |= (
            not compatible or not self.context_confirmed or self.navigation_count != 1
            or (self.expected_url is not None and url != self.expected_url)
        )
        self.url = url
        self.started = int(time.monotonic() * 1000)
        self.cutoff = self.started + min(timeout_ms, 30000)
        self.phase = 'navigation'

    def freeze(self, outcome: str) -> None:
        """Freeze attribution before any recovery, detach, or page/browser cleanup."""
        if self.started is not None and self.cutoff is not None:
            self.cutoff = max(self.started, min(self.cutoff, int(time.monotonic() * 1000)))
            self.outcome = outcome
            self.phase = 'navigation_returned'

    def finish(self, *, shutdown_confirmed: bool) -> None:
        """Reduce a closed bounded trace and always remove it; never mask capture failures."""
        try:
            elapsed = 0 if self.started is None or self.cutoff is None else self.cutoff - self.started
            reduced = receipt(self.outcome, elapsed, reason='invalid_trace')
            if shutdown_confirmed and self.path is not None and not self.incompatible and self.navigation_count == 1:
                info = self.path.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_size <= MAX_BYTES:
                    with self.path.open('rb') as stream:
                        raw = stream.read(MAX_BYTES + 1)
                    reduced = classify(raw, self.url, self.started, self.cutoff, self.outcome)
            usable = (shutdown_confirmed and not self.incompatible and self.navigation_count == 1
                      and reduced['reason'] not in {'invalid_trace', 'clock_unverified', 'no_unique_request'})
            self.summary = dict(reduced, storage_state_loaded=self.loaded, phase=self.phase,
                                availability='observed' if usable else 'unavailable')
            if not usable:
                self.summary.update(receipt(self.outcome, elapsed, reason='invalid_trace'))
        except Exception:
            self.summary = dict(receipt(self.outcome, 0, reason='invalid_trace'),
                                storage_state_loaded=self.loaded, phase=self.phase, availability='unavailable')
        finally:
            try:
                if self.directory is not None:
                    shutil.rmtree(self.directory)
            except OSError:
                # Refuse a diagnostic receipt when private cleanup cannot be confirmed.
                self.summary = dict(receipt(self.outcome, 0, reason='invalid_trace'),
                                    storage_state_loaded=self.loaded, phase=self.phase,
                                    availability='cleanup_unconfirmed')

    def result(self, job: str, operation: str) -> dict | None:
        """Bind only a validated safe summary to the already nominated job and operation."""
        if self.summary is None:
            return None
        return validate_diagnostic(dict(self.summary, job_id=job, operation_id=operation))


def validate_diagnostic(value: object) -> dict:
    """Reject unknown fields/enums and unsafe identifiers at the CONTROL boundary."""
    from .runner_protocol import identifier
    if type(value) is not dict or set(value) != {
        'version', 'outcome', 'route', 'stage', 'state', 'reason', 'elapsed_ms',
        'storage_state_loaded', 'phase', 'job_id', 'operation_id', 'availability',
    }:
        raise ValueError('network_diagnostic_invalid')
    if any(type(value[key]) is not str for key in ('outcome', 'route', 'stage', 'state', 'reason', 'phase', 'availability')):
        raise ValueError('network_diagnostic_invalid')
    validate({key: value[key] for key in ('version', 'outcome', 'route', 'stage', 'state', 'reason', 'elapsed_ms')})
    identifier(value['job_id'])
    import re
    if (type(value['operation_id']) is not str or not re.fullmatch('[a-f0-9]{32}', value['operation_id'])
            or type(value['storage_state_loaded']) is not bool
            or value['availability'] not in {'observed', 'unavailable', 'cleanup_unconfirmed'}
            or value['phase'] not in {'not_started', 'browser_start', 'context_ready', 'navigation', 'navigation_returned'}):
        raise ValueError('network_diagnostic_invalid')
    if value['phase'] in {'not_started', 'browser_start', 'context_ready'} and (value['elapsed_ms'] != 0 or value['outcome'] != 'stopped'):
        raise ValueError('network_diagnostic_invalid')
    if (value['phase'] != 'navigation_returned' or value['availability'] != 'observed') and (
            value['stage'] != 'unknown' or value['state'] != 'unknown' or value['route'] != 'unknown'
            or value['reason'] != 'invalid_trace'):
        raise ValueError('network_diagnostic_invalid')
    return value.copy()
