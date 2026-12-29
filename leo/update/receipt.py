"""Durable, human-auditable records of every update attempt.

An update mutates the checkout and then restarts the process that would
otherwise report what happened. If the outcome only lived in memory or in the
chat reply, a failed restart would erase the evidence exactly when it is needed
most. Receipts are therefore plain JSON files on disk:

* ``<LEO_HOME>/update-receipts/<UTC timestamp>-<short id>.json`` - one per
  attempt, append-only in spirit (steps are added, never rewritten away);
* ``latest.json`` - a copy of the newest attempt, so ``/update status`` is one
  read and never has to sort the directory.

Writes are atomic (tmp file + ``os.replace``) and exception-swallowing: a
receipt is observability, and observability must never be able to fail the
mutation it observes. A ``running`` receipt whose owning processes are gone is
reported as ``interrupted`` - the update died without saying goodbye, which is
different from still being in progress.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

_log = logging.getLogger("leo.update.receipt")

OUTCOMES = ("running", "success", "failed", "interrupted")
LATEST_NAME = "latest.json"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def utc_stamp(moment: datetime | None = None) -> str:
    """Sortable, filename-safe UTC stamp (``20261207T213045Z``)."""
    value = moment or utcnow()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def iso(moment: datetime | None) -> str:
    return (moment or utcnow()).isoformat(timespec="seconds")


def new_id() -> str:
    return uuid.uuid4().hex[:8]


def _normalize_start_time(raw: Any) -> str | None:
    if not isinstance(raw, (str, int, float)) or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    return text or None


def _pid_start_time(pid: Any) -> str | None:
    """Best-effort process start-time token for a live pid, or None.

    Stored alongside a pid in receipts so OS pid reuse (or a reboot) cannot
    make a dead updater or supervisor look alive. Returning None means
    "cannot tell", never raises.
    """
    value = _positive_int(pid)
    if value is None:
        return None
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{value}/stat", "rb") as fh:
                stat = fh.read()
            # comm may contain spaces or ')'; fields after the last ')' start
            # at field 3 (state), so field 22 (starttime) is index 19.
            rest = stat.rsplit(b")", 1)[1].split()
            start_ticks = rest[19].decode("ascii")
        except (OSError, IndexError, ValueError):
            return None
        try:
            boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(
                encoding="utf-8",
            ).strip()
        except OSError:
            boot_id = ""
        return f"{boot_id}:{start_ticks}" if boot_id else start_ticks
    if sys.platform == "darwin":  # pragma: no cover - macOS only
        try:
            proc = subprocess.run(
                ["ps", "-p", str(value), "-o", "lstart="],
                capture_output=True, text=True, timeout=5,
            )
            if proc.returncode != 0:
                return None
            lstart = " ".join(proc.stdout.split())
            return lstart or None
        except (OSError, subprocess.SubprocessError):
            return None
    if os.name == "nt":  # pragma: no cover - Windows only
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(0x1000, False, value)
            if not handle:
                return None
            try:
                creation = wintypes.FILETIME()
                exit_time = wintypes.FILETIME()
                kernel_time = wintypes.FILETIME()
                user_time = wintypes.FILETIME()
                if not kernel32.GetProcessTimes(
                    handle, ctypes.byref(creation), ctypes.byref(exit_time),
                    ctypes.byref(kernel_time), ctypes.byref(user_time),
                ):
                    return None
                ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
                return str(ticks) if ticks else None
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            return None
    return None


def _pid_alive(pid: Any, expected_start_time: str | None = None) -> bool:
    """Best-effort liveness check; a receipt must never raise on a bad pid.

    When ``expected_start_time`` is provided, the live process's start time is
    compared against it so an unrelated process reusing the pid is treated as
    dead rather than the original owner.
    """
    value = _positive_int(pid)
    if value is None:
        return False
    if value != os.getpid():
        if os.name == "nt":  # pragma: no cover - Windows only
            import ctypes

            handle = ctypes.windll.kernel32.OpenProcess(0x00100000, False, value)
            if not handle:
                return False
            try:
                if ctypes.windll.kernel32.WaitForSingleObject(handle, 0) != 0x102:
                    return False
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        else:
            try:
                os.kill(value, 0)
            except ProcessLookupError:
                return False
            except PermissionError:
                pass
            except OSError:
                return False
    expected = _normalize_start_time(expected_start_time)
    if expected is not None:
        actual = _pid_start_time(value)
        if actual is not None and actual != expected:
            return False
    return True


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON through a sibling tmp file so readers never see half a file."""
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


