# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Check and certify package-owned setup without knowing the dependency graph."""

from __future__ import annotations

import fcntl
import json
import os
import sys
import tempfile
import threading
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from packaging.version import InvalidVersion, Version

from .api_errors import ApiError
from .fs import ensure_dir
from .paths import _platform_state_base

_setup_mutex = threading.RLock()
_setup_fd: int | None = None
_SETUP_LOCK_NAME = "setup.lock"
_SETUP_BUSY = "Another setup operation is already running. Retry after it finishes."
_RECEIPT_COMPONENT = "receipt"
_NOT_SET_UP = "not set up yet"
_downgrade_permit: ContextVar[_DowngradePermit | None] = ContextVar(
    "downgrade_permit", default=None
)


@dataclass
class _DowngradePermit:
    """Authorize one live setup scope in its owning process and thread."""

    owner: tuple[int, int]
    active: bool = True


@contextmanager
def setup_lock(*, allow_downgrade: bool = False) -> Iterator[None]:
    """Serialize setup mutations across packages, processes, and threads.

    Hold this around preflight, artifact changes, and receipt writes. Nested
    calls in the owning thread share the lock; competing callers fail with
    [`SetupRequiredError`][terok_util.setup.SetupRequiredError].

    Args:
        allow_downgrade: Authorize setup to replace newer receipts in this
            scope. Nested setup calls inherit permission. Readiness checks
            still reject unrepaired setup; state compatibility is not guaranteed.
    """
    with _hold_setup_lock():
        owner = (os.getpid(), threading.get_ident())
        permit = _DowngradePermit(owner) if allow_downgrade or _downgrade_allowed() else None
        token = _downgrade_permit.set(permit)
        try:
            yield
        finally:
            if permit is not None:
                permit.active = False
            if os.getpid() == owner[0]:
                _downgrade_permit.reset(token)


def _downgrade_allowed() -> bool:
    """Reject inherited permits after their scope ends or outside their owner."""
    permit = _downgrade_permit.get()
    return bool(permit and permit.active and permit.owner == (os.getpid(), threading.get_ident()))


@contextmanager
def _hold_setup_lock() -> Iterator[None]:
    """Keep setup exclusion independent of the caller's downgrade policy."""
    global _setup_fd
    mutex, process = _setup_mutex, os.getpid()
    if not mutex.acquire(blocking=False):
        raise SetupRequiredError(_SETUP_BUSY)
    try:
        if _setup_fd is not None:
            yield
            return
        # Global hooks share one lock even across runtime sessions and state-root overrides.
        path = _platform_state_base() / _SETUP_LOCK_NAME
        ensure_dir(path.parent, mode=0o700)
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SetupRequiredError(_SETUP_BUSY) from exc
            _setup_fd = descriptor
            yield
        finally:
            if os.getpid() == process:
                _setup_fd = None
                os.close(descriptor)
    finally:
        if os.getpid() == process:
            mutex.release()


def _reset_setup_lock_after_fork() -> None:
    """A forked child must neither inherit ownership nor retain the parent's lock."""
    global _setup_mutex, _setup_fd
    if _setup_fd is not None:
        os.close(_setup_fd)
    _setup_fd = None
    _setup_mutex = threading.RLock()
    _downgrade_permit.set(None)


os.register_at_fork(after_in_child=_reset_setup_lock_after_fork)


class SetupStatus(StrEnum):
    """Whether installed setup can be used by the running package."""

    READY = "ready"
    MISSING = "missing"
    STALE = "stale"
    DOWNGRADE = "downgrade"
    INVALID = "invalid"


@dataclass(frozen=True)
class SetupCheck:
    """One owner's setup result, composable with checks from its dependencies."""

    owner: str
    component: str
    status: SetupStatus
    diagnostic: str = ""


