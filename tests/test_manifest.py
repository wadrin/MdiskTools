from datetime import date
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mdisk import (
    DiskError,
    _check_manifest,
    _check_existing_parity_outputs,
    _content_files,
    _create_parity_files,
    _make_manifest,
    _missing_applications,
    _parse_media_capacity,
    _tool_progress,
    _validate_iso_destination,
    _volume_label,
    check_iso_fit,
    write_iso,
)


class ManifestTests(unittest.TestCase):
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

    def test_write_iso_rejects_missing_image(self):
        with tempfile.TemporaryDirectory() as temporary:
            missing = Path(temporary) / "missing.iso"
            with self.assertRaisesRegex(DiskError, "ISO image does not exist"):
                write_iso(missing, "/dev/sr0", callback=lambda _: None)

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
        with self.assertRaisesRegex(DiskError, "Could not find media capacity"):
            _parse_media_capacity("No media information")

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

            def fake_run(command, callback, **kwargs):
                directory = Path(command[-1])
                file_path = next(path for path in directory.rglob("*") if path.is_file())
                callback(f"Opening: {file_path}")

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