class Receipt:
    """One update attempt, backed by a JSON file.

    Mutators return ``False`` instead of raising when the write fails. Callers
    keep going: the update itself is more important than its diary.
    """

    def __init__(self, store: "ReceiptStore", path: Path, data: dict[str, Any]) -> None:
        self.store = store
        self.path = Path(path)
        self.data = data

    # -- reads ---------------------------------------------------------------
    @property
    def id(self) -> str:
        return str(self.data.get("id") or "")

    @property
    def outcome(self) -> str:
        return str(self.data.get("outcome") or "")

    def owner_records(self) -> list[tuple[int, str | None]]:
        """``(pid, start_time)`` pairs that keep this receipt legitimately ``running``."""
        result: list[tuple[int, str | None]] = []
        for pid_key, start_key in (
            ("pid", "pid_start_time"),
            ("supervisor_pid", "supervisor_start_time"),
        ):
            value = _positive_int(self.data.get(pid_key))
            if value is not None:
                result.append((value, _normalize_start_time(self.data.get(start_key))))
        return result

    def owners(self) -> list[int]:
        """Pids that keep this receipt legitimately ``running``."""
        return [pid for pid, _ in self.owner_records()]

    def has_live_owner(self) -> bool:
        """True if at least one recorded owning process is still alive."""
        return any(_pid_alive(pid, start_time) for pid, start_time in self.owner_records())

    def display(self) -> dict[str, Any]:
        """A copy with a dead ``running`` attempt shown as ``interrupted``.

        The file is not rewritten: only its owner may change it, and the owner
        is gone. Every reader (status, history) gets the same honest answer.
        """
        shown = dict(self.data)
        if self.outcome == "running" and not self.has_live_owner():
            shown["outcome"] = "interrupted"
            shown["interrupted"] = True
        return shown

    def summary_line(self) -> str:
        shown = self.display()
        pairs = f"{_short(shown.get('from_commit'))}→{_short(shown.get('to_commit'))}"
        flags = []
        if shown.get("verified"):
            flags.append("verified")
        if shown.get("rolled_back"):
            flags.append("rolled back")
        if shown.get("restarted"):
            flags.append("restarted")
        suffix = f" [{', '.join(flags)}]" if flags else ""
        return (
            f"{shown.get('started_at', '?')}  {shown.get('id', '?')}  "
            f"{shown.get('outcome', '?'):<11} {shown.get('branch', '?')} {pairs}{suffix}"
        )

    def detail_text(self) -> str:
        shown = self.display()
        deps = shown.get("deps_ok")
        deps_text = "ok" if deps else ("skipped" if deps is None else "FAILED")
        lines = [
            f"Update {shown.get('id', '?')} · {shown.get('outcome', '?')}",
            f"  branch   {shown.get('branch', '?')}  "
            f"{_short(shown.get('from_commit'))} → {_short(shown.get('to_commit'))}",
            f"  started  {shown.get('started_at', '?')}"
            + (f"  finished {shown.get('finished_at')}" if shown.get("finished_at") else ""),
            f"  verified {'yes' if shown.get('verified') else 'no'}"
            f" · restarted {'yes' if shown.get('restarted') else 'no'}"
            f" · rolled back {'yes' if shown.get('rolled_back') else 'no'}"
            f" · deps {deps_text}",
        ]
        steps = shown.get("steps") or []
        if steps:
            lines.append("  steps    " + "; ".join(
                f"{step.get('name')}={step.get('status')}" for step in steps[-8:]
            ))
        for followup in shown.get("followups") or []:
            lines.append(f"  followup {followup.get('step')}: {followup.get('reason')}")
        if shown.get("interrupted"):
            lines.append("  note     the process that started this update is gone; it never finished")
        lines.append(f"  receipt  {self.path}")
        return "\n".join(lines)

    # -- writes --------------------------------------------------------------
    def _save(self) -> bool:
        return self.store._save(self)

    def step(self, name: str, status: str, detail: str = "", *,
             now: datetime | None = None) -> bool:
        self.data.setdefault("steps", []).append({
            "name": name, "status": status, "detail": detail, "at": iso(now),
        })
        return self._save()

    def followup(self, step: str, reason: str) -> bool:
        self.data.setdefault("followups", []).append({"step": step, "reason": reason})
        return self._save()

    def update(self, **fields: Any) -> bool:
        if "pid" in fields and "pid_start_time" not in fields:
            fields["pid_start_time"] = _pid_start_time(fields["pid"])
        if "supervisor_pid" in fields and "supervisor_start_time" not in fields:
            fields["supervisor_start_time"] = _pid_start_time(fields["supervisor_pid"])
        self.data.update(fields)
        return self._save()

    def finish(self, outcome: str, *, now: datetime | None = None, **fields: Any) -> bool:
        if outcome not in OUTCOMES:
            raise ValueError(f"unknown receipt outcome: {outcome!r}")
        self.data.update(fields)
        self.data["outcome"] = outcome
        self.data["finished_at"] = iso(now)
        return self._save()


