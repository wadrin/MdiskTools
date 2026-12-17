from datetime import date
import errno
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from mdisk import (
    DiskError,
    OperationCancelled,
    OperationControl,
    _run,
    _split_resume_path,
    _check_manifest,
    _check_existing_parity_outputs,
    _content_files,
    _create_parity_files,
    _create_split_images,
    _device_size_bytes,
    _gui_cli_commands,
    _make_manifest,
    _media_capacity,
    _missing_applications,
    _next_split_iso_paths,
    _parse_media_capacity,
    _pack_iso_files,
    _dd_progress_bytes,
    _is_noisy_par2_status,
    _parser,
    _tool_progress,
    _validate_iso_destination,
    _volume_label,
    _read_gui_settings,
    _write_gui_settings,
    check_iso_fit,
    create_disk,
    estimate_iso_size,
    main,
    verify_disk,
    write_iso,
)


class ManifestTests(unittest.TestCase):
    def test_quick_size_estimate_adds_parity_allowance(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "photo.jpg").write_bytes(b"x" * 100)
            (root / "manifest.sha256").write_bytes(b"generated manifest")
            (root / "redundancy").mkdir()
            (root / "redundancy" / "old.par2").write_bytes(b"generated parity")
            messages = []

            estimate = estimate_iso_size(root, callback=messages.append)
            without_parity = estimate_iso_size(root, make_parity=False, callback=lambda _: None)

            self.assertEqual(estimate, 75_776)
            self.assertEqual(without_parity, 73_728)
            self.assertTrue(any("ISO filesystem overhead" in message for message in messages))

    def test_operation_control_disables_cancel_at_write_boundary(self):
        control = OperationControl(cancellable=True)
        self.assertTrue(control.disable_cancellation())
        self.assertFalse(control.cancel())

    def test_cancel_stops_active_subprocess(self):
        cancel_event = threading.Event()

        def capture(message):
            if message == "ready":
                cancel_event.set()

        with self.assertRaisesRegex(OperationCancelled, "cancelled while running"):
            _run(
                [
                    sys.executable,
                    "-c",
                    "import time; print('ready', flush=True); time.sleep(20)",
                ],
                capture,
                stream_stderr=True,
                cancel_event=cancel_event,
            )

    def test_volume_label_uses_filename_and_date_with_iso_label_constraints(self):
        self.assertEqual(
            _volume_label("Photo Set", date(2026, 12, 6)),
            "Photo_Set_2026-12-06",
        )
        long_label = _volume_label("a" * 100, date(2026, 12, 6))
        self.assertLessEqual(len(long_label), 32)
        self.assertRegex(long_label, r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,31}$")

    def test_tool_progress_is_parsed_for_fixed_progress_display(self):
        self.assertEqual(
            _tool_progress("Processing: 59.4%"),
            ("Processing recovery data", 59.4, None),
        )
        self.assertEqual(
            _tool_progress("Constructing: 99.6%"),
            ("Constructing recovery data", 99.6, None),
        )
        self.assertEqual(
            _tool_progress("Constructing: 120%"),
            ("Constructing recovery data", 100, None),
        )
        self.assertEqual(_tool_progress("99.5%"), ("percentage", 99.5, None))
        self.assertEqual(
            _tool_progress("32.26% done, estimate finish Sun Dec 6 18:07:56 2026"),
            ("done", 32.26, "Sun Dec 6 18:07:56 2026"),
        )
        self.assertIsNone(_tool_progress("Hashing files..."))

    def test_dd_progress_reports_byte_count_without_logging_status_lines(self):
        self.assertEqual(
            _dd_progress_bytes("15940454400 bytes (16 GB, 15 GiB) copied, 1760.55 s, 9.1 MB/s"),
            15_940_454_400,
        )
        self.assertEqual(_dd_progress_bytes("32065792 bytes copied, 5 s, 9.1 MB/s"), 32_065_792)
        self.assertEqual(
            _dd_progress_bytes("\x1b[32m32065792 bytes copied, 5 s, 9.1 MB/s\x1b[0m"),
            32_065_792,
        )
        self.assertIsNone(_dd_progress_bytes("5 records in"))

        with tempfile.TemporaryDirectory() as temporary:
            mount = Path(temporary)
            logs = []
            progress = []
            total = 20_000_000_000

            def fake_run(command, callback, **kwargs):
                self.assertEqual(command[-1], "status=progress")
                self.assertTrue(kwargs["stream_stderr"])
                callback("32065792 bytes (32 MB, 30 MiB) copied, 5 s, 9.1 MB/s\r")
                callback("15940454400 bytes (16 GB, 15 GiB) copied, 1760.55 s, 9.1 MB/s")

            with patch("mdisk._require_program", return_value="dd"), patch(
                "mdisk._device_size_bytes", return_value=total
            ), patch("mdisk._run", side_effect=fake_run), patch("mdisk._check_manifest"):
                verify_disk(
                    "/dev/sr0",
                    mount,
                    callback=logs.append,
                    progress=lambda current, size: progress.append((current, size)),
                )

            self.assertEqual(
                progress,
                [(0, total), (32_065_792, total), (15_940_454_400, total), (total, total)],
            )
            self.assertFalse(any("bytes copied" in line for line in logs))

    def test_verify_reports_bytes_when_device_capacity_is_unavailable(self):
        with tempfile.TemporaryDirectory() as temporary:
            logs = []
            progress = []

            def fake_run(command, callback, **kwargs):
                self.assertEqual(command[-1], "status=progress")
                self.assertTrue(kwargs["stream_stderr"])
                callback("1048576 bytes (1.0 MiB) copied, 1 s, 1 MB/s")

            with patch("mdisk._require_program", return_value="dd"), patch(
                "mdisk._device_size_bytes", return_value=None
            ), patch("mdisk._run", side_effect=fake_run), patch("mdisk._check_manifest"):
                verify_disk(
                    "/dev/sr0",
                    Path(temporary),
                    callback=logs.append,
                    progress=lambda current, total: progress.append((current, total)),
                )

            self.assertEqual(progress, [(0, 0), (1_048_576, 0)])
            self.assertFalse(any("bytes copied" in line for line in logs))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux block-device ioctl")
    def test_device_size_uses_linux_block_capacity_ioctl(self):
        expected_size = 1_234_567

        def fake_ioctl(descriptor, request, capacity, mutate_flag):
            self.assertGreaterEqual(descriptor, 0)
            self.assertEqual(request, 0x80081272)
            self.assertTrue(mutate_flag)
            capacity[:] = expected_size.to_bytes(8, sys.byteorder)
            return 0

        with tempfile.NamedTemporaryFile() as device, patch("fcntl.ioctl", side_effect=fake_ioctl):
            self.assertEqual(_device_size_bytes(device.name), expected_size)

    def test_write_iso_rejects_missing_image(self):
        with tempfile.TemporaryDirectory() as temporary:
            missing = Path(temporary) / "missing.iso"
            with self.assertRaisesRegex(DiskError, "ISO image does not exist"):
                write_iso(missing, "/dev/sr0", callback=lambda _: None)

    def test_write_iso_uses_cdrskin_by_default(self):
        with tempfile.TemporaryDirectory() as temporary:
            image = Path(temporary) / "archive.iso"
            image.touch()
            with patch("mdisk._require_program", return_value="/usr/bin/cdrskin") as require_program, patch(
                "mdisk._run"
            ) as run:
                write_iso(image, "/dev/sr0", callback=lambda _: None)

            require_program.assert_called_once_with("cdrskin")
            self.assertEqual(
                run.call_args.args[0],
                ["/usr/bin/cdrskin", "-v", "dev=/dev/sr0", str(image.resolve())],
            )
            self.assertTrue(run.call_args.kwargs["stream_stderr"])

    def test_write_iso_can_use_growisofs(self):
        with tempfile.TemporaryDirectory() as temporary:
            image = Path(temporary) / "archive.iso"
            image.touch()
            with patch("mdisk._require_program", return_value="/usr/bin/growisofs") as require_program, patch(
                "mdisk._run"
            ) as run:
                write_iso(image, "/dev/sr0", writer="growisofs", callback=lambda _: None)

            require_program.assert_called_once_with("growisofs")
            self.assertEqual(
                run.call_args.args[0],
                [
                    "/usr/bin/growisofs",
                    "-dvd-compat",
                    "-speed=4",
                    "-Z",
                    f"/dev/sr0={image.resolve()}",
                ],
            )

    def test_cli_disc_writer_defaults_to_cdrskin_and_accepts_growisofs(self):
        parser = _parser()
        for command in (
            ["create", "--source", "source", "--iso", "archive.iso"],
            ["write", "--iso", "archive.iso"],
        ):
            self.assertEqual(parser.parse_args(command).writer, "cdrskin")
            self.assertEqual(parser.parse_args([*command, "--writer", "growisofs"]).writer, "growisofs")

    def test_cli_passes_selected_writer_to_workflows(self):
        with patch("mdisk.create_disk") as create_disk, patch("mdisk.write_iso") as write_iso:
            self.assertEqual(
                main(
                    [
                        "create",
                        "--source",
                        "source",
                        "--iso",
                        "archive.iso",
                        "--writer",
                        "growisofs",
                        "--split",
                        "--work-dir",
                        "/tmp/mdisk-work",
                        "--capacity-gb",
                        "50",
                        "--resume",
                        "--log-file",
                        "/tmp/archive.iso.log",
                    ]
                ),
                0,
            )
            self.assertEqual(main(["write", "--iso", "archive.iso", "--writer", "growisofs"]), 0)

        self.assertEqual(create_disk.call_args.kwargs["writer"], "growisofs")
        self.assertTrue(create_disk.call_args.kwargs["split"])
        self.assertEqual(create_disk.call_args.kwargs["work_dir"], Path("/tmp/mdisk-work"))
        self.assertEqual(create_disk.call_args.kwargs["capacity_gb"], 50)
        self.assertTrue(create_disk.call_args.kwargs["resume"])
        self.assertEqual(create_disk.call_args.kwargs["log_file"], Path("/tmp/archive.iso.log"))
        self.assertEqual(write_iso.call_args.kwargs["writer"], "growisofs")

    def test_settings_profile_round_trips_and_includes_copyable_cli_commands(self):
        settings = {
            "source": "/tmp/Photo Archive",
            "image": "/tmp/backup image.iso",
            "work_dir": "/tmp/work folder",
            "label": "PHOTOS_2026",
            "device": "/dev/sr0",
            "iso_capacity": "50 GB",
            "writer": "growisofs",
            "split": True,
            "parity": False,
            "burn": False,
            "resume": True,
            "create_log": "",
            "prepared_image": "/tmp/prepared image.iso",
            "media_log": "/tmp/media info.txt",
            "mount_point": "/mnt/disc",
            "cli_operation": "Create",
            "selected_tab": 0,
        }
        with tempfile.TemporaryDirectory() as temporary:
            profile_path = Path(temporary) / "settings.mdisktools"
            _write_gui_settings(profile_path, settings)
            saved_profile = profile_path.read_text(encoding="utf-8")
            restored = _read_gui_settings(profile_path)

        self.assertEqual(restored, settings)
        self.assertIn("# CLI create: ", saved_profile)
        self.assertIn("'/tmp/Photo Archive'", saved_profile)
        self.assertIn("--resume", _gui_cli_commands(settings)["create"])
        self.assertIn("--log-file '/tmp/media info.txt'", _gui_cli_commands(settings)["check-fit"])

    def test_split_packs_files_into_multiple_capacity_checked_isos(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "large.bin").write_bytes(b"x" * (4 * 1024 * 1024))
            (source / "medium-a.bin").write_bytes(b"x" * (3 * 1024 * 1024))
            (source / "medium-b.bin").write_bytes(b"x" * (3 * 1024 * 1024))
            image = root / "archive.iso"
            previous_image = root / "archive-001.iso"
            previous_image.write_bytes(b"keep existing image")
            work_dir = root / "work"
            work_dir.mkdir()
            capacity = 8 * 1024 * 1024
            staged_files = []
            staging_roots = []

            def fake_run(command, callback, **kwargs):
                self.assertIn("-allow-limited-size", command)
                output = Path(command[command.index("-o") + 1])
                staging_roots.append(Path(kwargs["cwd"]).parent.parent)
                staged_files.append(
                    {
                        path.name
                        for path in Path(kwargs["cwd"]).rglob("*")
                        if path.is_file() and path.name != "manifest.sha256"
                    }
                )
                callback("test image creation")
                output.write_bytes(b"test ISO")

            with patch("mdisk._media_capacity", return_value=capacity), patch(
                "mdisk._require_program", return_value="/usr/bin/mkisofs"
            ), patch("mdisk._pack_iso_files", wraps=_pack_iso_files) as pack_files, patch(
                "mdisk._run", side_effect=fake_run
            ):
                create_disk(
                    source,
                    image,
                    "ARCHIVE",
                    "/dev/sr0",
                    split=True,
                    work_dir=work_dir,
                    make_parity=False,
                    callback=lambda _: None,
                )

            self.assertEqual(pack_files.call_args.args[2], capacity * 98 // 100)
            self.assertEqual(len(staged_files), 2)
            self.assertEqual(staged_files[0], {"large.bin", "medium-a.bin"})
            self.assertEqual(staged_files[1], {"medium-b.bin"})
            self.assertEqual(previous_image.read_bytes(), b"keep existing image")
            self.assertTrue((root / "archive-002.iso").is_file())
            self.assertTrue((root / "archive-003.iso").is_file())
            self.assertTrue(all(path.is_relative_to(work_dir) for path in staging_roots))
            self.assertEqual(list(work_dir.iterdir()), [])
            self.assertLessEqual((root / "archive-002.iso").stat().st_size, capacity)
            self.assertLessEqual((root / "archive-003.iso").stat().st_size, capacity)
            self.assertFalse((source / "manifest.sha256").exists())

    def test_split_iso_names_start_after_existing_numbered_images(self):
        with tempfile.TemporaryDirectory() as temporary:
            image = Path(temporary) / "archive.iso"
            self.assertEqual(
                _next_split_iso_paths(image, 2),
                [image.with_name("archive-001.iso"), image.with_name("archive-002.iso")],
            )
            image.with_name("archive-001.iso").touch()
            image.with_name("archive-003.iso").touch()
            self.assertEqual(
                _next_split_iso_paths(image, 2),
                [image.with_name("archive-004.iso"), image.with_name("archive-005.iso")],
            )

    def test_create_iso_allows_large_files_in_udf(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "large.par2").write_bytes(b"parity data")
            image = root / "archive.iso"
            process_log = root / "create.log"

            def fake_run(command, callback, **kwargs):
                self.assertIn("-allow-limited-size", command)
                self.assertEqual(kwargs["cwd"], source)
                self.assertTrue(kwargs["stream_stderr"])
                callback("ISO creation complete")
                Path(command[command.index("-o") + 1]).write_bytes(b"test ISO")

            with patch("mdisk._require_program", return_value="/usr/bin/mkisofs"), patch(
                "mdisk._run", side_effect=fake_run
            ):
                create_disk(
                    source,
                    image,
                    "ARCHIVE",
                    "/dev/sr0",
                    make_parity=False,
                    log_file=process_log,
                    callback=lambda _: None,
                )

            self.assertTrue(image.is_file())
            logged_output = process_log.read_text(encoding="utf-8")
            self.assertIn("Process log:", logged_output)
            self.assertIn("ISO creation complete", logged_output)

    def test_split_rejects_an_individual_file_larger_than_media(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            (source / "too-large.bin").write_bytes(b"x" * 2048)
            with self.assertRaisesRegex(DiskError, "File cannot fit on one disc"):
                _pack_iso_files(
                    source,
                    ["too-large.bin"],
                    1024,
                    make_parity=False,
                    recovery=15,
                    cancel_event=None,
                )

    def test_split_rejects_a_missing_work_folder(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "photo.jpg").write_bytes(b"photo")
            with self.assertRaisesRegex(DiskError, "Split work folder does not exist"):
                _create_split_images(
                    source,
                    root / "archive.iso",
                    "ARCHIVE",
                    1_000_000,
                    make_parity=False,
                    recovery=15,
                    block_size=4_194_304,
                    work_dir=root / "missing-work",
                    resume=False,
                    callback=lambda _: None,
                    cancel_event=None,
                )

    def test_split_staging_failure_keeps_previously_completed_images(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "first.bin").write_bytes(b"first")
            (source / "second.bin").write_bytes(b"second")
            image = root / "archive.iso"
            original_link = os.link
            link_count = 0
            built_outputs = []

            def fail_second_link(source_path, staged_path):
                nonlocal link_count
                link_count += 1
                if link_count == 2:
                    raise OSError(errno.EXDEV, "Invalid cross-device link")
                original_link(source_path, staged_path)

            def fake_run(command, callback, **kwargs):
                output = Path(command[command.index("-o") + 1])
                output.write_bytes(b"completed ISO")
                built_outputs.append(output)

            with patch("mdisk._require_program", return_value="/usr/bin/mkisofs"), patch(
                "mdisk._run", side_effect=fake_run
            ), patch("mdisk.os.link", side_effect=fail_second_link), patch(
                "mdisk.shutil.copy2",
                side_effect=OSError(errno.ENOSPC, "No space left on device"),
            ):
                with self.assertRaisesRegex(DiskError, "No space left on device"):
                    _create_split_images(
                        source,
                        image,
                        "ARCHIVE",
                        75_300,
                        make_parity=False,
                        recovery=15,
                        block_size=4_194_304,
                        work_dir=None,
                        resume=False,
                        callback=lambda _: None,
                        cancel_event=None,
                    )

            self.assertTrue(root.joinpath("archive-001.iso").is_file())
            self.assertFalse(root.joinpath("archive-002.iso").exists())
            self.assertTrue(_split_resume_path(image).is_file())

            with patch("mdisk._require_program", return_value="/usr/bin/mkisofs"), patch(
                "mdisk._run", side_effect=fake_run
            ):
                _create_split_images(
                    source,
                    image,
                    "ARCHIVE",
                    75_300,
                    make_parity=False,
                    recovery=15,
                    block_size=4_194_304,
                    work_dir=None,
                    resume=True,
                    callback=lambda _: None,
                    cancel_event=None,
                )

            self.assertEqual(built_outputs, [root / "archive-001.iso", root / "archive-002.iso"])
            self.assertTrue(root.joinpath("archive-002.iso").is_file())
            self.assertFalse(_split_resume_path(image).exists())

    def test_split_resume_discards_an_in_progress_image_after_interruption(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "photo.bin").write_bytes(b"photo data")
            image = root / "archive.iso"

            class AbandonedStagingDirectory:
                def __init__(self, *, prefix, dir):
                    self.path = Path(tempfile.mkdtemp(prefix=prefix, dir=dir))

                def __enter__(self):
                    return str(self.path)

                def __exit__(self, exc_type, exc_value, traceback):
                    return False

            def interrupted_run(command, callback, **kwargs):
                Path(command[command.index("-o") + 1]).write_bytes(b"partial ISO")
                raise KeyboardInterrupt

            with patch("mdisk._require_program", return_value="/usr/bin/mkisofs"), patch(
                "mdisk._run", side_effect=interrupted_run
            ), patch("mdisk.tempfile.TemporaryDirectory", AbandonedStagingDirectory):
                with self.assertRaises(KeyboardInterrupt):
                    _create_split_images(
                        source,
                        image,
                        "ARCHIVE",
                        1_000_000,
                        make_parity=False,
                        recovery=15,
                        block_size=4_194_304,
                        work_dir=None,
                        resume=False,
                        callback=lambda _: None,
                        cancel_event=None,
                    )

            output = root / "archive-001.iso"
            self.assertEqual(output.read_bytes(), b"partial ISO")
            abandoned_staging = next(root.glob(".mdisktools-split-*"))
            self.assertTrue((abandoned_staging / ".mdisktools-owner").is_file())

            def complete_run(command, callback, **kwargs):
                Path(command[command.index("-o") + 1]).write_bytes(b"complete ISO")

            with patch("mdisk._require_program", return_value="/usr/bin/mkisofs"), patch(
                "mdisk._run", side_effect=complete_run
            ):
                _create_split_images(
                    source,
                    image,
                    "ARCHIVE",
                    1_000_000,
                    make_parity=False,
                    recovery=15,
                    block_size=4_194_304,
                    work_dir=None,
                    resume=True,
                    callback=lambda _: None,
                    cancel_event=None,
                )

            self.assertEqual(output.read_bytes(), b"complete ISO")
            self.assertFalse(abandoned_staging.exists())
            self.assertFalse(_split_resume_path(image).exists())

    def test_split_resume_refuses_changed_source_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            source_file = source / "photo.bin"
            source_file.write_bytes(b"original")
            image = root / "archive.iso"

            def failed_run(command, callback, **kwargs):
                raise DiskError("stopped build")

            with patch("mdisk._require_program", return_value="/usr/bin/mkisofs"), patch(
                "mdisk._run", side_effect=failed_run
            ):
                with self.assertRaisesRegex(DiskError, "stopped build"):
                    _create_split_images(
                        source,
                        image,
                        "ARCHIVE",
                        1_000_000,
                        make_parity=False,
                        recovery=15,
                        block_size=4_194_304,
                        work_dir=None,
                        resume=False,
                        callback=lambda _: None,
                        cancel_event=None,
                    )

            source_file.write_bytes(b"updated source")
            with self.assertRaisesRegex(DiskError, "source or split settings differ"):
                _create_split_images(
                    source,
                    image,
                    "ARCHIVE",
                    1_000_000,
                    make_parity=False,
                    recovery=15,
                    block_size=4_194_304,
                    work_dir=None,
                    resume=True,
                    callback=lambda _: None,
                    cancel_event=None,
                )
            self.assertTrue(_split_resume_path(image).is_file())

    def test_selected_split_capacity_avoids_media_query(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "photo.jpg").write_bytes(b"photo")

            for capacity_gb in (25, 50, 100):
                with self.subTest(capacity_gb=capacity_gb), patch(
                    "mdisk._media_capacity"
                ) as media_capacity, patch(
                    "mdisk.estimate_iso_size",
                    return_value=capacity_gb * 1_000_000_000 + 1,
                ), patch("mdisk._create_split_images") as create_split_images:
                    create_disk(
                        source,
                        root / "archive.iso",
                        "ARCHIVE",
                        "/dev/sr0",
                        split=True,
                        capacity_gb=capacity_gb,
                        make_parity=False,
                        callback=lambda _: None,
                    )

                    media_capacity.assert_not_called()
                    self.assertEqual(
                        create_split_images.call_args.args[3],
                        capacity_gb * 1_000_000_000,
                    )

    def test_iso_destination_is_checked_before_creation(self):
        with tempfile.TemporaryDirectory() as temporary:
            image = Path(temporary) / "new" / "archive.iso"
            _validate_iso_destination(image)
            self.assertTrue(image.parent.is_dir())
            self.assertEqual(list(image.parent.iterdir()), [])

            with patch("mdisk.tempfile.NamedTemporaryFile", side_effect=PermissionError("read-only")):
                with self.assertRaisesRegex(DiskError, "Cannot save an ISO"):
                    _validate_iso_destination(image)

    def test_existing_parity_outputs_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "CONTENT" / "album").mkdir(parents=True)
            (root / "CONTENT" / "album" / "photo.jpg").write_bytes(b"photo")
            redundancy = root / "redundancy"
            redundancy.mkdir()
            existing = redundancy / "album.vol00+01.par2"
            existing.touch()

            with self.assertRaisesRegex(DiskError, "PAR2 output already exists"):
                _check_existing_parity_outputs(root)

    def test_media_capacity_is_parsed_from_dvd_rw_mediainfo(self):
        self.assertEqual(
            _parse_media_capacity("READ CAPACITY: 2,298,496*2KB"),
            2_298_496 * 2048,
        )
        sample = (
            "READ FORMAT CAPACITIES:\n"
            " unformatted: 12219392*2048=25025314816\n"
            "READ TRACK INFORMATION[#1]:\n"
            " Free Blocks: 12219392*2KB\n"
            "READ CAPACITY: 0*2048=0\n"
        )
        self.assertEqual(_parse_media_capacity(sample), 12_219_392 * 2048)
        with self.assertRaisesRegex(DiskError, "Could not determine writable media capacity"):
            _parse_media_capacity("No media information")

    def test_media_info_can_be_appended_to_log_file(self):
        output = "Free Blocks: 100*2KB\n"
        with tempfile.TemporaryDirectory() as temporary:
            log_file = Path(temporary) / "media.txt"
            log_file.write_text("Previous run\n")
            with patch("mdisk._require_program", return_value="/usr/bin/dvd+rw-mediainfo"), patch(
                "mdisk.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    args=["dvd+rw-mediainfo", "/dev/sr0"],
                    returncode=0,
                    stdout=output,
                ),
            ):
                capacity = _media_capacity("/dev/sr0", lambda _: None, log_file)

            self.assertEqual(capacity, 100 * 2048)
            contents = log_file.read_text()
            self.assertIn("Previous run", contents)
            self.assertIn("Free Blocks: 100*2KB", contents)
            self.assertIn("Exit status: 0", contents)
    def test_missing_applications_groups_alternatives_and_features(self):
        installed = {"genisoimage", "dd"}
        with patch(
            "mdisk.shutil.which",
            side_effect=lambda program: f"/usr/bin/{program}" if program in installed else None,
        ):
            missing = _missing_applications()

        self.assertFalse(any(item.startswith("ISO creation:") for item in missing))
        self.assertFalse(any(item.startswith("disc verification:") for item in missing))
        self.assertTrue(any(item.startswith("PAR2 recovery files:") for item in missing))
        self.assertTrue(any(item.startswith("disc writing:") for item in missing))

    def test_check_iso_fit_reports_fit_and_rejects_oversize(self):
        with tempfile.TemporaryDirectory() as temporary:
            image = Path(temporary) / "archive.iso"
            image.write_bytes(b"iso data")
            messages = []
            with patch("mdisk._media_capacity", return_value=8):
                check_iso_fit(image, "/dev/sr0", callback=messages.append)
            self.assertTrue(any("ISO fits the media" in message for message in messages))

            with patch("mdisk._media_capacity", return_value=7):
                with self.assertRaisesRegex(DiskError, "does not fit the media"):
                    check_iso_fit(image, "/dev/sr0", callback=lambda _: None)

    def test_manifest_round_trips_spaces_and_newlines(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "folder").mkdir()
            (root / "folder" / "two words\nhere.txt").write_bytes(b"archive data")

            _make_manifest(root, lambda _: None)
            _check_manifest(root, lambda _: None)

            self.assertTrue((root / "manifest.sha256").is_file())
            self.assertEqual(_content_files(root), ["folder/two words\nhere.txt"])

    def test_manifest_reports_hashing_progress(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data = root / "large.bin"
            data.write_bytes(b"x" * (2 * 1024 * 1024 + 17))
            updates = []

            _make_manifest(root, lambda _: None, lambda current, total: updates.append((current, total)))

            self.assertEqual(updates[0], (0, data.stat().st_size))
            self.assertEqual(updates[-1], (data.stat().st_size, data.stat().st_size))
            self.assertEqual(updates, sorted(updates))

    def test_manifest_reports_progress_for_empty_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "one").touch()
            (root / "two").touch()
            updates = []

            _make_manifest(root, lambda _: None, lambda current, total: updates.append((current, total)))

            self.assertEqual(updates, [(0, 2), (1, 2), (2, 2)])

    def test_parity_creation_reports_opening_file_count(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            content = root / "CONTENT"
            for directory, filename in (("one", "first.bin"), ("two", "second.bin")):
                target = content / directory / filename
                target.parent.mkdir(parents=True)
                target.write_bytes(b"data")
            updates = []
            logs = []

            def fake_run(command, callback, **_kwargs):
                self.assertIsNone(_kwargs["cancel_event"])
                directory = Path(command[-1])
                file_path = next(path for path in directory.rglob("*") if path.is_file())
                callback(f"Opening: {file_path}")
                callback("Wrote 134217600 bytes to disk")
                callback("Writing recovery packets")
                callback("Writing recovery packets from sample.par2")
                callback("Recovery packets complete")

            with patch("mdisk._require_program", return_value="par2"), patch(
                "mdisk._run", side_effect=fake_run
            ):
                _create_parity_files(
                    root,
                    15,
                    4_194_304,
                    logs.append,
                    lambda current, total, name: updates.append((current, total, name)),
                )

            self.assertEqual(
                updates,
                [
                    (1, 2, str(content / "one" / "first.bin")),
                    (2, 2, str(content / "two" / "second.bin")),
                ],
            )
            self.assertFalse(any(log.startswith("Opening:") for log in logs))
            self.assertFalse(any(log.startswith("Wrote ") for log in logs))
            self.assertFalse(any(log.startswith("Writing recovery packets") for log in logs))
            self.assertEqual(logs.count("Recovery packets complete"), 2)

    def test_noisy_parity_status_messages_are_recognized(self):
        self.assertTrue(_is_noisy_par2_status("Writing recovery packets"))
        self.assertTrue(_is_noisy_par2_status("Writing recovery packets from sample.par2"))
        self.assertTrue(_is_noisy_par2_status("Wrote 134217412 bytes to disk"))
        self.assertTrue(_is_noisy_par2_status("\x1b[32mWrote 134217412 bytes to disk\x1b[0m"))
        self.assertFalse(_is_noisy_par2_status("Recovery packets complete"))

    def test_manifest_reports_modified_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data = root / "photo.jpg"
            data.write_bytes(b"original")
            _make_manifest(root, lambda _: None)
            data.write_bytes(b"modified")

            with self.assertRaisesRegex(DiskError, "Checksum verification failed"):
                _check_manifest(root, lambda _: None)

    def test_symlinks_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            external = root.parent / f"{root.name}-external"
            external.write_text("outside")
            try:
                (root / "link").symlink_to(external)
                with self.assertRaisesRegex(DiskError, "Symbolic links are not supported"):
                    _content_files(root)
            finally:
                external.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
