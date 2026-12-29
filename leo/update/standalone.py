"""Self-update for standalone (archive) installs: download, swap, restart.

A standalone install is the tree install.sh/install.ps1 lays down when git is
absent: source files plus ``.venv`` in one directory, no ``.git``. It cannot
fast-forward, but it can do the same job the installer re-run does, with the
updater's guard semantics: check the latest release, download its source
archive, verify it really is LEO at the promised version, snapshot the
database (per ``storage.snapshot_policy``), swap code while preserving
operator state (``.venv``, ``.leo``, ``leo.yaml``), reinstall dependencies
when they moved, then restart under the same detached verification
supervisor as the git path: it confirms the new process is healthy or
restores the previous tree from the backup and restarts that. A failed
swap or dependency install also restores the previous tree.

Network and process effects are injectable so tests never touch GitHub.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import tarfile
import tempfile
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import verify
from .lock import LockHeld, UpdateLock, lock_path
from .manager import SCHEMA_FILES, snapshot_needed
from .progress import stage
from .receipt import ReceiptStore, utcnow
from .rotation import _prune
from .snapshot import KEEP_DEFAULT, snapshot_database, snapshot_dir

RELEASES_API = "https://api.github.com/repos/shoaibyazdani/leo-agent/releases/latest"
ARCHIVE_URL = "https://github.com/shoaibyazdani/leo-agent/archive/refs/tags/{tag}.tar.gz"
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
# Operator state that a code swap must never overwrite or delete.
PRESERVE = frozenset({".venv", ".leo", ".git", "leo.yaml", ".env"})
_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")


@dataclass
class StandaloneReport:
    ok: bool
    updated: bool
    message: str
    data: dict[str, Any] = field(default_factory=dict)


def parse_version(text: str) -> tuple[int, int, int] | None:
    match = _VERSION_RE.match(str(text or "").strip())
    return tuple(int(part) for part in match.groups()) if match else None  # type: ignore[return-value]


def is_standalone_source(root: Path) -> bool:
    """True for an archive install tree (not a frozen desktop bundle)."""
    root = Path(root)
    return (
        not (root / ".git").exists()
        and (root / "pyproject.toml").is_file()
        and (root / "leo" / "__init__.py").is_file()
    )


def _fetch_json(url: str) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                                    "User-Agent": "leo-agent-updater"})
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - fixed URL
        return json.loads(response.read(1024 * 1024).decode("utf-8"))


def _fetch_bytes(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "leo-agent-updater"})
    with urllib.request.urlopen(request, timeout=180) as response:  # noqa: S310 - fixed host
        data = response.read(MAX_ARCHIVE_BYTES + 1)
    if len(data) > MAX_ARCHIVE_BYTES:
        raise ValueError("release archive is larger than the updater accepts")
    return data


def latest_release(fetch_json: Callable[[str], dict[str, Any]] = _fetch_json) -> tuple[str, str]:
    """(tag, version) of the newest published release."""
    payload = fetch_json(RELEASES_API)
    tag = str(payload.get("tag_name") or "").strip()
    if parse_version(tag) is None:
        raise ValueError(f"latest release has no usable version tag ({tag!r})")
    return tag, tag.lstrip("v")


def check_standalone(
    *, current_version: str,
    fetch_json: Callable[[str], dict[str, Any]] = _fetch_json,
    offline: bool = False,
) -> StandaloneReport:
    if offline:
        return StandaloneReport(
            False, False,
            "Update check skipped: --offline, and a standalone install can "
            "only learn the latest release by downloading it. Nothing was changed.",
            {"updated": False, "install_kind": "standalone", "offline": True},
        )
    try:
        tag, version = latest_release(fetch_json)
    except Exception as exc:  # noqa: BLE001 - report, never raise into chat
        return StandaloneReport(False, False, f"Update check failed: {exc}",
                                {"updated": False, "install_kind": "standalone"})
    current, latest = parse_version(current_version), parse_version(version)
    data = {"updated": False, "install_kind": "standalone", "current_version": current_version,
            "latest_version": version, "tag": tag}
    if current is not None and latest is not None and latest <= current:
        return StandaloneReport(True, False,
                                f"Already up to date (LEO {current_version}, latest release {version}).",
                                data)
    return StandaloneReport(
        True, False,
        f"LEO {version} is available (you run {current_version}). "
        "Send /update apply to install and restart.",
        {**data, "behind": 1},
    )


def _archive_root(archive: bytes, dest: Path) -> Path:
    """Extract a GitHub source tarball safely; return its single root dir."""
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        members = tar.getmembers()
        for member in members:
            parts = Path(member.name).parts
            if member.name.startswith(("/", "\\")) or ".." in parts:
                raise ValueError(f"unsafe path in release archive: {member.name!r}")
            if member.issym() or member.islnk():
                raise ValueError(f"link in release archive: {member.name!r}")
        tar.extractall(dest, filter="data")
    roots = [child for child in dest.iterdir() if child.is_dir()]
    if len(roots) != 1:
        raise ValueError("release archive does not contain a single source tree")
    return roots[0]


def _tree_version(root: Path) -> str | None:
    try:
        text = (root / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return None
    if 'name = "leo-agent-os"' not in text:
        return None
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
    return match.group(1) if match else None


def _swap(root: Path, new_tree: Path, backup: Path) -> None:
    """Replace code in ``root`` with ``new_tree``, preserving operator state.

    The previous code (minus preserved state) is moved to ``backup`` first, so
    any failure mid-swap can put it back exactly.
    """
    backup.mkdir(parents=True)
    moved: list[str] = []
    try:
        for child in sorted(root.iterdir()):
            if child.name in PRESERVE:
                continue
            shutil.move(str(child), str(backup / child.name))
            moved.append(child.name)
        for child in sorted(new_tree.iterdir()):
            if child.name in PRESERVE:
                continue
            target = root / child.name
            if child.is_dir():
                shutil.copytree(child, target)
            else:
                shutil.copy2(child, target)
    except Exception:
        # Roll back: drop partial new code, restore every moved entry.
        for child in list(root.iterdir()):
            if child.name in PRESERVE:
                continue
            shutil.rmtree(child) if child.is_dir() else child.unlink()
        for name in moved:
            shutil.move(str(backup / name), str(root / name))
        raise


def _normalised_deps(name: str, data: bytes) -> bytes:
    """Dependency-file bytes with LEO's own version bump removed.

    Every release bumps the version in pyproject.toml (and uv.lock's
    leo-agent-os entry); counting that as a dependency change would make
    snapshot_policy=auto snapshot and reinstall deps on every update.
    """
    text = data.decode("utf-8", errors="replace")
    if name == "pyproject.toml":
        text = re.sub(r'(?m)^version\s*=\s*"[^"]+"', 'version = "<version>"', text, count=1)
    elif name == "uv.lock":
        text = re.sub(
            r'(?m)(name = "leo-agent-os"\nversion = )"[^"]+"',
            r'\1"<version>"', text, count=1,
        )
    return text.encode("utf-8")


def _deps_moved(root: Path, new_tree: Path) -> bool:
    for name in ("pyproject.toml", "uv.lock", "requirements.txt", "requirements-dev.txt"):
        if not (new_tree / name).exists():
            continue
        if not (root / name).exists():
            return True
        try:
            if _normalised_deps(name, (root / name).read_bytes()) != _normalised_deps(
                name, (new_tree / name).read_bytes()
            ):
                return True
        except OSError:
            return True  # unknown: treat as moved, fail safe
    return False


def _schema_changed(root: Path, new_tree: Path) -> tuple[tuple[str, ...], bool]:
    """(changed schema files, diff known). Unknown reads fail safe upstream."""
    changed: list[str] = []
    known = True
    for name in sorted(SCHEMA_FILES):
        old, new = root / name, new_tree / name
        try:
            if old.exists() != new.exists():
                changed.append(name)
            elif old.exists() and old.read_bytes() != new.read_bytes():
                changed.append(name)
        except OSError:
            known = False
    return tuple(changed), known


def _restore_backup(root: Path, backup: Path) -> tuple[bool, str]:
    """Put the pre-update tree back, preserving operator state.

    The backup is copied, not moved, so it survives for manual recovery.
    """
    root, backup = Path(root), Path(backup)
    if not backup.is_dir():
        return False, f"backup tree {backup} is missing"
    try:
        if backup.resolve() == root.resolve() or root.resolve() in backup.resolve().parents:
            return False, f"backup tree {backup} is inside the install root"
        for child in list(root.iterdir()):
            if child.name in PRESERVE:
                continue
            shutil.rmtree(child) if child.is_dir() and not child.is_symlink() else child.unlink()
        for child in sorted(backup.iterdir()):
            if child.name in PRESERVE:
                continue
            target = root / child.name
            if child.is_dir() and not child.is_symlink():
                shutil.copytree(child, target)
            else:
                shutil.copy2(child, target)
    except OSError as exc:
        return False, str(exc)
    return True, f"previous tree restored from {backup}"


def _venv_python(root: Path) -> Path:
    if os.name == "nt":  # pragma: no cover - Windows only
        return Path(root) / ".venv" / "Scripts" / "python.exe"
    return Path(root) / ".venv" / "bin" / "python"


def _terminate(pid: int | None) -> None:
    if not pid:
        return
    try:
        os.kill(pid, 15)
    except OSError:
        pass


def apply_standalone(
    *,
    root: Path,
    home: Path,
    current_version: str,
    db_path: Path | None,
    restart: Callable[[], bool],
    install_deps: Callable[[Path], tuple[bool, str]],
    no_snapshot: bool = False,
    snapshot_keep: int = KEEP_DEFAULT,
    snapshot_compress: bool = False,
    snapshot_policy: str = "auto",
    offline: bool = False,
    units: list[str] | None = None,
    restart_delay: int = 3,
    popen: Callable[..., Any] | None = None,
    health_probe: Callable[[], dict[str, Any] | None] | None = None,
    fetch_json: Callable[[str], dict[str, Any]] = _fetch_json,
    fetch_bytes: Callable[[str], bytes] = _fetch_bytes,
) -> StandaloneReport:
    """Download the latest release archive and swap it into ``root``.

    ``units`` names the service units the verification supervisor watches
    (and restarts on rollback); without units there is nothing to verify
    against, so the restart is reported unverified, never healthy.
    """
    root, home = Path(root), Path(home)
    if offline:
        return StandaloneReport(
            False, False,
            "Update refused: --offline, and a standalone install updates by "
            "downloading the release archive. Nothing was changed; re-run "
            "without --offline to update.",
            {"updated": False, "install_kind": "standalone", "offline": True},
        )
    if not is_standalone_source(root):
        return StandaloneReport(
            False, False,
            f"Update refused: {root} is not a standalone LEO source install. "
            "Install the new release from "
            "https://github.com/shoaibyazdani/leo-agent/releases/latest",
            {"updated": False, "install_kind": "standalone"},
        )
    lock = UpdateLock(lock_path(root, home))
    try:
        lock.acquire()
    except LockHeld as exc:
        return StandaloneReport(False, False, f"Update refused: {exc}.",
                                {"updated": False, "locked": True})
    try:
        return _apply_locked(
            root=root, home=home, current_version=current_version, db_path=db_path,
            restart=restart, install_deps=install_deps, no_snapshot=no_snapshot,
            snapshot_keep=snapshot_keep, snapshot_compress=snapshot_compress,
            snapshot_policy=snapshot_policy, units=list(units or []),
            restart_delay=restart_delay, popen=popen,
            health_probe=health_probe,
            fetch_json=fetch_json, fetch_bytes=fetch_bytes,
        )
    finally:
        lock.release()


def _apply_locked(**kw: Any) -> StandaloneReport:
    root, home = kw["root"], kw["home"]
    now = utcnow()
    # Same guard as the git path: a detached supervisor from the previous
    # update may still restore/restart; never race it with a second apply.
    previous = ReceiptStore(home).latest()
    if previous is not None and previous.display().get("outcome") == "running":
        return StandaloneReport(
            False, False,
            f"Update refused: update {previous.id} is still running or waiting "
            f"for verification ({previous.path}). Check '/update status' and "
            "retry when it finishes.",
            {"updated": False, "install_kind": "standalone",
             "receipt_id": previous.id, "running": True},
        )
    stage("check")
    try:
        tag, version = latest_release(kw["fetch_json"])
    except Exception as exc:  # noqa: BLE001
        return StandaloneReport(False, False, f"Update check failed: {exc}. Nothing was changed.",
                                {"updated": False, "install_kind": "standalone"})
    current, latest = parse_version(kw["current_version"]), parse_version(version)
    if current is not None and latest is not None and latest <= current:
        return StandaloneReport(
            True, False,
            f"Already up to date (LEO {kw['current_version']}, latest release {version}).",
            {"updated": False, "install_kind": "standalone", "latest_version": version},
        )

    store = ReceiptStore(home)
    receipt = store.create(branch="standalone", from_commit=kw["current_version"],
                           to_commit=tag, now=now)
    receipt.update(install_kind="standalone", from_version=kw["current_version"],
                   to_version=version, tag=tag,
                   snapshot_keep=kw["snapshot_keep"],
                   snapshots_pruned=0, pruned_snapshot_names=[])
    base: dict[str, Any] = {"updated": False, "install_kind": "standalone",
                            "receipt_id": receipt.id, "receipt": str(receipt.path),
                            "from_version": kw["current_version"], "to_version": version}

    backup: Path | None = None
    deps_moved = False
    snapshot_path = None
    stage("fetch")
    try:
        archive = kw["fetch_bytes"](ARCHIVE_URL.format(tag=tag))
        with tempfile.TemporaryDirectory(prefix="leo-update-") as tmp:
            new_tree = _archive_root(archive, Path(tmp))
            tree_version = _tree_version(new_tree)
            if tree_version != version:
                raise ValueError(
                    f"archive is LEO {tree_version!r}, not the promised {version}")
            receipt.step("guard", "ok", f"verified release archive {tag}", now=now)

            deps_moved = _deps_moved(root, new_tree)
            schema_changed, diff_known = _schema_changed(root, new_tree)
            policy = kw.get("snapshot_policy") or "auto"
            take_snapshot = not kw["no_snapshot"] and snapshot_needed(
                policy, schema_changed, deps_moved, diff_known=diff_known)

            snapshot_path: Path | None = None
            if not take_snapshot:
                reason = ("explicit --no-snapshot" if kw["no_snapshot"] else
                          f"snapshot_policy={policy}: no schema or dependency change")
                receipt.followup("snapshot", f"no database copy for this update ({reason})")
                receipt.step("snapshot", "skipped", reason, now=now)
            else:
                stage("snapshot")
                # Rotation deferred until verification, like the git path:
                # the supervisor prunes on healthy, keeps on rollback.
                result = snapshot_database(
                    kw["db_path"], home, kw["current_version"], now=now,
                    keep=None, compress=kw["snapshot_compress"],
                )
                if not result.ok:
                    receipt.step("snapshot", "failed", result.reason, now=now)
                    receipt.finish("failed", now=now)
                    return StandaloneReport(
                        False, False,
                        f"Update stopped: could not snapshot the database ({result.reason}). "
                        "Nothing was changed.",
                        {**base, "snapshot_error": result.reason},
                    )
                snapshot_path = result.path
                receipt.update(rollback_name=snapshot_path.name)
                receipt.step("snapshot", "ok",
                             f"{result.path.name} ({result.size} bytes, rotation deferred)",
                             now=now)
            base["snapshot"] = str(snapshot_path) if snapshot_path else None

            stage("merge")
            backup = home / "update-backups" / f"{receipt.id}-pre-{version}"
            backup.parent.mkdir(parents=True, exist_ok=True)
            try:
                _swap(root, new_tree, backup)
            except Exception as exc:  # noqa: BLE001 - swap already rolled back
                receipt.step("merge", "failed", str(exc)[:300], now=now)
                receipt.finish("failed", now=now)
                return StandaloneReport(
                    False, False,
                    f"Update stopped while swapping code ({exc}). "
                    "The previous install was restored; nothing was restarted.",
                    base,
                )
            base["backup_dir"] = str(backup)
            receipt.update(backup_dir=str(backup))
            receipt.step("merge", "ok", f"swapped in LEO {version}; previous code at {backup}",
                         now=now)
    except Exception as exc:  # noqa: BLE001
        receipt.step("guard", "failed", str(exc)[:300], now=now)
        receipt.finish("failed", now=now)
        return StandaloneReport(
            False, False,
            f"Update stopped: {exc}. Nothing was changed.",
            base,
        )

    if deps_moved:
        stage("deps")
        deps_ok, detail = kw["install_deps"](root)
        receipt.update(deps_ok=deps_ok)
        receipt.step("deps", "ok" if deps_ok else "failed", detail, now=now)
        if not deps_ok:
            # New code against old dependencies must not be what the next
            # restart loads: put the previous tree back on disk, then
            # reinstall its dependencies (the failed install may have
            # half-moved the venv).
            restored, restore_detail = _restore_backup(root, backup) if backup else (
                False, "no backup tree was recorded")
            receipt.step("rollback", "done" if restored else "failed",
                         restore_detail, now=now)
            deps_note = ""
            if restored:
                again_ok, again_detail = kw["install_deps"](root)
                receipt.step("deps", "ok" if again_ok else "failed",
                             f"restored-tree dependency reinstall: {again_detail}",
                             now=now)
                deps_note = ("" if again_ok else
                             f" Reinstalling the previous dependencies also "
                             f"failed ({again_detail}); fix dependencies before "
                             "restarting.")
            receipt.finish("failed", now=now, rolled_back=restored)
            if restored:
                return StandaloneReport(
                    False, False,
                    f"Dependency install for LEO {version} FAILED ({detail}). "
                    f"The previous code (LEO {kw['current_version']}) was restored "
                    f"from {backup} and LEO was NOT restarted.{deps_note}",
                    {**base, "updated": False, "deps_ok": False,
                     "restarted": False, "rolled_back": True},
                )
            return StandaloneReport(
                False, True,
                f"LEO {version} code is in place, but dependency install FAILED "
                f"({detail}) and restoring the previous tree also failed "
                f"({restore_detail}). LEO was NOT restarted. Previous code is "
                f"kept at {base.get('backup_dir') or 'the update backup directory'}; "
                "restore it before restarting.",
                {**base, "updated": True, "deps_ok": False,
                 "restarted": False, "rolled_back": False},
            )
    else:
        receipt.step("deps", "skipped", "dependencies unchanged", now=now)

    # -- verify supervisor + restart (same semantics as the git path) -----
    units = list(kw.get("units") or [])
    supervisor = None
    if units and backup is not None:
        baseline_pid = verify.health_pid((kw.get("health_probe") or verify.probe_health)())
        if baseline_pid is not None:
            receipt.update(baseline_pid=baseline_pid)
        stage("verify")
        supervisor = verify.start_supervisor(
            home=home, receipt_id=receipt.id, receipt_path=receipt.path,
            latest_path=store.latest_path, install_root=root,
            pre_commit=kw["current_version"], units=units,
            deps_moved=deps_moved, python=str(_venv_python(root)),
            restart_delay=int(kw.get("restart_delay") or 3),
            popen=kw.get("popen"), backup_dir=backup,
        )
        if supervisor.started:
            receipt.update(
                supervisor_pid=supervisor.pid,
                supervisor_start_time=supervisor.start_time,
            )
            receipt.step("verify", "watching",
                         f"{supervisor.health_url} for {int(supervisor.timeout)}s "
                         f"({supervisor.script.name})", now=now)
        else:
            receipt.followup(
                "verify",
                f"verification supervisor could not be spawned ({supervisor.script})")
            receipt.step("verify", "failed", "supervisor spawn failed", now=now)

    stage("restart")
    restarted = bool(kw["restart"]())
    receipt.update(restarted=restarted, verified=False)
    receipt.step("restart", "scheduled" if restarted else "failed",
                 "standalone restart" if restarted else "could not schedule restart",
                 now=now)
    common = {**base, "updated": True, "restarted": restarted,
              "verified": False, "backup_dir": str(backup) if backup else None,
              "units": units}
    if restarted and supervisor is not None and supervisor.started:
        # Receipt stays ``running``: only the detached supervisor knows
        # whether the new process became healthy; it restores the backup
        # tree and restarts the previous version if it did not.
        return StandaloneReport(
            True, True,
            f"Updated LEO {kw['current_version']} → {version}. "
            f"♻️ Restarting LEO and verifying: /health must recover within "
            f"{int(supervisor.timeout)}s or the update rolls back to "
            f"LEO {kw['current_version']}. Receipt {receipt.id}.",
            {**common, "supervisor_pid": supervisor.pid,
             "health_url": supervisor.health_url,
             "verify_timeout": supervisor.timeout},
        )
    if supervisor is not None and supervisor.started:
        # No restart was scheduled: stop the supervisor before it rolls
        # back code that is not even loaded yet.
        _terminate(supervisor.pid)
        receipt.update(supervisor_pid=None, supervisor_start_time=None)
        receipt.step("verify", "cancelled", "no restart was scheduled", now=now)
    if snapshot_path is not None or not kw["no_snapshot"]:
        directory = snapshot_path.parent if snapshot_path is not None else snapshot_dir(home)
        removed = _prune(directory, kw["snapshot_keep"], snapshot_path)
        receipt.update(snapshots_pruned=len(removed), pruned_snapshot_names=removed)
    receipt.finish("success", now=now, verified=False)
    if restarted:
        message = (f"Updated LEO {kw['current_version']} → {version}. "
                   "♻️ Restarting LEO to load the new version. "
                   "This update is NOT verified.")
    else:
        message = (f"Updated LEO {kw['current_version']} → {version}. "
                   "New code is on disk; send /restart to load it. "
                   "This update is NOT verified.")
    return StandaloneReport(True, True, message, common)