def _short(commit: Any) -> str:
    text = str(commit or "")
    return text[:7] if text else "?"


class ReceiptStore:
    """Directory of receipts plus the ``latest.json`` pointer."""

    def __init__(self, home: Path) -> None:
        self.home = Path(home)
        self.directory = self.home / "update-receipts"

    # -- paths ---------------------------------------------------------------
    @property
    def latest_path(self) -> Path:
        return self.directory / LATEST_NAME

    def path_for(self, receipt_id: str) -> Path | None:
        for path in self.directory.glob(f"*-{receipt_id}.json"):
            if path.name != LATEST_NAME:
                return path
        return None

    # -- reads ---------------------------------------------------------------
    def load(self, path: Path) -> Receipt | None:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or not data.get("id"):
            return None
        return Receipt(self, Path(path), data)

    def latest(self) -> Receipt | None:
        receipt = self.load(self.latest_path)
        if receipt is not None:
            return receipt
        recent = self.recent(limit=1)
        return recent[0] if recent else None

    def recent(self, limit: int = 10) -> list[Receipt]:
        try:
            paths = sorted(
                (p for p in self.directory.glob("*.json") if p.name != LATEST_NAME),
                key=lambda p: p.name,
                reverse=True,
            )
        except OSError:
            return []
        result: list[Receipt] = []
        for path in paths[: max(1, int(limit))]:
            receipt = self.load(path)
            if receipt is not None:
                result.append(receipt)
        return result

    # -- writes --------------------------------------------------------------
    def create(
        self,
        *,
        branch: str,
        from_commit: str,
        to_commit: str,
        pid: int | None = None,
        pid_start_time: str | None = None,
        now: datetime | None = None,
    ) -> Receipt:
        moment = now or utcnow()
        receipt_id = new_id()
        owner_pid = os.getpid() if pid is None else int(pid)
        owner_start_time = (
            _pid_start_time(owner_pid) if pid_start_time is None else pid_start_time
        )
        data: dict[str, Any] = {
            "id": receipt_id,
            "started_at": iso(moment),
            "finished_at": None,
            "from_commit": from_commit,
            "to_commit": to_commit,
            "branch": branch,
            "outcome": "running",
            "steps": [],
            "followups": [],
            "deps_ok": None,
            "restarted": False,
            "verified": False,
            "rolled_back": False,
            # Extra bookkeeping fields: a running receipt is only
            # "interrupted" when every process that could still finish it is
            # gone, and that needs the pids and their start times on disk.
            "pid": owner_pid,
            "pid_start_time": owner_start_time,
            "supervisor_pid": None,
            "supervisor_start_time": None,
        }
        path = self.directory / f"{utc_stamp(moment)}-{receipt_id}.json"
        receipt = Receipt(self, path, data)
        self._write(receipt, update_latest=True)
        return receipt

    def _save(self, receipt: Receipt) -> bool:
        return self._write(receipt, update_latest=False)

    def _write(self, receipt: Receipt, *, update_latest: bool) -> bool:
        """Persist a receipt; failures are logged, never raised."""
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            _atomic_write(receipt.path, receipt.data)
            if update_latest or self._is_latest(receipt):
                _atomic_write(self.latest_path, receipt.data)
            return True
        except Exception as exc:  # noqa: BLE001 - a receipt never breaks an update
            _log.warning("could not persist update receipt %s: %s", receipt.path, exc)
            return False

    def _is_latest(self, receipt: Receipt) -> bool:
        current = self.load(self.latest_path)
        if current is None:
            return True
        try:
            return str(receipt.data.get("started_at") or "") >= str(current.data.get("started_at") or "")
        except (TypeError, ValueError):
            return False


def load_receipts(home: Path, limit: int = 10) -> list[Receipt]:
    """Small convenience for callers that only have a home directory."""
    return ReceiptStore(home).recent(limit=limit)


def iter_steps(receipt: Receipt) -> Iterable[dict[str, Any]]:
    for step in receipt.data.get("steps") or []:
        if isinstance(step, dict):
            yield step


