#!/usr/bin/env python3
"""Copy a directory to an RDX disk, then add a SHA-256 manifest and PAR2 recovery data."""

from __future__ import annotations

import argparse
import os
import queue
import shutil
import sys
import tempfile
import threading
from datetime import date
from pathlib import Path
from typing import Callable, Sequence

from mdisk import (
    REDUNDANCY_DIR,
    DiskError,
    OperationCancelled,
    OperationControl,
    _content_files,
    _create_parity_files,
    _log,
    _make_manifest,
    _raise_if_cancelled,
)


Log = Callable[[str], None]
Progress = Callable[[str, int, int], None]
FileProgress = Callable[[int, int, str], None]
COPY_CHUNK_SIZE = 1024 * 1024
SPACE_RESERVE = 64 * 1024
ENTRY_RESERVE = 1024


def archive_folder_name(source: Path, today: date | None = None) -> str:
    source_name = source.name.strip(" .") or "Archive"
    suffix = f"_{(today or date.today()).isoformat()}"
    max_bytes = 255 - len(os.fsencode(".rdxpar-partial")) - 1
    while source_name and len(os.fsencode(source_name + suffix)) > max_bytes:
        source_name = source_name[:-1]
    return f"{source_name or 'Archive'}{suffix}"


def _validate_destination(source: Path, destination: Path) -> None:
    if not destination.is_dir():
        raise DiskError(f"RDX destination must be an existing mounted directory: {destination}")
    if destination == source or source in destination.parents:
        raise DiskError("The RDX destination must be outside the source directory.")

    try:
        with tempfile.NamedTemporaryFile(prefix=".rdxpar-write-test-", dir=destination):
            pass
    except OSError as exc:
        raise DiskError(f"Cannot write to the RDX destination {destination}: {exc}") from exc


