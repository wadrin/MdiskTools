#!/usr/bin/env python3
"""Create and verify optical-disc images containing checksummed data."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Literal, Sequence


Log = Callable[[str], None]
Progress = Callable[[int, int], None]
FileProgress = Callable[[int, int, str], None]
Writer = Literal["cdrskin", "growisofs"]
MANIFEST_NAME = "manifest.sha256"
REDUNDANCY_DIR = "redundancy"
ISO_BLOCK_SIZE = 2048
ISO_FIXED_OVERHEAD = 64 * 1024
ISO_ENTRY_OVERHEAD = 1024
ISO_CAPACITY_MARGIN_PERCENT = 2
ISO_CAPACITY_OPTIONS_GB = (25, 50, 100)
BLKGETSIZE64 = 0x80081272


@dataclass(frozen=True)
class _IsoFileInfo:
    name: str
    size: int
    block_padding: int
    manifest_size: int
    directories: frozenset[str]
    parity_group: str | None


@dataclass
class _IsoVolumeFiles:
    files: list[_IsoFileInfo] = field(default_factory=list)
    source_size: int = 0
    block_padding: int = 0
    manifest_size: int = 0
    directories: set[str] = field(default_factory=set)
    parity_groups: set[str] = field(default_factory=set)


DEPENDENCY_FEATURES = (
    ("ISO creation", ("mkisofs", "genisoimage")),
    ("PAR2 recovery files", ("par2",)),
    ("disc writing", ("cdrskin", "growisofs")),
    ("ISO fit checks", ("dvd+rw-mediainfo",)),
    ("disc verification", ("dd",)),
    ("automatic disc mounting", ("udisksctl",)),
)


class DiskError(RuntimeError):
    """An expected disk workflow or external-command failure."""


class OperationCancelled(DiskError):
    """A user cancelled an operation before disc writing began."""


class OperationControl:
    def __init__(self, cancellable: bool) -> None:
        self.cancel_event = threading.Event()
        self._cancellable = cancellable
        self._lock = threading.Lock()

    def cancel(self) -> bool:
        with self._lock:
            if not self._cancellable:
                return False
            self.cancel_event.set()
            return True

    def disable_cancellation(self) -> bool:
        with self._lock:
            self._cancellable = False
            return not self.cancel_event.is_set()


def _raise_if_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise OperationCancelled("Operation cancelled.")


def _volume_label(filename: str, today: date | None = None) -> str:
    date_suffix = (today or date.today()).isoformat()
    safe_filename = re.sub(r"[^A-Za-z0-9_.-]+", "_", filename).strip("._-")
    if not safe_filename:
        safe_filename = "Archive"
    max_filename_length = 32 - len(date_suffix) - 1
    safe_filename = safe_filename[:max_filename_length].rstrip("._-") or "Archive"
    return f"{safe_filename}_{date_suffix}"


def _log(message: str, callback: Log) -> None:
    callback(message)


def _process_log_callback(callback: Log, log_file: Path) -> Log:
    def log_to_file(message: str) -> None:
        try:
            with log_file.open("a", encoding="utf-8") as output:
                output.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {message}\n")
        except OSError as exc:
            raise DiskError(f"Could not write process log {log_file}: {exc}") from exc
        callback(message)

    return log_to_file


def _split_resume_path(image: Path) -> Path:
    return image.with_name(f".{image.name}.mdisktools-resume.json")


def _write_split_resume_state(path: Path, state: dict[str, object]) -> None:
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=f".{path.name}.",
            dir=path.parent,
            delete=False,
        ) as output:
            temporary_path = Path(output.name)
            json.dump(state, output, indent=2, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_path, path)
    except (OSError, TypeError, ValueError) as exc:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError as cleanup_error:
                raise DiskError(
                    f"Could not save split ISO resume state {path}: {exc}; "
                    f"could not remove temporary state {temporary_path}: {cleanup_error}"
                ) from cleanup_error
        raise DiskError(f"Could not save split ISO resume state {path}: {exc}") from exc


def _read_split_resume_state(path: Path) -> dict[str, object]:
    try:
        with path.open(encoding="utf-8") as source:
            state = json.load(source)
    except (OSError, json.JSONDecodeError) as exc:
        raise DiskError(f"Could not read split ISO resume state {path}: {exc}") from exc
    if not isinstance(state, dict):
        raise DiskError(f"Invalid split ISO resume state: {path}")
    return state


def _split_source_snapshot(source: Path, names: Sequence[str]) -> list[dict[str, int | str]]:
    snapshot: list[dict[str, int | str]] = []
    try:
        for name in names:
            metadata = (source / name).stat()
            snapshot.append(
                {
                    "name": name,
                    "size": metadata.st_size,
                    "mtime_ns": metadata.st_mtime_ns,
                    "device": metadata.st_dev,
                    "inode": metadata.st_ino,
                }
            )
    except OSError as exc:
        raise DiskError(f"Could not inspect source files for split ISO resume: {exc}") from exc
    return snapshot


def _remove_interrupted_split_staging(state: dict[str, object], resume_path: Path) -> None:
    staging_value = state.get("staging_dir")
    parent_value = state.get("staging_parent")
    if staging_value is None:
        return
    if not isinstance(staging_value, str) or not isinstance(parent_value, str):
        raise DiskError(f"Invalid staging directory in split ISO resume state: {resume_path}")
    staging = Path(staging_value)
    parent = Path(parent_value)
    if (
        not staging.name.startswith(".mdisktools-split-")
        or staging.parent.resolve() != parent.resolve()
        or staging.is_symlink()
    ):
        raise DiskError(f"Unsafe staging directory in split ISO resume state: {staging}")
    if not staging.exists():
        return
    if not staging.is_dir():
        raise DiskError(f"Interrupted staging path is not a directory: {staging}")
    owner_marker = staging / ".mdisktools-owner"
    try:
        owner = owner_marker.read_text(encoding="utf-8")
    except OSError as exc:
        raise DiskError(f"Cannot verify interrupted staging directory {staging}: {exc}") from exc
    if owner != str(resume_path):
        raise DiskError(f"Interrupted staging directory ownership check failed: {staging}")
    try:
        shutil.rmtree(staging)
    except OSError as exc:
        raise DiskError(f"Could not remove interrupted staging directory {staging}: {exc}") from exc


def _is_noisy_par2_status(message: str) -> bool:
    status = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", message).strip().casefold()
    return (
        re.fullmatch(r"wrote [\d,]+ bytes to disk", status) is not None
        or status.startswith("writing recovery packets")
    )


def _tool_progress(message: str) -> tuple[str, float, str | None] | None:
    match = re.fullmatch(
        r"(\d+(?:\.\d+)?)%\s+done(?:,\s*estimate finish\s+(.+))?",
        message.strip(),
        re.IGNORECASE,
    )
    if match:
        return "done", min(100, max(0, float(match.group(1)))), match.group(2)

    match = re.fullmatch(r"(\d+(?:\.\d+)?)%", message.strip())
    if match:
        return "percentage", min(100, max(0, float(match.group(1)))), None

    match = re.fullmatch(
        r"(Processing|Constructing):\s*(\d+(?:\.\d+)?)%",
        message.strip(),
        re.IGNORECASE,
    )
    if not match:
        return None
    stage = {
        "processing": "Processing recovery data",
        "constructing": "Constructing recovery data",
    }[match.group(1).lower()]
    return stage, min(100, max(0, float(match.group(2)))), None


def _dd_progress_bytes(message: str) -> int | None:
    message = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", message)
    match = re.fullmatch(
        r"\s*(\d+)\s+bytes(?:\s+\([^)]*\))?\s+copied(?:,.*)?\s*",
        message,
        re.IGNORECASE,
    )
    return int(match.group(1)) if match else None


def _device_size_bytes(device: str) -> int | None:
    if not sys.platform.startswith("linux"):
        return None

    import fcntl

    try:
        descriptor = os.open(device, os.O_RDONLY | os.O_NONBLOCK)
        try:
            capacity = bytearray(8)
            fcntl.ioctl(descriptor, BLKGETSIZE64, capacity, True)
            size = int.from_bytes(capacity, sys.byteorder)
        finally:
            os.close(descriptor)
    except OSError:
        return None
    return size or None


def _format_bytes(size: int) -> str:
    value = float(size)
    for unit in ("bytes", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "bytes" else f"{int(value)} bytes"
        value /= 1024
    return f"{value:.1f} TiB"


def _require_program(name: str, alternatives: Sequence[str] = ()) -> str:
    # Use the canonical executable name first, then any compatible alternatives.
    for candidate in (name, *alternatives):
        program = shutil.which(candidate)
        if program:
            return program
    names = ", ".join((name, *alternatives))
    raise DiskError(f"Required program not found: {names}")


def _missing_applications() -> list[str]:
    missing: list[str] = []
    for feature, programs in DEPENDENCY_FEATURES:
        if not any(shutil.which(program) for program in programs):
            missing.append(f"{feature}: {' or '.join(programs)}")
    return missing


def _run(
    command: Sequence[str],
    callback: Log,
    *,
    cwd: Path | None = None,
    stream_stderr: bool = False,
    cancel_event: threading.Event | None = None,
) -> None:
    _raise_if_cancelled(cancel_event)
    # Echo commands so GUI and CLI users can see exactly what is running.
    _log("$ " + " ".join(command), callback)
    try:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if stream_stderr else subprocess.PIPE,
            text=True,
            errors="replace",
        )
    except OSError as exc:
        raise DiskError(f"Could not start {command[0]}: {exc}") from exc

    finished = threading.Event()
    watcher: threading.Thread | None = None
    if cancel_event is not None:

        def terminate_on_cancel() -> None:
            while not finished.wait(0.05):
                if cancel_event.is_set():
                    if process.poll() is None:
                        try:
                            process.terminate()
                        except ProcessLookupError:
                            pass
                        try:
                            process.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            process.kill()
                    return

        watcher = threading.Thread(target=terminate_on_cancel, daemon=True)
        watcher.start()

    try:
        # Redirecting stderr to stdout keeps both streams in process order for progress output.
        if process.stdout is not None:
            for line in process.stdout:
                _log(line.rstrip(), callback)
        stderr = process.stderr.read() if process.stderr is not None else ""
        return_code = process.wait()
    finally:
        finished.set()
        if watcher is not None:
            watcher.join()
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()

    if cancel_event is not None and cancel_event.is_set():
        detail = " Partial PAR2 outputs may need to be removed." if Path(command[0]).name == "par2" else ""
        raise OperationCancelled(f"Operation cancelled while running {command[0]}.{detail}")
    if stderr.strip():
        for line in stderr.splitlines():
            _log(line, callback)
    if return_code:
        raise DiskError(f"Command failed with exit status {return_code}: {command[0]}")


def _content_files(
    root: Path,
    *,
    exclude_generated: bool = True,
    cancel_event: threading.Event | None = None,
) -> list[str]:
    files: list[str] = []
    for current, dirs, names in os.walk(root, followlinks=False):
        _raise_if_cancelled(cancel_event)
        current_path = Path(current)
        # Reject links up front because the ISO and its manifest must remain reproducible.
        for name in dirs:
            if (current_path / name).is_symlink():
                raise DiskError(f"Symbolic links are not supported in the source: {current_path / name}")
        dirs[:] = sorted(
            name for name in dirs
            if not (exclude_generated and current_path == root and name == REDUNDANCY_DIR)
        )
        for name in sorted(names):
            _raise_if_cancelled(cancel_event)
            path = current_path / name
            # These are outputs produced by this tool, not source files to include in the manifest.
            if exclude_generated and current_path == root and name == MANIFEST_NAME:
                continue
            if path.is_symlink():
                raise DiskError(f"Symbolic links are not supported in the source: {path}")
            if path.is_file():
                files.append(path.relative_to(root).as_posix())
    return files


def _validate_iso_destination(image: Path) -> None:
    try:
        image.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DiskError(f"Could not create ISO destination directory {image.parent}: {exc}") from exc
    if image.exists():
        raise DiskError(f"ISO image already exists; choose another path: {image}")

    try:
        with tempfile.NamedTemporaryFile(
            prefix=".mdisktools-write-test-",
            dir=image.parent,
        ):
            pass
    except OSError as exc:
        raise DiskError(f"Cannot save an ISO in {image.parent}: {exc}") from exc


def _check_existing_parity_outputs(root: Path, cancel_event: threading.Event | None = None) -> None:
    redundancy = root / REDUNDANCY_DIR
    if not redundancy.exists():
        return
    if not redundancy.is_dir():
        raise DiskError(f"PAR2 output path is not a directory: {redundancy}")

    existing_outputs = list(redundancy.iterdir())
    content_root = root / "CONTENT"
    parity_root = content_root if content_root.is_dir() else root
    directories = sorted(
        path for path in parity_root.iterdir()
        if path.is_dir() and not path.is_symlink()
    )
    for directory in directories:
        _raise_if_cancelled(cancel_event)
        if not _content_files(directory, exclude_generated=False, cancel_event=cancel_event):
            continue
        prefix = f"{directory.name}."
        for output in existing_outputs:
            if output.name.startswith(prefix) and output.name.endswith(".par2"):
                raise DiskError(f"PAR2 output already exists; remove or move it before continuing: {output}")


def estimate_iso_size(
    source: Path,
    *,
    make_parity: bool = True,
    recovery: int = 15,
    callback: Log = print,
    cancel_event: threading.Event | None = None,
) -> int:
    source = source.expanduser().resolve()
    if not source.is_dir():
        raise DiskError(f"Source directory does not exist: {source}")
    if recovery < 1 or recovery > 100:
        raise DiskError("PAR2 recovery percentage must be between 1 and 100.")

    files = _content_files(source, cancel_event=cancel_event)
    if not files:
        raise DiskError(f"No regular files found in {source}")
    _log(f"Estimating size of {len(files)} source file(s)...", callback)
    source_size = 0
    source_padding = 0
    manifest_size = 0
    try:
        for name in files:
            _raise_if_cancelled(cancel_event)
            size = (source / name).stat().st_size
            source_size += size
            source_padding += (-size) % ISO_BLOCK_SIZE
            encoded_name = os.fsencode(name)
            escaped_name = encoded_name.replace(b"\\", b"\\\\").replace(b"\n", b"\\n")
            manifest_size += 67 + len(escaped_name) + int(escaped_name != encoded_name)
    except OSError as exc:
        raise DiskError(f"Could not estimate source size: {exc}") from exc

    parity_size = (source_size * recovery + 99) // 100 if make_parity else 0
    directory_count = 1
    for current, dirs, _ in os.walk(source, followlinks=False):
        _raise_if_cancelled(cancel_event)
        if Path(current) == source:
            dirs[:] = [name for name in dirs if name != REDUNDANCY_DIR]
        directory_count += len(dirs)

    parity_group_names: set[str] = set()
    if make_parity:
        content_prefix = ("CONTENT",) if (source / "CONTENT").is_dir() else ()
        for name in files:
            parts = Path(name).parts
            if len(parts) > len(content_prefix) + 1 and parts[:len(content_prefix)] == content_prefix:
                parity_group_names.add(parts[len(content_prefix)])
        directory_count += 1

    entry_count = len(files) + directory_count + 1 + 2 * len(parity_group_names)
    manifest_padding = (-manifest_size) % ISO_BLOCK_SIZE
    parity_padding = (-parity_size) % ISO_BLOCK_SIZE
    metadata_allowance = ISO_FIXED_OVERHEAD + entry_count * ISO_ENTRY_OVERHEAD
    estimated_size = source_size + parity_size + manifest_size
    estimated_size += source_padding + manifest_padding + parity_padding + metadata_allowance
    estimated_size = ((estimated_size + ISO_BLOCK_SIZE - 1) // ISO_BLOCK_SIZE) * ISO_BLOCK_SIZE
    overhead = estimated_size - source_size - parity_size
    allowance = f" plus {recovery}% PAR2 allowance" if make_parity else ""
    _log(
        f"Estimated ISO size: {estimated_size:,} bytes "
        f"(source {source_size:,} bytes{allowance}; includes an estimated {overhead:,} bytes "
        "for the manifest, block padding, and ISO filesystem overhead).",
        callback,
    )
    return estimated_size


def _iso_file_info(
    source: Path,
    name: str,
    *,
    make_parity: bool,
    content_prefix: tuple[str, ...],
) -> _IsoFileInfo:
    path = source / name
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise DiskError(f"Could not estimate source size: {exc}") from exc

    encoded_name = os.fsencode(name)
    escaped_name = encoded_name.replace(b"\\", b"\\\\").replace(b"\n", b"\\n")
    parts = Path(name).parts
    directories = frozenset("/".join(parts[:index]) for index in range(1, len(parts)))
    parity_group = None
    if make_parity and len(parts) > len(content_prefix) + 1 and parts[:len(content_prefix)] == content_prefix:
        parity_group = parts[len(content_prefix)]
    return _IsoFileInfo(
        name=name,
        size=size,
        block_padding=(-size) % ISO_BLOCK_SIZE,
        manifest_size=67 + len(escaped_name) + int(escaped_name != encoded_name),
        directories=directories,
        parity_group=parity_group,
    )


def _estimated_volume_size(
    volume: _IsoVolumeFiles,
    *,
    make_parity: bool,
    recovery: int,
    candidate: _IsoFileInfo | None = None,
) -> int:
    source_size = volume.source_size + (candidate.size if candidate else 0)
    source_padding = volume.block_padding + (candidate.block_padding if candidate else 0)
    manifest_size = volume.manifest_size + (candidate.manifest_size if candidate else 0)
    directories = volume.directories | (candidate.directories if candidate else frozenset())
    parity_groups = volume.parity_groups | (
        {candidate.parity_group} if candidate and candidate.parity_group else set()
    )
    file_count = len(volume.files) + (1 if candidate else 0)

    parity_size = (source_size * recovery + 99) // 100 if make_parity else 0
    directory_count = 1 + len(directories) + int(make_parity)
    entry_count = file_count + directory_count + 1 + 2 * len(parity_groups)
    manifest_padding = (-manifest_size) % ISO_BLOCK_SIZE
    parity_padding = (-parity_size) % ISO_BLOCK_SIZE
    estimated_size = source_size + parity_size + manifest_size
    estimated_size += source_padding + manifest_padding + parity_padding
    estimated_size += ISO_FIXED_OVERHEAD + entry_count * ISO_ENTRY_OVERHEAD
    return ((estimated_size + ISO_BLOCK_SIZE - 1) // ISO_BLOCK_SIZE) * ISO_BLOCK_SIZE


def _add_iso_file(volume: _IsoVolumeFiles, file_info: _IsoFileInfo) -> None:
    volume.files.append(file_info)
    volume.source_size += file_info.size
    volume.block_padding += file_info.block_padding
    volume.manifest_size += file_info.manifest_size
    volume.directories.update(file_info.directories)
    if file_info.parity_group:
        volume.parity_groups.add(file_info.parity_group)


def _iso_packing_capacity(capacity: int) -> int:
    usable_capacity = capacity * (100 - ISO_CAPACITY_MARGIN_PERCENT) // 100
    if usable_capacity <= 0:
        raise DiskError("Disc capacity is too small to apply the ISO safety margin.")
    return usable_capacity


def _pack_iso_files(
    source: Path,
    names: Sequence[str],
    capacity: int,
    *,
    make_parity: bool,
    recovery: int,
    cancel_event: threading.Event | None,
) -> list[_IsoVolumeFiles]:
    content_prefix = ("CONTENT",) if (source / "CONTENT").is_dir() else ()
    files = []
    for name in names:
        _raise_if_cancelled(cancel_event)
        files.append(
            _iso_file_info(
                source,
                name,
                make_parity=make_parity,
                content_prefix=content_prefix,
            )
        )
    files.sort(
        key=lambda item: (
            -(
                item.size
                + item.block_padding
                + item.manifest_size
                + ISO_ENTRY_OVERHEAD
                + ((item.size * recovery + 99) // 100 if make_parity else 0)
            ),
            item.name,
        )
    )

    volumes: list[_IsoVolumeFiles] = []
    for file_info in files:
        _raise_if_cancelled(cancel_event)
        for volume in volumes:
            if (
                _estimated_volume_size(
                    volume,
                    make_parity=make_parity,
                    recovery=recovery,
                    candidate=file_info,
                )
                <= capacity
            ):
                _add_iso_file(volume, file_info)
                break
        else:
            volume = _IsoVolumeFiles()
            required = _estimated_volume_size(
                volume,
                make_parity=make_parity,
                recovery=recovery,
                candidate=file_info,
            )
            if required > capacity:
                raise DiskError(
                    f"File cannot fit on one disc: {file_info.name} "
                    f"({required:,} bytes estimated, {capacity:,} bytes available)."
                )
            _add_iso_file(volume, file_info)
            volumes.append(volume)
    return volumes


def _make_manifest(
    root: Path,
    callback: Log,
    progress: Progress | None = None,
    cancel_event: threading.Event | None = None,
) -> None:
    files = _content_files(root, cancel_event=cancel_event)
    if not files:
        raise DiskError(f"No regular files found in {root}")
    try:
        total_bytes = 0
        for name in files:
            _raise_if_cancelled(cancel_event)
            total_bytes += (root / name).stat().st_size
    except OSError as exc:
        raise DiskError(f"Could not create checksum manifest: {exc}") from exc
    progress_total = total_bytes or len(files)
    _log(f"Hashing {len(files)} file(s)...", callback)
    bytes_hashed = 0
    last_percentage = -1

    def report_progress(current: int) -> None:
        nonlocal last_percentage
        percentage = min(100, current * 100 // progress_total)
        if progress is not None and percentage != last_percentage:
            progress(min(current, progress_total), progress_total)
            last_percentage = percentage

    report_progress(0)
    records: list[bytes] = []
    try:
        for index, name in enumerate(files, start=1):
            _raise_if_cancelled(cancel_event)
            path = root / name
            if total_bytes:
                digest = _hash_file(
                    path,
                    lambda count: report_progress(bytes_hashed + count),
                    cancel_event=cancel_event,
                )
                bytes_hashed += path.stat().st_size
            else:
                digest = _hash_file(path, cancel_event=cancel_event)
                report_progress(index)
            encoded_name = os.fsencode(name).replace(b"\\", b"\\\\").replace(b"\n", b"\\n")
            escaped = encoded_name != os.fsencode(name)
            record = digest.encode("ascii") + b"  " + encoded_name + b"\n"
            records.append((b"\\" if escaped else b"") + record)
    except OSError as exc:
        raise DiskError(f"Could not create checksum manifest: {exc}") from exc
    _raise_if_cancelled(cancel_event)
    report_progress(progress_total)
    # A leading backslash marks the GNU sha256sum escape convention for names.
    (root / MANIFEST_NAME).write_bytes(b"".join(records))
    _log(f"Wrote {root / MANIFEST_NAME}", callback)


def _create_parity_files(
    root: Path,
    recovery: int,
    block_size: int,
    callback: Log,
    file_progress: FileProgress | None = None,
    cancel_event: threading.Event | None = None,
) -> None:
    _raise_if_cancelled(cancel_event)
    par2 = _require_program("par2")
    redundancy = root / REDUNDANCY_DIR
    redundancy.mkdir(exist_ok=True)
    content_root = root / "CONTENT"
    # Prefer the conventional staged layout when it exists, otherwise use the source root.
    parity_root = content_root if content_root.is_dir() else root
    directories = sorted(
        path for path in parity_root.iterdir()
        if path.is_dir() and not path.is_symlink()
    )
    if not directories:
        _log("No top-level directories; skipping PAR2 files.", callback)
        return
    directory_files: list[tuple[Path, list[str]]] = []
    for directory in directories:
        _raise_if_cancelled(cancel_event)
        files = _content_files(directory, exclude_generated=False, cancel_event=cancel_event)
        if not files:
            _log(f"Skipping empty directory: {directory.name}", callback)
            continue
        directory_files.append((directory, files))

    total_files = sum(len(files) for _, files in directory_files)
    opened_files = 0

    def report_output(message: str) -> None:
        nonlocal opened_files
        status = message.strip()
        if file_progress is not None and status.startswith("Opening:"):
            opened_files += 1
            file_progress(opened_files, total_files, status.split(":", 1)[1].strip())
        elif _is_noisy_par2_status(status):
            return
        else:
            _log(message, callback)

    for directory, files in directory_files:
        _raise_if_cancelled(cancel_event)
        # PAR2 base names keep recovery archives together and separate them by directory.
        archive = (Path(REDUNDANCY_DIR) / f"{directory.name}.par2").as_posix()
        _log(f"Creating recovery data for {directory.name}...", callback)
        _run(
            [
                par2,
                "create",
                f"-r{recovery}",
                f"-s{block_size}",
                "-R",
                f"-B{root}",
                archive,
                str(directory),
            ],
            report_output,
            cwd=root,
            stream_stderr=True,
            cancel_event=cancel_event,
        )


def _stage_iso_volume(
    source: Path,
    volume: _IsoVolumeFiles,
    destination: Path,
    cancel_event: threading.Event | None,
) -> None:
    for file_info in volume.files:
        _raise_if_cancelled(cancel_event)
        original = source / file_info.name
        staged = destination / file_info.name
        staged.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(original, staged)
        except OSError:
            try:
                shutil.copy2(original, staged)
            except OSError as exc:
                raise DiskError(f"Could not stage source file {original}: {exc}") from exc


def _split_iso_path(image: Path, index: int) -> Path:
    return image.with_name(f"{image.stem}-{index:03d}{image.suffix}")


def _next_split_iso_paths(image: Path, volume_count: int) -> list[Path]:
    existing_indices: list[int] = []
    pattern = re.compile(rf"{re.escape(image.stem)}-(\d+){re.escape(image.suffix)}")
    if image.parent.is_dir():
        try:
            for existing in image.parent.iterdir():
                match = pattern.fullmatch(existing.name)
                if match:
                    existing_indices.append(int(match.group(1)))
        except OSError as exc:
            raise DiskError(f"Could not inspect existing ISO files in {image.parent}: {exc}") from exc

    next_index = max(existing_indices, default=0) + 1
    paths = [_split_iso_path(image, index) for index in range(next_index, next_index + volume_count)]
    while any(path.exists() or path.is_symlink() for path in paths):
        next_index = max(next_index + 1, max(existing_indices, default=0) + 1)
        paths = [_split_iso_path(image, index) for index in range(next_index, next_index + volume_count)]
    return paths


def _split_volume_label(label: str, index: int) -> str:
    suffix = f"_{index:03d}"
    prefix = label[: 32 - len(suffix)].rstrip("._-")
    return f"{prefix or 'V'}{suffix}"


def _create_split_images(
    source: Path,
    image: Path,
    label: str,
    capacity: int,
    *,
    make_parity: bool,
    recovery: int,
    block_size: int,
    work_dir: Path | None,
    resume: bool,
    callback: Log,
    cancel_event: threading.Event | None,
) -> None:
    names = _content_files(source, cancel_event=cancel_event)
    if not names:
        raise DiskError(f"No regular files found in {source}")
    temporary_parent = (work_dir or source.parent).expanduser().resolve()
    if not temporary_parent.is_dir():
        raise DiskError(f"Split work folder does not exist: {temporary_parent}")
    try:
        with tempfile.NamedTemporaryFile(prefix=".mdisktools-work-test-", dir=temporary_parent):
            pass
    except OSError as exc:
        raise DiskError(f"Cannot use split work folder {temporary_parent}: {exc}") from exc

    packing_capacity = _iso_packing_capacity(capacity)
    volumes = _pack_iso_files(
        source,
        names,
        packing_capacity,
        make_parity=make_parity,
        recovery=recovery,
        cancel_event=cancel_event,
    )
    resume_path = _split_resume_path(image)
    snapshot = _split_source_snapshot(source, names)
    expected_state: dict[str, object] = {
        "version": 2,
        "source": str(source),
        "image": str(image),
        "label": label,
        "capacity": capacity,
        "make_parity": make_parity,
        "recovery": recovery,
        "block_size": block_size,
        "files": snapshot,
    }
    completed_indices: set[int] = set()
    if resume:
        if not resume_path.is_file():
            raise DiskError(f"No interrupted split ISO build to resume: {resume_path}")
        state = _read_split_resume_state(resume_path)
        if any(state.get(key) != value for key, value in expected_state.items()):
            raise DiskError(
                "The source or split settings differ from the interrupted build. "
                f"Resume state was not changed: {resume_path}"
            )
        output_names = state.get("outputs")
        completed = state.get("completed")
        in_progress = state.get("in_progress")
        if (
            not isinstance(output_names, list)
            or len(output_names) != len(volumes)
            or any(not isinstance(name, str) for name in output_names)
            or not isinstance(completed, dict)
            or (in_progress is not None and type(in_progress) is not int)
        ):
            raise DiskError(f"Invalid split ISO resume state: {resume_path}")
        indices: list[int] = []
        pattern = re.compile(rf"{re.escape(image.stem)}-(\d+){re.escape(image.suffix)}")
        for name in output_names:
            match = pattern.fullmatch(name)
            if match is None:
                raise DiskError(f"Invalid output name in split ISO resume state: {name}")
            index = int(match.group(1))
            if name != _split_iso_path(image, index).name:
                raise DiskError(f"Invalid output name in split ISO resume state: {name}")
            indices.append(index)
        if not indices or indices != list(range(indices[0], indices[0] + len(indices))):
            raise DiskError(f"Invalid output sequence in split ISO resume state: {resume_path}")
        image_paths = [image.with_name(name) for name in output_names]
        completed_indices: set[int] = set()
        for raw_index, metadata in completed.items():
            try:
                index = int(raw_index)
            except (TypeError, ValueError) as exc:
                raise DiskError(f"Invalid completed-volume entry in resume state: {raw_index}") from exc
            if (
                str(index) != raw_index
                or index < 1
                or index > len(indices)
                or not isinstance(metadata, dict)
                or type(metadata.get("size")) is not int
                or type(metadata.get("mtime_ns")) is not int
            ):
                raise DiskError(f"Invalid completed-volume entry in resume state: {raw_index}")
            output = image_paths[index - 1]
            if output.is_symlink() or not output.is_file():
                raise DiskError(f"Completed ISO volume is missing or not a regular file: {output}")
            actual = output.stat()
            if actual.st_size != metadata["size"] or actual.st_mtime_ns != metadata["mtime_ns"]:
                raise DiskError(f"Completed ISO volume changed since the checkpoint: {output}")
            completed_indices.add(index)
        if in_progress in completed_indices or (
            in_progress is not None and not 1 <= in_progress <= len(indices)
        ):
            raise DiskError(f"Invalid in-progress volume in resume state: {resume_path}")
        for index, output in enumerate(image_paths, start=1):
            if index in completed_indices:
                continue
            if output.is_symlink():
                raise DiskError(f"Uncompleted ISO output is a symbolic link: {output}")
            if output.exists():
                if index != in_progress or not output.is_file():
                    raise DiskError(f"Unrecognized ISO output blocks resume: {output}")
                try:
                    output.unlink()
                except OSError as exc:
                    raise DiskError(f"Could not remove interrupted ISO volume {output}: {exc}") from exc
                _log(f"Removed incomplete ISO volume before resuming: {output}", callback)
        _remove_interrupted_split_staging(state, resume_path)
        state["completed"] = completed
        state["in_progress"] = None
        state["staging_dir"] = None
        state["staging_parent"] = str(temporary_parent)
        _write_split_resume_state(resume_path, state)
    else:
        if resume_path.exists():
            raise DiskError(
                f"An interrupted split ISO build exists at {resume_path}; "
                "resume it or remove the checkpoint before starting a new build."
            )
        image_paths = _next_split_iso_paths(image, len(volumes))
        for output in image_paths:
            _validate_iso_destination(output)
        state = {
            **expected_state,
            "outputs": [output.name for output in image_paths],
            "completed": {},
            "in_progress": None,
            "staging_dir": None,
            "staging_parent": str(temporary_parent),
        }

    mkisofs = _require_program("mkisofs", ("genisoimage",))
    _log(
        f"Packing {len(names)} file(s) into {len(volumes)} ISO image(s) "
        f"with a {ISO_CAPACITY_MARGIN_PERCENT}% safety margin "
        f"({packing_capacity:,} bytes usable of {capacity:,} bytes media capacity).",
        callback,
    )
    _log(f"Split ISO resume state: {resume_path}", callback)
    current_output: Path | None = None
    current_index: int | None = None
    try:
        if not resume:
            _write_split_resume_state(resume_path, state)
        with tempfile.TemporaryDirectory(prefix=".mdisktools-split-", dir=temporary_parent) as temporary:
            state["staging_dir"] = temporary
            state["staging_parent"] = str(temporary_parent)
            (Path(temporary) / ".mdisktools-owner").write_text(str(resume_path), encoding="utf-8")
            _write_split_resume_state(resume_path, state)
            for index, (volume, output) in enumerate(zip(volumes, image_paths, strict=True), start=1):
                if index in completed_indices:
                    _log(f"Skipping completed ISO volume {index}: {output}", callback)
                    continue
                current_output = output
                current_index = index
                state["in_progress"] = index
                _write_split_resume_state(resume_path, state)
                _raise_if_cancelled(cancel_event)
                staged_root = Path(temporary) / f"volume-{index:03d}"
                staged_root.mkdir()
                _stage_iso_volume(source, volume, staged_root, cancel_event)
                _make_manifest(staged_root, callback, cancel_event=cancel_event)
                if make_parity:
                    _create_parity_files(
                        staged_root,
                        recovery,
                        block_size,
                        callback,
                        cancel_event=cancel_event,
                    )

                volume_label = _split_volume_label(label, index)
                _log(f"Building ISO volume {index} of {len(volumes)}: {output}", callback)
                _run(
                    [
                        mkisofs,
                        "-udf",
                        "-allow-limited-size",
                        "-r",
                        "-V",
                        volume_label,
                        "-o",
                        str(output),
                        ".",
                    ],
                    callback,
                    cwd=staged_root,
                    stream_stderr=True,
                    cancel_event=cancel_event,
                )
                iso_size = output.stat().st_size
                if iso_size > capacity:
                    raise DiskError(
                        f"Generated ISO volume {index} exceeds the loaded disc capacity: "
                        f"{iso_size:,} bytes required, {capacity:,} bytes available."
                    )
                metadata = output.stat()
                state["completed"][str(index)] = {
                    "size": metadata.st_size,
                    "mtime_ns": metadata.st_mtime_ns,
                }
                state["in_progress"] = None
                _write_split_resume_state(resume_path, state)
                current_output = None
                current_index = None
                _log(f"ISO volume {index} created: {output} ({iso_size:,} bytes)", callback)
    except (DiskError, OSError) as exc:
        if current_output is not None:
            try:
                current_output.unlink(missing_ok=True)
            except OSError as exc:
                raise DiskError(
                    f"Could not remove incomplete split image {current_output}: {exc}"
                ) from exc
            if current_index is not None:
                state["completed"].pop(str(current_index), None)
            state["in_progress"] = None
            state["staging_dir"] = None
            state["staging_parent"] = str(temporary_parent)
            _write_split_resume_state(resume_path, state)
        _log(f"Split ISO build stopped: {exc}", callback)
        raise
    try:
        resume_path.unlink()
    except OSError as exc:
        raise DiskError(f"Could not remove completed split ISO resume state {resume_path}: {exc}") from exc
    _log("All split ISO volumes completed.", callback)


def create_disk(
    source: Path,
    image: Path,
    label: str,
    device: str,
    *,
    burn: bool = False,
    split: bool = False,
    resume: bool = False,
    work_dir: Path | None = None,
    capacity_gb: int | None = None,
    log_file: Path | None = None,
    writer: Writer = "cdrskin",
    make_parity: bool = True,
    recovery: int = 15,
    block_size: int = 4_194_304,
    callback: Log = print,
    progress: Progress | None = None,
    file_progress: FileProgress | None = None,
    cancel_event: threading.Event | None = None,
    before_write: Callable[[], bool] | None = None,
) -> None:
    _raise_if_cancelled(cancel_event)
    source = source.expanduser().resolve()
    image = image.expanduser().resolve()
    if not source.is_dir():
        raise DiskError(f"Source directory does not exist: {source}")
    if image == source or source in image.parents:
        raise DiskError("The ISO image must be outside the source directory.")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,31}", label):
        raise DiskError("Label must be 1-32 characters: letters, digits, dot, _ or -.")
    if recovery < 1 or recovery > 100:
        raise DiskError("PAR2 recovery percentage must be between 1 and 100.")
    if block_size < 1:
        raise DiskError("PAR2 block size must be a positive number of bytes.")
    if work_dir is not None and not split:
        raise DiskError("A split work folder can only be used with split mode.")
    if resume and not split:
        raise DiskError("Resuming an interrupted build requires split mode.")
    if resume and burn:
        raise DiskError("Resuming a split build cannot burn a disc.")
    if capacity_gb is not None and not split:
        raise DiskError("A target ISO capacity can only be used with split mode.")
    if capacity_gb is not None and capacity_gb not in ISO_CAPACITY_OPTIONS_GB:
        choices = ", ".join(str(size) for size in ISO_CAPACITY_OPTIONS_GB)
        raise DiskError(f"Target ISO capacity must be one of: {choices} GB.")

    process_log = (
        log_file.expanduser().resolve()
        if log_file is not None
        else image.with_name(f"{image.name}.log")
    )
    if (
        process_log == image
        or process_log == _split_resume_path(image)
        or process_log == source
        or source in process_log.parents
    ):
        raise DiskError("The process log must be outside the source directory and separate from the ISO.")
    try:
        process_log.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DiskError(f"Could not create process log directory {process_log.parent}: {exc}") from exc
    callback = _process_log_callback(callback, process_log)
    _log(f"Process log: {process_log}", callback)

    split_capacity: int | None = None
    if split:
        if capacity_gb is None:
            split_capacity = _media_capacity(device, callback)
        else:
            split_capacity = capacity_gb * 1_000_000_000
            _log(
                f"Using selected target capacity: {capacity_gb} GB "
                f"({split_capacity:,} bytes).",
                callback,
            )
        estimated_size = estimate_iso_size(
            source,
            make_parity=make_parity,
            recovery=recovery,
            callback=callback,
            cancel_event=cancel_event,
        )
        if resume or estimated_size > split_capacity:
            if burn:
                raise DiskError(
                    "The source needs multiple ISO images for this disc. Split mode creates the "
                    "images only; disable burning and create them first."
                )
            _create_split_images(
                source,
                image,
                label,
                split_capacity,
                make_parity=make_parity,
                recovery=recovery,
                block_size=block_size,
                work_dir=work_dir,
                resume=resume,
                callback=callback,
                cancel_event=cancel_event,
            )
            return

    # Validate output locations before producing a manifest or recovery data.
    _validate_iso_destination(image)
    if make_parity:
        _check_existing_parity_outputs(source, cancel_event)

    _make_manifest(source, callback, progress, cancel_event)
    if make_parity:
        _create_parity_files(source, recovery, block_size, callback, file_progress, cancel_event)

    mkisofs = _require_program("mkisofs", ("genisoimage",))
    try:
        _run(
            [
                mkisofs,
                "-udf",
                "-allow-limited-size",
                "-r",
                "-V",
                label,
                "-o",
                str(image),
                ".",
            ],
            callback,
            cwd=source,
            stream_stderr=True,
            cancel_event=cancel_event,
        )
    except OperationCancelled:
        try:
            image.unlink(missing_ok=True)
        except OSError as exc:
            raise DiskError(f"Operation cancelled, but partial ISO could not be removed: {exc}") from exc
        raise
    _log(f"ISO image created: {image}", callback)

    if split_capacity is not None:
        iso_size = image.stat().st_size
        if iso_size > split_capacity:
            if burn:
                try:
                    image.unlink()
                except OSError as exc:
                    raise DiskError(f"ISO exceeds disc capacity and could not be removed: {exc}") from exc
                raise DiskError(
                    "The completed ISO exceeds the loaded disc capacity. Split mode can create "
                    "multiple ISO images, but does not burn them; disable burning and retry."
                )
            try:
                image.unlink()
            except OSError as exc:
                raise DiskError(f"ISO exceeds disc capacity and could not be removed: {exc}") from exc
            _create_split_images(
                source,
                image,
                label,
                split_capacity,
                make_parity=make_parity,
                recovery=recovery,
                block_size=block_size,
                work_dir=work_dir,
                resume=resume,
                callback=callback,
                cancel_event=cancel_event,
            )
            return

    if burn:
        _raise_if_cancelled(cancel_event)
        if before_write is not None and not before_write():
            raise OperationCancelled("Operation cancelled before disc writing began.")
        write_iso(image, device, writer=writer, callback=callback)


def write_iso(
    image: Path,
    device: str,
    *,
    writer: Writer = "cdrskin",
    callback: Log = print,
) -> None:
    image = image.expanduser().resolve()
    if not image.is_file():
        raise DiskError(f"ISO image does not exist or is not a file: {image}")

    if writer == "cdrskin":
        program = _require_program("cdrskin")
        command = [program, "-v", f"dev={device}", str(image)]
    elif writer == "growisofs":
        program = _require_program("growisofs")
        command = [program, "-dvd-compat", "-speed=4", "-Z", f"{device}={image}"]
    else:
        raise DiskError(f"Unsupported disc writer: {writer}")
    _log(
        f"About to write {image} to {device}. This will overwrite the disc.",
        callback,
    )
    _run(command, callback, stream_stderr=True)
    _log("Disc writing completed.", callback)


def _parse_media_capacity(output: str) -> int:
    free_blocks = re.search(
        r"^\s*Free Blocks:\s*([\d,]+)\s*\*\s*2KB\b",
        output,
        re.IGNORECASE | re.MULTILINE,
    )
    if free_blocks:
        return int(free_blocks.group(1).replace(",", "")) * 2048

    read_capacity = re.search(
        r"^\s*READ CAPACITY:\s*([\d,]+)\s*\*\s*(?:2KB|2048)(?:\s*=\s*([\d,]+))?",
        output,
        re.IGNORECASE | re.MULTILINE,
    )
    if read_capacity:
        blocks = int(read_capacity.group(1).replace(",", ""))
        capacity = (
            int(read_capacity.group(2).replace(",", ""))
            if read_capacity.group(2)
            else blocks * 2048
        )
        if capacity > 0:
            return capacity
    raise DiskError("Could not determine writable media capacity from dvd+rw-mediainfo output.")


def _append_media_log(
    log_file: Path,
    command: Sequence[str],
    output: str,
    return_code: int,
) -> None:
    log_file = log_file.expanduser().resolve()
    try:
        with log_file.open("a", encoding="utf-8") as logfile:
            if logfile.tell():
                logfile.write("\n")
            logfile.write(f"--- {datetime.now().astimezone().isoformat(timespec='seconds')} ---\n")
            logfile.write("$ " + " ".join(command) + "\n")
            logfile.write(f"Exit status: {return_code}\n")
            logfile.write(output)
            if output and not output.endswith("\n"):
                logfile.write("\n")
    except OSError as exc:
        raise DiskError(f"Could not write media information log {log_file}: {exc}") from exc


def _media_capacity(
    device: str,
    callback: Log,
    log_file: Path | None = None,
) -> int:
    mediainfo = _require_program("dvd+rw-mediainfo")
    command = [mediainfo, device]
    _log("$ " + " ".join(command), callback)
    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            check=False,
        )
    except OSError as exc:
        raise DiskError(f"Could not start dvd+rw-mediainfo: {exc}") from exc

    output = result.stdout or ""
    if log_file is not None:
        _append_media_log(log_file, command, output, result.returncode)
    for line in output.splitlines():
        _log(line, callback)
    if result.returncode:
        raise DiskError(f"dvd+rw-mediainfo failed with exit status {result.returncode}.")
    return _parse_media_capacity(output)


def check_iso_fit(
    image: Path,
    device: str,
    *,
    callback: Log = print,
    log_file: Path | None = None,
) -> None:
    image = image.expanduser().resolve()
    if not image.is_file():
        raise DiskError(f"ISO image does not exist or is not a file: {image}")

    iso_size = image.stat().st_size
    capacity = _media_capacity(device, callback, log_file)
    if iso_size > capacity:
        raise DiskError(
            f"ISO image does not fit the media in {device}: "
            f"{iso_size:,} bytes required, {capacity:,} bytes available."
        )
    _log(
        f"ISO fits the media in {device}: "
        f"{iso_size:,} bytes required, {capacity:,} bytes available.",
        callback,
    )


def _mount_with_udisks(device: str, callback: Log) -> Path:
    udisksctl = _require_program("udisksctl")
    _log(f"Mounting {device} with udisksctl...", callback)
    try:
        result = subprocess.run(
            [udisksctl, "mount", "-b", device],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            check=False,
        )
    except OSError as exc:
        raise DiskError(f"Could not start udisksctl: {exc}") from exc
    output = result.stdout.strip()
    if output:
        _log(output, callback)
    if result.returncode:
        raise DiskError(
            f"Could not mount {device}. Mount the disc manually and pass --mount-point."
        )
    match = re.search(r"\bat (/.+)\.$", output)
    if not match:
        raise DiskError(
            "Could not determine the mount point. Mount the disc manually and pass --mount-point."
        )
    # udisksctl may succeed while reporting a path that is no longer available.
    mount_point = Path(match.group(1))
    if not mount_point.is_dir():
        raise DiskError(f"Reported mount point is not a directory: {mount_point}")
    return mount_point


def _hash_file(
    path: Path,
    progress: Callable[[int], None] | None = None,
    *,
    cancel_event: threading.Event | None = None,
) -> str:
    digest = hashlib.sha256()
    bytes_hashed = 0
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            _raise_if_cancelled(cancel_event)
            digest.update(chunk)
            bytes_hashed += len(chunk)
            if progress is not None:
                progress(bytes_hashed)
    return digest.hexdigest()


def _decode_manifest_name(name: bytes) -> bytes:
    decoded = bytearray()
    index = 0
    while index < len(name):
        if name[index] != ord("\\"):
            decoded.append(name[index])
            index += 1
            continue
        # Restore filename characters escaped according to the GNU sha256sum format.
        index += 1
        if index == len(name) or name[index] not in (ord("\\"), ord("n"), ord("r")):
            raise ValueError("invalid filename escape")
        decoded.append({ord("\\"): ord("\\"), ord("n"): ord("\n"), ord("r"): ord("\r")}[name[index]])
        index += 1
    return bytes(decoded)


def _check_manifest(mount_point: Path, callback: Log) -> None:
    manifest = mount_point / MANIFEST_NAME
    if not manifest.is_file():
        raise DiskError(f"Manifest not found on mounted disc: {manifest}")
    _log(f"Checking checksums in {manifest}...", callback)
    try:
        # Remove only the final synthetic split element, not an intentional blank record.
        lines = manifest.read_bytes().split(b"\n")
        if lines and not lines[-1]:
            lines.pop()
    except OSError as exc:
        raise DiskError(f"Could not read checksum manifest: {exc}") from exc
    ok_count = 0
    failures: list[str] = []
    for line in lines:
        escaped = line.startswith(b"\\")
        record = line[1:] if escaped else line
        digest, separator, encoded_name = record.partition(b"  ")
        try:
            if not separator or not re.fullmatch(rb"[0-9a-fA-F]{64}", digest):
                raise ValueError("invalid checksum record")
            name = _decode_manifest_name(encoded_name) if escaped else encoded_name
            relative = Path(os.fsdecode(name))
            # Paths in the manifest must stay inside the mounted disc.
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError("unsafe path in manifest")
            target = mount_point / relative
            if target.is_symlink() or not target.is_file():
                raise OSError("file is missing or is not a regular file")
            actual = _hash_file(target)
            if actual.lower() != digest.decode("ascii").lower():
                raise ValueError("checksum mismatch")
        except (OSError, ValueError) as exc:
            detail = f"{os.fsdecode(encoded_name)}: FAILED ({exc})"
            failures.append(detail)
            _log(detail, callback)
        else:
            ok_count += 1
    _log(f"Checksum results: {ok_count} OK, {len(failures)} failed.", callback)
    if not lines:
        failures.append("manifest contains no checksum records")
    if failures:
        raise DiskError("Checksum verification failed.")


def verify_disk(
    device: str,
    mount_point: Path | None = None,
    *,
    callback: Log = print,
    progress: Progress | None = None,
) -> None:
    dd = _require_program("dd")
    # A full-device read detects drive/read errors before inspecting file checksums.
    _log(f"Reading the entire disc from {device}...", callback)
    total_bytes = _device_size_bytes(device)

    def report_read_output(message: str) -> None:
        for line in re.split(r"[\r\n]+", message):
            if not line:
                continue
            current = _dd_progress_bytes(line)
            if current is None:
                _log(line, callback)
            elif progress is None:
                _log(line, callback)
            else:
                if total_bytes:
                    progress(min(current, total_bytes), total_bytes)
                else:
                    progress(current, 0)

    if progress is not None:
        progress(0, total_bytes or 0)
    _run(
        [dd, f"if={device}", "of=/dev/null", "bs=2048", "conv=noerror,sync", "status=progress"],
        report_read_output,
        stream_stderr=True,
    )
    if progress is not None and total_bytes:
        progress(total_bytes, total_bytes)
    if mount_point is None:
        mount_point = _mount_with_udisks(device, callback)
    else:
        mount_point = mount_point.expanduser().resolve()
        if not mount_point.is_dir():
            raise DiskError(f"Mount point does not exist: {mount_point}")
    _check_manifest(mount_point, callback)
    _log("Disc read and checksum verification completed successfully.", callback)


_GUI_SETTINGS_TYPES: dict[str, type] = {
    "source": str,
    "image": str,
    "work_dir": str,
    "label": str,
    "device": str,
    "iso_capacity": str,
    "writer": str,
    "split": bool,
    "parity": bool,
    "burn": bool,
    "resume": bool,
    "create_log": str,
    "prepared_image": str,
    "media_log": str,
    "mount_point": str,
    "cli_operation": str,
    "selected_tab": int,
}


def _gui_cli_commands(settings: dict[str, object]) -> dict[str, str | None]:
    python = sys.executable or "python3"
    script = str(Path(__file__).resolve())

    def command(parts: list[str]) -> str:
        return shlex.join([python, script, *parts])

    commands: dict[str, str | None] = {}
    source = str(settings["source"]).strip()
    image = str(settings["image"]).strip()
    if source and image:
        create = ["create", "--source", source, "--iso", image]
        for option, key in (
            ("--label", "label"),
            ("--device", "device"),
            ("--writer", "writer"),
        ):
            value = str(settings[key]).strip()
            if value:
                create.extend((option, value))
        if settings["split"]:
            create.append("--split")
            capacity = str(settings["iso_capacity"])
            if capacity.endswith(" GB"):
                create.extend(("--capacity-gb", capacity[:-3]))
            work_dir = str(settings["work_dir"]).strip()
            if work_dir:
                create.extend(("--work-dir", work_dir))
            if settings["resume"]:
                create.append("--resume")
        if not settings["parity"]:
            create.append("--no-par2")
        if settings["burn"]:
            create.append("--burn")
        create_log = str(settings["create_log"]).strip()
        if create_log:
            create.extend(("--log-file", create_log))
        commands["create"] = command(create)
    else:
        commands["create"] = None

    prepared = str(settings["prepared_image"]).strip()
    device = str(settings["device"]).strip() or "/dev/sr0"
    writer = str(settings["writer"]).strip() or "cdrskin"
    commands["write"] = (
        command(["write", "--iso", prepared, "--device", device, "--writer", writer])
        if prepared
        else None
    )
    if prepared:
        check_fit = ["check-fit", "--iso", prepared, "--device", device]
        media_log = str(settings["media_log"]).strip()
        if media_log:
            check_fit.extend(("--log-file", media_log))
        commands["check-fit"] = command(check_fit)
    else:
        commands["check-fit"] = None
    verify = ["verify", "--device", device]
    mount_point = str(settings["mount_point"]).strip()
    if mount_point:
        verify.extend(("--mount-point", mount_point))
    commands["verify"] = command(verify)
    return commands


def _write_gui_settings(path: Path, settings: dict[str, object]) -> None:
    comments = [
        "# MdiskTools settings profile v1",
        "# Copy/paste one of these commands to run the matching workflow in a terminal:",
    ]
    for operation, cli_command in _gui_cli_commands(settings).items():
        comments.append(f"# CLI {operation}: {cli_command or 'unavailable; fill in the required GUI path first'}")
    content = "\n".join(comments) + "\n" + json.dumps(
        {"version": 1, "settings": settings},
        indent=2,
        sort_keys=True,
    ) + "\n"
    try:
        path.write_text(content, encoding="utf-8")
    except OSError as exc:
        raise DiskError(f"Could not save settings profile {path}: {exc}") from exc


def _read_gui_settings(path: Path) -> dict[str, object]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        profile = json.loads("\n".join(line for line in lines if not line.lstrip().startswith("#")))
    except (OSError, json.JSONDecodeError) as exc:
        raise DiskError(f"Could not read settings profile {path}: {exc}") from exc
    if (
        not isinstance(profile, dict)
        or profile.get("version") != 1
        or not isinstance(profile.get("settings"), dict)
    ):
        raise DiskError(f"Unsupported or invalid settings profile: {path}")
    settings = profile["settings"]
    if set(settings) != set(_GUI_SETTINGS_TYPES) or any(
        type(settings[key]) is not expected_type for key, expected_type in _GUI_SETTINGS_TYPES.items()
    ):
        raise DiskError(f"Invalid settings fields in profile: {path}")
    return settings


def _launch_gui() -> int:
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk
    except ImportError as exc:
        print(f"Tkinter is not available: {exc}", file=sys.stderr)
        return 2

    class DiskApp:
        def __init__(self, root: tk.Tk) -> None:
            self.root = root
            self.root.title("MdiskTools")
            self.root.minsize(720, 560)
            self.messages: queue.Queue[tuple[str, str]] = queue.Queue()
            self.busy = False
            self.progress_description: str | None = None
            self.current_operation: OperationControl | None = None

            default_label = _volume_label("Archive")
            downloads = Path.home() / "Downloads"
            self.source = tk.StringVar()
            self.image = tk.StringVar(value=str(downloads / f"{default_label}.iso"))
            self.work_dir = tk.StringVar()
            self.create_log = tk.StringVar()
            self.label = tk.StringVar(value=default_label)
            self.device = tk.StringVar(value="/dev/sr0")
            self.mount_point = tk.StringVar()
            self.parity = tk.BooleanVar(value=True)
            self.burn = tk.BooleanVar(value=False)
            self.split = tk.BooleanVar(value=False)
            self.resume = tk.BooleanVar(value=False)
            self.iso_capacity = tk.StringVar(value="Auto (loaded media)")
            self.writer = tk.StringVar(value="cdrskin")

            notebook = ttk.Notebook(root)
            self.notebook = notebook
            notebook.pack(fill="both", expand=True, padx=10, pady=10)
            create_tab = ttk.Frame(notebook, padding=12)
            verify_tab = ttk.Frame(notebook, padding=12)
            write_tab = ttk.Frame(notebook, padding=12)
            notebook.add(create_tab, text="Create disk")
            notebook.add(write_tab, text="Write ISO")
            notebook.add(verify_tab, text="Verify disk")

            self._path_row(create_tab, 0, "Source directory", self.source, self._choose_source)
            self._path_row(create_tab, 1, "ISO image", self.image, self._choose_image)
            self._path_row(create_tab, 2, "Split work folder (optional)", self.work_dir, self._choose_work_dir)
            self._entry_row(create_tab, 3, "Volume label", self.label)
            self._entry_row(create_tab, 4, "Optical device", self.device)
            ttk.Label(create_tab, text="ISO target capacity").grid(
                row=5, column=0, sticky="w", padx=(0, 8), pady=5
            )
            ttk.Combobox(
                create_tab,
                textvariable=self.iso_capacity,
                values=(
                    "Auto (loaded media)",
                    *(f"{size} GB" for size in ISO_CAPACITY_OPTIONS_GB),
                ),
                state="readonly",
            ).grid(row=5, column=1, sticky="w", pady=5)
            ttk.Label(create_tab, text="Disc writer").grid(
                row=6, column=0, sticky="w", padx=(0, 8), pady=5
            )
            ttk.Combobox(
                create_tab,
                textvariable=self.writer,
                values=("cdrskin", "growisofs"),
                state="readonly",
            ).grid(row=6, column=1, sticky="w", pady=5)
            ttk.Checkbutton(
                create_tab,
                text="Split oversized sources into multiple ISOs",
                variable=self.split,
            ).grid(row=7, column=0, columnspan=3, sticky="w", pady=4)
            ttk.Checkbutton(create_tab, text="Create PAR2 recovery files (15%)", variable=self.parity).grid(
                row=8, column=0, columnspan=3, sticky="w", pady=4
            )
            ttk.Checkbutton(create_tab, text="Burn ISO after creating it", variable=self.burn).grid(
                row=9, column=0, columnspan=3, sticky="w", pady=4
            )
            ttk.Checkbutton(
                create_tab,
                text="Resume an interrupted split ISO build",
                variable=self.resume,
            ).grid(row=10, column=0, columnspan=3, sticky="w", pady=4)
            self._path_row(create_tab, 11, "Process log (optional)", self.create_log, self._choose_create_log)
            self.create_button = ttk.Button(create_tab, text="Create image", command=self._create)
            self.create_button.grid(row=12, column=0, sticky="w", pady=10)
            self.estimate_button = ttk.Button(create_tab, text="Quick size estimate", command=self._estimate)
            self.estimate_button.grid(row=12, column=1, sticky="w", padx=(8, 0), pady=10)
            create_tab.columnconfigure(1, weight=1)

            self.prepared_image = tk.StringVar()
            self._path_row(write_tab, 0, "Prepared ISO", self.prepared_image, self._choose_prepared_image)
            self._entry_row(write_tab, 1, "Optical device", self.device)
            self.media_log = tk.StringVar()
            self._path_row(write_tab, 2, "Media info log (optional)", self.media_log, self._choose_media_log)
            ttk.Label(write_tab, text="Disc writer").grid(
                row=3, column=0, sticky="w", padx=(0, 8), pady=5
            )
            ttk.Combobox(
                write_tab,
                textvariable=self.writer,
                values=("cdrskin", "growisofs"),
                state="readonly",
            ).grid(row=3, column=1, sticky="w", pady=5)
            self.check_fit_button = ttk.Button(write_tab, text="Check ISO fit", command=self._check_fit)
            self.check_fit_button.grid(row=4, column=0, sticky="w", pady=10)
            self.write_button = ttk.Button(write_tab, text="Write ISO", command=self._write)
            self.write_button.grid(row=4, column=1, sticky="w", padx=(8, 0), pady=10)
            write_tab.columnconfigure(1, weight=1)

            self._entry_row(verify_tab, 0, "Optical device", self.device)
            self._path_row(verify_tab, 1, "Mount point (optional)", self.mount_point, self._choose_mount)
            ttk.Label(
                verify_tab,
                text="Leave the mount point blank to let udisksctl mount the disc.",
                wraplength=650,
            ).grid(row=2, column=0, columnspan=3, sticky="w", pady=6)
            self.verify_button = ttk.Button(verify_tab, text="Read and verify", command=self._verify)
            self.verify_button.grid(row=3, column=0, sticky="w", pady=10)
            verify_tab.columnconfigure(1, weight=1)

            settings_frame = ttk.Frame(root, padding=(10, 0, 10, 6))
            settings_frame.pack(fill="x")
            ttk.Button(settings_frame, text="Save settings…", command=self._save_settings).pack(
                side="left"
            )
            ttk.Button(settings_frame, text="Restore settings…", command=self._restore_settings).pack(
                side="left", padx=(6, 0)
            )
            self.cli_operation = tk.StringVar(value="Create")
            ttk.Combobox(
                settings_frame,
                textvariable=self.cli_operation,
                values=("Create", "Write", "Check ISO fit", "Verify"),
                state="readonly",
                width=14,
            ).pack(side="left", padx=(12, 4))
            ttk.Button(settings_frame, text="Copy CLI command", command=self._copy_cli_command).pack(
                side="left"
            )

            log_frame = ttk.LabelFrame(root, text="Progress", padding=8)
            log_frame.pack(fill="both", expand=True, padx=10, pady=(0, 10))
            self.hash_progress = tk.DoubleVar(value=0)
            self.progress_label = tk.StringVar()
            self.progress_bar = ttk.Progressbar(
                log_frame,
                mode="determinate",
                maximum=100,
                variable=self.hash_progress,
            )
            self.progress_bar.pack(fill="x", pady=(0, 4))
            ttk.Label(log_frame, textvariable=self.progress_label).pack(anchor="w")
            self.cancel_button = ttk.Button(
                log_frame,
                text="Cancel",
                command=self._cancel,
                state="disabled",
            )
            self.cancel_button.pack(anchor="e", pady=(4, 0))
            self.log = tk.Text(log_frame, height=12, wrap="word", state="disabled")
            scrollbar = ttk.Scrollbar(log_frame, command=self.log.yview)
            self.log.configure(yscrollcommand=scrollbar.set)
            self.log.pack(side="left", fill="both", expand=True)
            scrollbar.pack(side="right", fill="y")
            # Tkinter widgets must be updated by the GUI thread, so the poller transfers worker messages.
            root.after(100, self._poll)

        @staticmethod
        def _entry_row(parent, row, label, variable):
            ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=5)
            ttk.Entry(parent, textvariable=variable).grid(row=row, column=1, sticky="ew", pady=5)

        def _path_row(self, parent, row, label, variable, choose):
            self._entry_row(parent, row, label, variable)
            ttk.Button(parent, text="Browse…", command=choose).grid(row=row, column=2, padx=(8, 0), pady=5)

        def _set_progress_mode(self, mode: str) -> None:
            if self.progress_bar.cget("mode") == mode:
                return
            self.progress_bar.stop()
            self.progress_bar.configure(mode=mode)
            if mode == "indeterminate":
                self.progress_bar.start()

        def _choose_source(self):
            selected = Path(self.source.get()).expanduser() if self.source.get() else None
            media_root = Path("/run/media")
            initialdir = selected if selected and selected.is_dir() else media_root
            if not initialdir.is_dir():
                initialdir = Path.home()
            path = filedialog.askdirectory(
                title="Choose source directory",
                initialdir=str(initialdir),
            )
            if path:
                source = Path(path).expanduser().resolve()
                label = _volume_label(source.name)
                self.source.set(str(source))
                self.label.set(label)
                self.image.set(str(Path.home() / "Downloads" / f"{label}.iso"))

        def _choose_image(self):
            downloads = Path.home() / "Downloads"
            initialdir = downloads if downloads.is_dir() else Path.home()
            path = filedialog.asksaveasfilename(
                title="Save ISO image",
                initialdir=str(initialdir),
                initialfile=Path(self.image.get()).name,
                defaultextension=".iso",
                filetypes=[("ISO images", "*.iso"), ("All files", "*")],
            )
            if path:
                self.image.set(path)

        def _choose_work_dir(self):
            selected = Path(self.work_dir.get()).expanduser() if self.work_dir.get() else None
            source = Path(self.source.get()).expanduser() if self.source.get() else None
            initialdir = selected if selected and selected.is_dir() else source.parent if source else Path.home()
            if not initialdir.is_dir():
                initialdir = Path.home()
            path = filedialog.askdirectory(
                title="Choose split ISO work folder",
                initialdir=str(initialdir),
            )
            if path:
                self.work_dir.set(path)

        def _choose_create_log(self):
            image = Path(self.image.get()).expanduser() if self.image.get() else None
            initialdir = image.parent if image and image.parent.is_dir() else Path.home()
            initialfile = f"{image.name}.log" if image else "mdisktools-create.log"
            path = filedialog.asksaveasfilename(
                title="Save process log",
                initialdir=str(initialdir),
                initialfile=initialfile,
                defaultextension=".log",
                filetypes=[("Log files", "*.log"), ("All files", "*")],
                confirmoverwrite=False,
            )
            if path:
                self.create_log.set(path)

        def _choose_prepared_image(self):
            path = filedialog.askopenfilename(
                title="Choose prepared ISO image",
                filetypes=[("ISO images", "*.iso"), ("All files", "*")],
            )
            if path:
                self.prepared_image.set(path)

        def _choose_media_log(self):
            downloads = Path.home() / "Downloads"
            initialdir = downloads if downloads.is_dir() else Path.home()
            path = filedialog.asksaveasfilename(
                title="Append media information log",
                initialdir=str(initialdir),
                initialfile="media.txt",
                filetypes=[("Text files", "*.txt"), ("All files", "*")],
                confirmoverwrite=False,
            )
            if path:
                self.media_log.set(path)

        def _choose_mount(self):
            path = filedialog.askdirectory(title="Choose mounted disc directory")
            if path:
                self.mount_point.set(path)

        def _settings_values(self) -> dict[str, object]:
            return {
                "source": self.source.get(),
                "image": self.image.get(),
                "work_dir": self.work_dir.get(),
                "label": self.label.get(),
                "device": self.device.get(),
                "iso_capacity": self.iso_capacity.get(),
                "writer": self.writer.get(),
                "split": self.split.get(),
                "parity": self.parity.get(),
                "burn": self.burn.get(),
                "resume": self.resume.get(),
                "create_log": self.create_log.get(),
                "prepared_image": self.prepared_image.get(),
                "media_log": self.media_log.get(),
                "mount_point": self.mount_point.get(),
                "cli_operation": self.cli_operation.get(),
                "selected_tab": self.notebook.index("current"),
            }

        def _save_settings(self):
            path = filedialog.asksaveasfilename(
                title="Save MdiskTools settings",
                initialfile="mdisktools-settings.mdisktools",
                defaultextension=".mdisktools",
                filetypes=[("MdiskTools settings", "*.mdisktools"), ("All files", "*")],
            )
            if not path:
                return
            try:
                _write_gui_settings(Path(path), self._settings_values())
            except DiskError as exc:
                messagebox.showerror("Could not save settings", str(exc))
                return
            messagebox.showinfo("Settings saved", f"Settings and CLI commands saved to {path}")

        def _restore_settings(self):
            path = filedialog.askopenfilename(
                title="Restore MdiskTools settings",
                filetypes=[("MdiskTools settings", "*.mdisktools"), ("All files", "*")],
            )
            if not path:
                return
            try:
                settings = _read_gui_settings(Path(path))
            except DiskError as exc:
                messagebox.showerror("Could not restore settings", str(exc))
                return
            if (
                settings["iso_capacity"] not in ("Auto (loaded media)", "25 GB", "50 GB", "100 GB")
                or settings["writer"] not in ("cdrskin", "growisofs")
                or settings["cli_operation"] not in ("Create", "Write", "Check ISO fit", "Verify")
                or settings["selected_tab"] not in (0, 1, 2)
            ):
                messagebox.showerror("Could not restore settings", "The settings profile has unsupported selections.")
                return
            for key, variable in (
                ("source", self.source),
                ("image", self.image),
                ("work_dir", self.work_dir),
                ("create_log", self.create_log),
                ("label", self.label),
                ("device", self.device),
                ("iso_capacity", self.iso_capacity),
                ("writer", self.writer),
                ("prepared_image", self.prepared_image),
                ("media_log", self.media_log),
                ("mount_point", self.mount_point),
                ("cli_operation", self.cli_operation),
            ):
                variable.set(settings[key])
            for key, variable in (
                ("split", self.split),
                ("resume", self.resume),
                ("parity", self.parity),
                ("burn", self.burn),
            ):
                variable.set(settings[key])
            self.notebook.select(settings["selected_tab"])
            messagebox.showinfo("Settings restored", f"Settings restored from {path}")

        def _copy_cli_command(self):
            operations = {
                "Create": "create",
                "Write": "write",
                "Check ISO fit": "check-fit",
                "Verify": "verify",
            }
            operation = operations[self.cli_operation.get()]
            cli_command = _gui_cli_commands(self._settings_values())[operation]
            if cli_command is None:
                messagebox.showerror(
                    "Missing input",
                    "Choose the required source and ISO paths before copying this command.",
                )
                return
            self.root.clipboard_clear()
            self.root.clipboard_append(cli_command)
            messagebox.showinfo("CLI command copied", "The command is ready to paste into a terminal.")

        def _start(
            self,
            task: Callable[[OperationControl], None],
            *,
            cancellable: bool = False,
        ):
            if self.busy:
                return
            self.busy = True
            control = OperationControl(cancellable)
            self.current_operation = control
            self._set_progress_mode("determinate")
            self.hash_progress.set(0)
            self.progress_label.set("")
            self.progress_description = None
            self.create_button.configure(state="disabled")
            self.estimate_button.configure(state="disabled")
            self.write_button.configure(state="disabled")
            self.check_fit_button.configure(state="disabled")
            self.verify_button.configure(state="disabled")
            self.cancel_button.configure(state="normal" if cancellable else "disabled")

            def worker():
                try:
                    task(control)
                    self.messages.put(("done", "Operation completed successfully."))
                except OperationCancelled as exc:
                    self.messages.put(("cancelled", str(exc)))
                except (DiskError, OSError, ValueError) as exc:
                    self.messages.put(("error", str(exc)))

            # Keep potentially slow disc operations off Tkinter's event-loop thread.
            threading.Thread(target=worker, daemon=True).start()

        def _cancel(self):
            control = self.current_operation
            if control is not None and control.cancel():
                self.cancel_button.configure(state="disabled")
                self.progress_label.set("Cancelling...")

        def _disable_cancel_for_write(self, control: OperationControl) -> bool:
            can_continue = control.disable_cancellation()
            self.messages.put(("write-started", ""))
            return can_continue

        def _estimate(self):
            source = self.source.get()
            if not source:
                messagebox.showerror("Missing input", "Choose a source directory.")
                return
            make_parity = self.parity.get()
            self._start(
                lambda control: estimate_iso_size(
                    Path(source),
                    make_parity=make_parity,
                    recovery=15,
                    callback=lambda text: self.messages.put(("log", text)),
                    cancel_event=control.cancel_event,
                ),
                cancellable=True,
            )

        def _create(self):
            # Burning is destructive, so require explicit confirmation before starting the worker.
            if self.burn.get() and not messagebox.askyesno(
                "Confirm disc write",
                f"This will write to {self.device.get()} and may overwrite its disc. Continue?",
            ):
                return
            source, image = self.source.get(), self.image.get()
            if not source or not image:
                messagebox.showerror("Missing input", "Choose a source directory and ISO image path.")
                return
            label = self.label.get()
            device = self.device.get()
            burn = self.burn.get()
            split = self.split.get()
            resume = self.resume.get()
            work_dir = self.work_dir.get().strip()
            create_log = self.create_log.get().strip()
            capacity_options = {
                "Auto (loaded media)": None,
                **{f"{size} GB": size for size in ISO_CAPACITY_OPTIONS_GB},
            }
            capacity_selection = self.iso_capacity.get()
            if capacity_selection not in capacity_options:
                messagebox.showerror("Invalid capacity", f"Unsupported ISO target capacity: {capacity_selection}")
                return
            capacity_gb = capacity_options[capacity_selection]
            if capacity_gb is not None and not split:
                messagebox.showerror(
                    "Split required",
                    "Enable splitting to use a manually selected ISO target capacity.",
                )
                return
            if resume and not split:
                messagebox.showerror("Split required", "Enable splitting to resume an interrupted build.")
                return
            if resume and burn:
                messagebox.showerror("Resume unavailable", "A resumed split build cannot burn a disc.")
                return
            selected_writer = self.writer.get()
            if selected_writer == "cdrskin":
                writer: Writer = "cdrskin"
            elif selected_writer == "growisofs":
                writer = "growisofs"
            else:
                messagebox.showerror("Invalid disc writer", f"Unsupported disc writer: {selected_writer}")
                return
            make_parity = self.parity.get()
            self._start(
                lambda control: create_disk(
                    Path(source),
                    Path(image),
                    label,
                    device,
                    burn=burn,
                    split=split,
                    resume=resume,
                    work_dir=Path(work_dir) if split and work_dir else None,
                    capacity_gb=capacity_gb if split else None,
                    log_file=Path(create_log) if create_log else None,
                    writer=writer,
                    make_parity=make_parity,
                    callback=lambda text: self.messages.put(("log", text)),
                    progress=lambda current, total: self.messages.put(
                        ("progress", str(100 if total == 0 else current * 100 / total))
                    ),
                    file_progress=lambda current, total, name: self.messages.put(
                        (
                            "file-progress",
                            f"{current * 100 / total}\tOpening: {current}/{total} - {name}",
                        )
                    ),
                    cancel_event=control.cancel_event,
                    before_write=lambda: self._disable_cancel_for_write(control),
                ),
                cancellable=True,
            )

        def _write(self):
            prepared = self.prepared_image.get()
            device = self.device.get()
            if not prepared:
                messagebox.showerror("Missing input", "Choose a prepared ISO image.")
                return
            if not messagebox.askyesno(
                "Confirm disc write",
                f"This will write {prepared} to {device} and may overwrite its disc. Continue?",
            ):
                return
            self._start(
                lambda _: write_iso(
                    Path(prepared),
                    device,
                    writer=self.writer.get(),
                    callback=lambda text: self.messages.put(("log", text)),
                )
            )

        def _check_fit(self):
            prepared = self.prepared_image.get()
            device = self.device.get()
            if not prepared:
                messagebox.showerror("Missing input", "Choose a prepared ISO image.")
                return
            self._start(
                lambda _: check_iso_fit(
                    Path(prepared),
                    device,
                    callback=lambda text: self.messages.put(("log", text)),
                    log_file=Path(self.media_log.get()) if self.media_log.get().strip() else None,
                )
            )

        def _verify(self):
            # A full disc read can take substantial time and is also the destructive-free read safeguard.
            if not messagebox.askyesno(
                "Confirm disc read",
                f"This will read the full disc in {self.device.get()}. Continue?",
            ):
                return
            mount = Path(self.mount_point.get()) if self.mount_point.get().strip() else None
            device = self.device.get()
            self._start(
                lambda _: verify_disk(
                    device,
                    mount,
                    callback=lambda text: self.messages.put(("log", text)),
                    progress=lambda current, total: self.messages.put(
                        ("read-progress", f"{current}\t{total}")
                    ),
                )
            )

        def _poll(self):
            # Drain queued status updates and only then restore controls after a terminal result.
            while True:
                try:
                    kind, text = self.messages.get_nowait()
                except queue.Empty:
                    break
                if kind == "log":
                    if _is_noisy_par2_status(text):
                        continue
                    if text.startswith("$ "):
                        command = Path(text[2:].split(maxsplit=1)[0]).name
                        self.progress_description = {
                            "par2": "Creating recovery data",
                            "mkisofs": "Building ISO image",
                            "genisoimage": "Building ISO image",
                            "cdrskin": "Writing disc",
                            "growisofs": "Writing disc",
                        }.get(command)
                        if self.progress_description:
                            self.hash_progress.set(0)
                            self.progress_label.set(f"{self.progress_description}...")
                    tool_progress = _tool_progress(text)
                    if tool_progress is not None:
                        stage, percentage, estimate = tool_progress
                        if stage in ("done", "percentage"):
                            stage = self.progress_description or "Processing"
                        self.hash_progress.set(percentage)
                        suffix = f" (estimated finish {estimate})" if estimate else ""
                        self.progress_label.set(f"{stage}: {percentage:.2f}%{suffix}")
                    else:
                        self.log.configure(state="normal")
                        self.log.insert("end", text + "\n")
                        self.log.see("end")
                        self.log.configure(state="disabled")
                elif kind == "progress":
                    percentage = float(text)
                    self.hash_progress.set(percentage)
                    self.progress_label.set(f"Hashing files: {percentage:.0f}%")
                elif kind == "file-progress":
                    percentage, status = text.split("\t", 1)
                    self.hash_progress.set(float(percentage))
                    self.progress_label.set(status)
                elif kind == "read-progress":
                    current, total = (int(value) for value in text.split("\t", 1))
                    if total:
                        self._set_progress_mode("determinate")
                        percentage = min(100, current * 100 / total)
                        self.hash_progress.set(percentage)
                        self.progress_label.set(
                            f"Reading media: {percentage:.1f}% "
                            f"({_format_bytes(current)} / {_format_bytes(total)})"
                        )
                    else:
                        self._set_progress_mode("indeterminate")
                        self.progress_label.set(f"Reading media: {_format_bytes(current)} read")
                elif kind == "write-started":
                    self.cancel_button.configure(state="disabled")
                    self.progress_label.set("Writing disc; cancellation is disabled.")
                else:
                    self._set_progress_mode("determinate")
                    self.busy = False
                    self.current_operation = None
                    self.create_button.configure(state="normal")
                    self.estimate_button.configure(state="normal")
                    self.write_button.configure(state="normal")
                    self.check_fit_button.configure(state="normal")
                    self.verify_button.configure(state="normal")
                    self.cancel_button.configure(state="disabled")
                    if kind == "error":
                        messagebox.showerror("Operation failed", text)
                    elif kind == "cancelled":
                        messagebox.showinfo("Cancelled", text)
                    else:
                        self.hash_progress.set(100)
                        messagebox.showinfo("Completed", text)
            self.root.after(100, self._poll)

    root = tk.Tk()
    DiskApp(root)
    missing = _missing_applications()
    if missing:
        messagebox.showwarning(
            "Missing applications",
            "Some features may be unavailable because these applications are missing:\n\n"
            + "\n".join(f"- {application}" for application in missing)
            + "\n\nInstall the required programs using your distribution's package manager.",
        )
    root.mainloop()
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Create and verify optical-disc images. Run without a command for the GUI."
    )
    # Subcommands share the optical-device and manifest workflow but expose separate options.
    commands = parser.add_subparsers(dest="command")
    create = commands.add_parser("create", help="Build an ISO and optionally burn it")
    create.add_argument("--source", type=Path, required=True, help="Directory to put on the disc")
    create.add_argument("--iso", type=Path, required=True, help="Output ISO path (must be outside source)")
    create.add_argument(
        "--label",
        help="ISO volume label (default: source folder name and current date)",
    )
    create.add_argument("--device", default="/dev/sr0", help="Optical writer device")
    create.add_argument(
        "--split",
        action="store_true",
        help="Split oversized sources into efficiently packed ISOs using loaded or selected capacity",
    )
    create.add_argument(
        "--resume",
        action="store_true",
        help="Resume a previously interrupted split ISO build (requires --split)",
    )
    create.add_argument(
        "--capacity-gb",
        type=int,
        choices=ISO_CAPACITY_OPTIONS_GB,
        help="Use a 25, 50, or 100 GB target capacity instead of reading loaded media (requires --split)",
    )
    create.add_argument(
        "--work-dir",
        type=Path,
        help="Temporary staging folder for split ISOs (requires --split; default: source parent)",
    )
    create.add_argument(
        "--log-file",
        type=Path,
        help="Append the create workflow log here (default: <ISO path>.log)",
    )
    create.add_argument(
        "--writer",
        choices=("cdrskin", "growisofs"),
        default="cdrskin",
        help="Disc-writing program (default: cdrskin)",
    )
    create.add_argument("--burn", action="store_true", help="Write the ISO to the optical device")
    create.add_argument("--no-par2", action="store_true", help="Skip PAR2 recovery data")
    create.add_argument("--recovery", type=int, default=15, help="PAR2 recovery percentage (default: 15)")
    create.add_argument(
        "--block-size", type=int, default=4_194_304, help="PAR2 block size in bytes (default: 4194304)"
    )
    verify = commands.add_parser("verify", help="Read a disc and check its SHA-256 manifest")
    verify.add_argument("--device", default="/dev/sr0", help="Optical drive device")
    verify.add_argument(
        "--mount-point",
        type=Path,
        help="Already-mounted disc directory; without this, udisksctl mounts the disc",
    )
    write = commands.add_parser("write", help="Write an existing/prepared ISO to an optical disc")
    write.add_argument("--iso", type=Path, required=True, help="Prepared ISO image to write")
    write.add_argument("--device", default="/dev/sr0", help="Optical writer device")
    write.add_argument(
        "--writer",
        choices=("cdrskin", "growisofs"),
        default="cdrskin",
        help="Disc-writing program (default: cdrskin)",
    )
    check_fit = commands.add_parser("check-fit", help="Check whether an ISO fits the loaded optical media")
    check_fit.add_argument("--iso", type=Path, required=True, help="ISO image to check")
    check_fit.add_argument("--device", default="/dev/sr0", help="Optical drive containing the media")
    check_fit.add_argument(
        "--log-file",
        type=Path,
        help="Append dvd+rw-mediainfo output to this file",
    )
    commands.add_parser("check-deps", help="Check which external applications are missing")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command is None:
        return _launch_gui()
    try:
        if args.command == "create":
            label = args.label or _volume_label(args.source.expanduser().resolve().name)
            create_disk(
                args.source,
                args.iso,
                label,
                args.device,
                burn=args.burn,
                split=args.split,
                resume=args.resume,
                work_dir=args.work_dir,
                capacity_gb=args.capacity_gb,
                log_file=args.log_file,
                writer=args.writer,
                make_parity=not args.no_par2,
                recovery=args.recovery,
                block_size=args.block_size,
            )
        elif args.command == "verify":
            verify_disk(args.device, args.mount_point)
        elif args.command == "write":
            write_iso(args.iso, args.device, writer=args.writer)
        elif args.command == "check-fit":
            check_iso_fit(args.iso, args.device, log_file=args.log_file)
        elif args.command == "check-deps":
            missing = _missing_applications()
            if missing:
                print("Some features may be unavailable because these applications are missing:")
                for application in missing:
                    print(f"- {application}")
                return 1
            print("All applications for supported features are installed.")
    except (DiskError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