def _positive_int(raw: Any) -> int | None:
    try:
        value = int(raw or 0)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def reconcile_dead_receipt(
    receipt: Receipt,
    *,
    current_commit: str | None = None,
    current_version: str | None = None,
    healthy: bool = False,
    serving_pid: int | None = None,
    home: Path | None = None,
    now: datetime | None = None,
) -> bool:
    """Close a ``running`` receipt on disk whose owning processes have died.

    Guards concurrent reconcilers across processes with a lock and disk re-read
    so only the first closer prunes snapshots and writes the final verdict.
    Following the honesty rule in :mod:`leo.update.verify`, marking an update
    ``verified`` requires positive proof that a different serving process than
    ``baseline_pid`` is now answering healthy on the target commit/version.
    """
    if receipt.outcome != "running" or receipt.has_live_owner():
        return False

    canonical = receipt.path
    if canonical.name == LATEST_NAME:
        resolved = receipt.store.path_for(receipt.id)
        if resolved is not None:
            canonical = resolved

    from .lock import LockHeld, UpdateLock

    lock = UpdateLock(receipt.store.directory / ".reconcile.lock")
    try:
        lock.acquire()
    except (LockHeld, OSError):
        return False
    try:
        fresh = receipt.store.load(canonical)
        if fresh is None:
            return False
        if fresh.outcome != "running" or fresh.has_live_owner():
            receipt.path = fresh.path
            receipt.data = fresh.data
            return False

        restarted = bool(fresh.data.get("restarted"))
        standalone = fresh.data.get("install_kind") == "standalone"
        if standalone:
            target = str(fresh.data.get("to_version") or "")
            previous = str(fresh.data.get("from_version") or "")
            actual = str(current_version or "")
        else:
            target = str(fresh.data.get("to_commit") or "")
            previous = str(fresh.data.get("from_commit") or "")
            actual = str(current_commit or "")

        on_target = bool(target and actual and actual == target)
        on_previous = bool(previous and actual and actual == previous and actual != target)

        baseline_pid = _positive_int(fresh.data.get("baseline_pid"))
        actual_pid = _positive_int(serving_pid)
        updater_pid = _positive_int(fresh.data.get("pid"))
        new_process = bool(
            healthy
            and actual_pid is not None
            and baseline_pid is not None
            and actual_pid != baseline_pid
            and (updater_pid is None or actual_pid != updater_pid)
        )

        if restarted and on_target and new_process:
            removed: list[str] = []
            keep = fresh.data.get("snapshot_keep")
            if home is not None and type(keep) is int and 1 <= keep <= 100:
                from .rotation import _prune

                directory = Path(home) / "update-snapshots"
                rollback_name = fresh.data.get("rollback_name")
                current = (
                    (directory / rollback_name)
                    if isinstance(rollback_name, str) and rollback_name
                    else None
                )
                removed = _prune(directory, keep, current)
            pruned_note = (
                f"; pruned {len(removed)} snapshot(s): {', '.join(removed)}"
                if removed else ""
            )
            label = actual if standalone else _short(actual)
            fresh.step(
                "verify", "healthy",
                f"reconciled after supervisor exit: running target {label} "
                f"(pid={actual_pid}){pruned_note}",
                now=now,
            )
            fresh.finish(
                "success", now=now, verified=True,
                snapshots_pruned=len(removed), pruned_snapshot_names=removed,
            )
            _log.info(
                "Reconciled dead-supervisor receipt %s as verified (%s, pid=%s)",
                fresh.id, label, actual_pid,
            )
        else:
            rolled_back = bool(fresh.data.get("rolled_back") or (restarted and on_previous))
            if rolled_back:
                reason = "rolled back to previous version"
            elif restarted and on_target and healthy and actual_pid is not None and actual_pid == baseline_pid:
                reason = f"old process still answering health (pid={actual_pid})"
            elif restarted and on_target and healthy:
                reason = "new serving process could not be confirmed"
            elif restarted:
                reason = "target version not confirmed healthy"
            else:
                reason = "updater exited before restart"
            fresh.step(
                "verify", "failed",
                f"reconciled after supervisor exit: {reason}",
                now=now,
            )
            fresh.finish(
                "failed", now=now, verified=False, rolled_back=rolled_back,
                snapshots_pruned=0, pruned_snapshot_names=[],
            )
            _log.warning(
                "Reconciled dead-supervisor receipt %s as failed (%s)",
                fresh.id, reason,
            )

        receipt.path = fresh.path
        receipt.data = fresh.data
        return True
    finally:
        lock.release()