def _copy_source_tree(
    source: Path,
    destination: Path,
    files: list[str],
    total_size: int,
    callback: Log,
    progress: Progress | None,
    cancel_event: threading.Event | None,
) -> None:
    for current, dirs, _ in os.walk(source, followlinks=False):
        _raise_if_cancelled(cancel_event)
        current_path = Path(current)
        if current_path == source:
            dirs[:] = [name for name in dirs if name != REDUNDANCY_DIR]
        relative = current_path.relative_to(source)
        (destination / relative).mkdir(parents=True, exist_ok=True)

    progress_total = total_size or len(files)
    last_percentage = -1

    def report_progress(current: int) -> None:
        nonlocal last_percentage
        if progress is None:
            return
        percentage = min(100, current * 100 // progress_total)
        if percentage != last_percentage:
            progress("Copying files", min(current, progress_total), progress_total)
            last_percentage = percentage

    if progress is not None:
        report_progress(0)
    bytes_copied = 0

    for index, name in enumerate(files, start=1):
        _raise_if_cancelled(cancel_event)
        source_file = source / name
        destination_file = destination / name
        destination_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            with source_file.open("rb") as input_file, destination_file.open("wb") as output_file:
                while True:
                    _raise_if_cancelled(cancel_event)
                    chunk = input_file.read(COPY_CHUNK_SIZE)
                    if not chunk:
                        break
                    output_file.write(chunk)
                    bytes_copied += len(chunk)
                    if total_size:
                        report_progress(bytes_copied)
            shutil.copystat(source_file, destination_file)
        except OSError as exc:
            raise DiskError(f"Could not copy {source_file} to the RDX disk: {exc}") from exc
        if not total_size:
            report_progress(index)

    _raise_if_cancelled(cancel_event)
    _log(f"Copied {len(files)} file(s) to the RDX staging folder.", callback)


def _required_space(files: list[str], source: Path, make_parity: bool, recovery: int) -> int:
    source_size = 0
    manifest_size = 0
    try:
        for name in files:
            size = (source / name).stat().st_size
            source_size += size
            encoded_name = os.fsencode(name)
            escaped_name = encoded_name.replace(b"\\", b"\\\\").replace(b"\n", b"\\n")
            manifest_size += 67 + len(escaped_name) + int(encoded_name != escaped_name)
    except OSError as exc:
        raise DiskError(f"Could not estimate required RDX space: {exc}") from exc

    parity_size = (source_size * recovery + 99) // 100 if make_parity else 0
    return (
        source_size
        + manifest_size
        + parity_size
        + SPACE_RESERVE
        + (len(files) + 1) * ENTRY_RESERVE
    )


def create_rdx_archive(
    source: Path,
    destination: Path,
    *,
    make_parity: bool = True,
    recovery: int = 15,
    block_size: int = 4_194_304,
    callback: Log = print,
    progress: Progress | None = None,
    file_progress: FileProgress | None = None,
    cancel_event: threading.Event | None = None,
) -> Path:
    _raise_if_cancelled(cancel_event)
    source = source.expanduser().resolve()
    destination = destination.expanduser().resolve()
    if not source.is_dir():
        raise DiskError(f"Source directory does not exist: {source}")
    if recovery < 1 or recovery > 100:
        raise DiskError("PAR2 recovery percentage must be between 1 and 100.")
    if block_size < 1:
        raise DiskError("PAR2 block size must be a positive number of bytes.")

    files = _content_files(source, cancel_event=cancel_event)
    if not files:
        raise DiskError(f"No regular files found in {source}")
    _validate_destination(source, destination)

    folder_name = archive_folder_name(source)
    target = destination / folder_name
    staging = destination / f".{folder_name}.rdxpar-partial"
    if target.exists() or target.is_symlink():
        raise DiskError(f"RDX archive already exists; choose another destination: {target}")
    if staging.exists() or staging.is_symlink():
        raise DiskError(f"Incomplete RDX staging folder already exists; remove it before retrying: {staging}")

    required = _required_space(files, source, make_parity, recovery)
    try:
        available = shutil.disk_usage(destination).free
    except OSError as exc:
        raise DiskError(f"Could not check free space on the RDX disk: {exc}") from exc
    if available < required:
        raise DiskError(
            f"Not enough free space on the RDX disk: approximately {required:,} bytes required, "
            f"{available:,} bytes available."
        )

    total_size = sum((source / name).stat().st_size for name in files)
    staging.mkdir()
    try:
        _copy_source_tree(
            source,
            staging,
            files,
            total_size,
            callback,
            progress,
            cancel_event,
        )
        _make_manifest(
            staging,
            callback,
            (lambda current, total: progress("Hashing files", current, total)) if progress else None,
            cancel_event,
        )
        if make_parity:
            _create_parity_files(
                staging,
                recovery,
                block_size,
                callback,
                file_progress,
                cancel_event,
            )
        _raise_if_cancelled(cancel_event)
        if target.exists() or target.is_symlink():
            raise DiskError(f"RDX archive appeared during preparation; refusing to overwrite: {target}")
        staging.rename(target)
    except (DiskError, OSError, ValueError) as exc:
        if staging.exists():
            try:
                shutil.rmtree(staging)
            except OSError as cleanup_error:
                raise DiskError(
                    f"{exc}; incomplete archive remains at {staging} and could not be removed: "
                    f"{cleanup_error}"
                ) from cleanup_error
        raise

    _log(f"RDX archive created: {target}", callback)
    return target


def _launch_gui() -> int:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    class RdxApp:
        def __init__(self, root: tk.Tk) -> None:
            self.root = root
            self.root.title("RDX Parity Archive")
            self.messages: queue.Queue[tuple[str, str]] = queue.Queue()
            self.busy = False
            self.current_operation: OperationControl | None = None
            self.source = tk.StringVar()
            self.destination = tk.StringVar()
            self.recovery = tk.IntVar(value=15)
            self.make_parity = tk.BooleanVar(value=shutil.which("par2") is not None)

            form = ttk.Frame(root, padding=12)
            form.pack(fill="x")
            self._path_row(form, 0, "Source directory", self.source, self._choose_source)
            self._path_row(form, 1, "Mounted RDX destination", self.destination, self._choose_destination)
            ttk.Label(form, text="PAR2 recovery (%)").grid(row=2, column=0, sticky="w", pady=5)
            ttk.Spinbox(form, from_=1, to=100, textvariable=self.recovery, width=8).grid(
                row=2, column=1, sticky="w", pady=5
            )
            self.parity_check = ttk.Checkbutton(
                form,
                text="Create PAR2 recovery files",
                variable=self.make_parity,
                state="normal" if shutil.which("par2") else "disabled",
            )
            self.parity_check.grid(row=3, column=0, columnspan=2, sticky="w", pady=5)
            form.columnconfigure(1, weight=1)

            controls = ttk.Frame(root, padding=(12, 0, 12, 8))
            controls.pack(fill="x")
            self.create_button = ttk.Button(controls, text="Create RDX archive", command=self._create)
            self.create_button.pack(side="left")
            self.cancel_button = ttk.Button(
                controls,
                text="Cancel",
                command=self._cancel,
                state="disabled",
            )
            self.cancel_button.pack(side="right")

            output = ttk.LabelFrame(root, text="Progress", padding=8)
            output.pack(fill="both", expand=True, padx=12, pady=(0, 12))
            self.progress_value = tk.DoubleVar(value=0)
            self.progress_label = tk.StringVar(value="Choose a source folder and mounted RDX destination.")
            ttk.Progressbar(
                output,
                maximum=100,
                variable=self.progress_value,
            ).pack(fill="x", pady=(0, 4))
            ttk.Label(output, textvariable=self.progress_label).pack(anchor="w")
            self.log = tk.Text(output, height=12, wrap="word", state="disabled")
            scrollbar = ttk.Scrollbar(output, command=self.log.yview)
            self.log.configure(yscrollcommand=scrollbar.set)
            self.log.pack(side="left", fill="both", expand=True, pady=(6, 0))
            scrollbar.pack(side="right", fill="y", pady=(6, 0))
            self.root.after(100, self._poll)
            if not shutil.which("par2"):
                self.root.after_idle(
                    lambda: messagebox.showwarning(
                        "PAR2 unavailable",
                        "Install par2 to create recovery files. You can still copy files and create a manifest.",
                    )
                )

        @staticmethod
        def _path_row(parent, row, label, variable, choose) -> None:
            ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=5)
            ttk.Entry(parent, textvariable=variable).grid(row=row, column=1, sticky="ew", pady=5)
            ttk.Button(parent, text="Browse…", command=choose).grid(
                row=row, column=2, padx=(8, 0), pady=5
            )

        def _choose_source(self) -> None:
            current = Path(self.source.get()).expanduser() if self.source.get() else None
            initial = current if current and current.is_dir() else Path("/run/media")
            if not initial.is_dir():
                initial = Path.home()
            selected = filedialog.askdirectory(title="Choose source directory", initialdir=str(initial))
            if selected:
                self.source.set(str(Path(selected).expanduser().resolve()))

        def _choose_destination(self) -> None:
            current = Path(self.destination.get()).expanduser() if self.destination.get() else None
            initial = current if current and current.is_dir() else Path("/run/media")
            if not initial.is_dir():
                initial = Path.home()
            selected = filedialog.askdirectory(
                title="Choose mounted RDX destination",
                initialdir=str(initial),
            )
            if selected:
                self.destination.set(str(Path(selected).expanduser().resolve()))

        def _create(self) -> None:
            source_text = self.source.get().strip()
            destination_text = self.destination.get().strip()
            if not source_text or not destination_text:
                messagebox.showerror("Missing input", "Choose a source directory and mounted RDX destination.")
                return
            try:
                recovery = self.recovery.get()
            except tk.TclError:
                messagebox.showerror("Invalid recovery percentage", "Enter a whole number from 1 to 100.")
                return
            source = Path(source_text)
            destination = Path(destination_text)
            make_parity = self.make_parity.get()
            self._start(
                lambda control: create_rdx_archive(
                    source,
                    destination,
                    make_parity=make_parity,
                    recovery=recovery,
                    callback=lambda text: self.messages.put(("log", text)),
                    progress=lambda stage, current, total: self.messages.put(
                        ("progress", f"{stage}\t{current}\t{total}")
                    ),
                    file_progress=lambda current, total, name: self.messages.put(
                        ("file-progress", f"{current}\t{total}\t{name}")
                    ),
                    cancel_event=control.cancel_event,
                )
            )

        def _start(self, task: Callable[[OperationControl], Path]) -> None:
            if self.busy:
                return
            self.busy = True
            control = OperationControl(cancellable=True)
            self.current_operation = control
            self.progress_value.set(0)
            self.progress_label.set("Starting...")
            self.create_button.configure(state="disabled")
            self.cancel_button.configure(state="normal")

            def worker() -> None:
                try:
                    result = task(control)
                    self.messages.put(("done", str(result)))
                except OperationCancelled as exc:
                    self.messages.put(("cancelled", str(exc)))
                except (DiskError, OSError, ValueError) as exc:
                    self.messages.put(("error", str(exc)))

            threading.Thread(target=worker, daemon=True).start()

        def _cancel(self) -> None:
            if self.current_operation is not None and self.current_operation.cancel():
                self.cancel_button.configure(state="disabled")
                self.progress_label.set("Cancelling...")

        def _poll(self) -> None:
            while True:
                try:
                    kind, text = self.messages.get_nowait()
                except queue.Empty:
                    break
                if kind == "log":
                    self.log.configure(state="normal")
                    self.log.insert("end", text + "\n")
                    self.log.see("end")
                    self.log.configure(state="disabled")
                elif kind == "progress":
                    stage, current, total = text.split("\t", 2)
                    current_value, total_value = int(current), int(total)
                    percentage = 100 if total_value == 0 else min(100, current_value * 100 / total_value)
                    self.progress_value.set(percentage)
                    self.progress_label.set(f"{stage}: {percentage:.0f}%")
                elif kind == "file-progress":
                    current, total, name = text.split("\t", 2)
                    self.progress_label.set(f"PAR2 files: {current}/{total} - {name}")
                else:
                    self.busy = False
                    self.current_operation = None
                    self.create_button.configure(state="normal")
                    self.cancel_button.configure(state="disabled")
                    if kind == "error":
                        messagebox.showerror("RDX archive failed", text)
                    elif kind == "cancelled":
                        messagebox.showinfo("Cancelled", text)
                    else:
                        self.progress_value.set(100)
                        self.progress_label.set("RDX archive complete.")
                        messagebox.showinfo("RDX archive created", text)
            self.root.after(100, self._poll)

    root = tk.Tk()
    RdxApp(root)
    root.mainloop()
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Copy a directory to a mounted RDX disk and create a manifest and PAR2 files."
    )
    parser.add_argument("--source", type=Path, help="Directory to copy")
    parser.add_argument("--destination", type=Path, help="Mounted RDX destination directory")
    parser.add_argument("--no-par2", action="store_true", help="Skip PAR2 recovery files")
    parser.add_argument("--recovery", type=int, default=15, help="PAR2 recovery percentage (default: 15)")
    parser.add_argument(
        "--block-size",
        type=int,
        default=4_194_304,
        help="PAR2 block size in bytes (default: 4194304)",
    )
    parser.add_argument("--check-deps", action="store_true", help="Check whether par2 is installed")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    if argv is None and len(sys.argv) == 1:
        return _launch_gui()

    parser = _parser()
    args = parser.parse_args(argv)
    if args.check_deps:
        if shutil.which("par2"):
            print("par2 is installed.")
            return 0
        print("PAR2 recovery unavailable: install par2 or use --no-par2.")
        return 1
    if args.source is None or args.destination is None:
        parser.error("--source and --destination are required unless launching the GUI or using --check-deps.")
    try:
        archive = create_rdx_archive(
            args.source,
            args.destination,
            make_parity=not args.no_par2,
            recovery=args.recovery,
            block_size=args.block_size,
        )
    except (DiskError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"RDX archive ready: {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())