@dataclass(frozen=True)
class SetupReceipt:
    """Certify one owner's version and setup inputs in an atomic JSON receipt.

    Owners preflight their full dependency closure before changing artifacts,
    clear their receipt immediately before their own writes, and write it only
    after verification succeeds, holding [`setup_lock`][terok_util.setup.setup_lock]
    across the whole transition. A receipt never certifies child packages.
    """

    path: Path
    owner: str
    version: str
    inputs: Mapping[str, str]

    def check(self) -> SetupCheck:
        """Compare the receipt with the current owner, version, and setup inputs."""
        try:
            stored = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self._result(SetupStatus.MISSING, "Setup receipt is missing")
        except (OSError, ValueError):
            return self._result(SetupStatus.INVALID, "Setup receipt cannot be read")
        if not _valid_receipt(stored) or stored["owner"] != self.owner:
            return self._result(SetupStatus.INVALID, "Setup receipt has an invalid owner or format")
        try:
            installed, current = Version(stored["version"]), Version(self.version)
        except InvalidVersion:
            return self._result(SetupStatus.INVALID, "Setup receipt version is invalid")
        if installed > current:
            return self._result(
                SetupStatus.DOWNGRADE,
                f"Setup belongs to newer {self.owner} {installed}; running {current}",
            )
        if installed != current or stored["inputs"] != self.inputs:
            return self._result(SetupStatus.STALE, "Setup version or inputs changed")
        return self._result(SetupStatus.READY)

    def clear(self) -> None:
        """Invalidate this owner's receipt, refusing an unsupported downgrade."""
        require_no_downgrade([self.check()])
        self.path.unlink(missing_ok=True)

    def write(self) -> None:
        """Atomically certify successful setup, refusing an unsupported downgrade."""
        require_no_downgrade([self.check()])
        receipt = {"owner": self.owner, "version": self.version, "inputs": dict(self.inputs)}
        if not _valid_receipt(receipt):
            raise ValueError("Setup receipt requires a string owner, version, and inputs")
        Version(self.version)
        ensure_dir(self.path.parent)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            try:
                json.dump(receipt, stream, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.replace(temporary, self.path)
            finally:
                temporary.unlink(missing_ok=True)

    def _result(self, status: SetupStatus, diagnostic: str = "") -> SetupCheck:
        """Label a receipt check with its owner."""
        return SetupCheck(self.owner, _RECEIPT_COMPONENT, status, diagnostic)


def setup_status(checks: Iterable[SetupCheck]) -> SetupStatus:
    """Summarize checks, prioritizing unsupported downgrades over repairable setup."""
    statuses = {check.status for check in checks}
    return next(
        (
            status
            for status in (
                SetupStatus.DOWNGRADE,
                SetupStatus.INVALID,
                SetupStatus.MISSING,
                SetupStatus.STALE,
            )
            if status in statuses
        ),
        SetupStatus.READY,
    )


def require_no_downgrade(checks: Iterable[SetupCheck]) -> None:
    """Reject newer setup unless the current setup scope explicitly permits it."""
    if not _downgrade_allowed():
        _reject_downgrades(checks)


def _reject_downgrades(checks: Iterable[SetupCheck]) -> None:
    """Reject newer setup without consulting mutation-only authorization."""
    downgrades = [check for check in checks if check.status == SetupStatus.DOWNGRADE]
    if downgrades:
        raise SetupDowngradeError(
            _diagnostics(downgrades) + ". Downgrade requires explicit setup authorization."
        )


def require_setup(checks: Iterable[SetupCheck]) -> None:
    """Require all checks to be ready, using typed errors instead of process exits.

    An owner whose receipt is missing has no setup at all — never run, or
    cleared by a run that did not complete — so its other components can
    say nothing a first-time user acts on.  Such an owner is reported as
    that one fact, and the hint asks to run setup, not to run it *again*.
    """
    pending = [check for check in checks if check.status != SetupStatus.READY]
    _reject_downgrades(pending)
    if not pending:
        return
    unset = {
        check.owner
        for check in pending
        if check.component == _RECEIPT_COMPONENT and check.status == SetupStatus.MISSING
    }
    segments = dict.fromkeys(
        f"{check.owner}: {_NOT_SET_UP}" if check.owner in unset else _diagnostic(check)
        for check in pending
    )
    hint = "Run setup." if unset >= {check.owner for check in pending} else "Run setup again."
    raise SetupRequiredError("; ".join(segments) + f". {hint}")


def python_identity() -> str:
    """Identify the running bootstrap Python and detect replacement or disappearance."""
    if not sys.executable:
        return json.dumps([sys.executable, sys.version, None])
    executable = Path(sys.executable)
    try:
        stat = executable.stat()
        identity = [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]
    except OSError:
        identity = None
    return json.dumps([str(executable), sys.version, identity])


class SetupRequiredError(ApiError, RuntimeError):
    """Setup must complete before an operation may change running tasks."""

    exit_code = 3


class SetupDowngradeError(SetupRequiredError):
    """Newer installed setup cannot be replaced by an older package."""

    exit_code = 4


def _valid_receipt(receipt: object) -> bool:
    """Accept only the owner-local receipt shape, not legacy aggregate stamps."""
    return (
        isinstance(receipt, dict)
        and set(receipt) == {"owner", "version", "inputs"}
        and isinstance(receipt["owner"], str)
        and bool(receipt["owner"])
        and isinstance(receipt["version"], str)
        and isinstance(receipt["inputs"], dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in receipt["inputs"].items())
    )


def _diagnostic(check: SetupCheck) -> str:
    """Label one check with its owner and component."""
    return f"{check.owner}/{check.component}: {check.diagnostic or check.status}"


def _diagnostics(checks: Iterable[SetupCheck]) -> str:
    """Join owner-labelled checks without knowing how owners expose their setup CLI."""
    return "; ".join(map(_diagnostic, checks))


__all__ = [
    "SetupStatus",
    "SetupCheck",
    "SetupReceipt",
    "SetupRequiredError",
    "SetupDowngradeError",
    "setup_status",
    "setup_lock",
    "require_no_downgrade",
    "require_setup",
    "python_identity",
]
