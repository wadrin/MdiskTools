import tempfile
import unittest
from pathlib import Path

from mdisk import (
    DiskError,
    _check_manifest,
    _content_files,
    _make_manifest,
    _processing_percentage,
    write_iso,
)


class ManifestTests(unittest.TestCase):
    def test_processing_percentage_is_parsed_for_fixed_progress_display(self):
        self.assertEqual(_processing_percentage("Processing: 59.4%"), 59.4)
        self.assertEqual(_processing_percentage("Processing: 120%"), 100)
        self.assertIsNone(_processing_percentage("Hashing files..."))

    def test_write_iso_rejects_missing_image(self):
        with tempfile.TemporaryDirectory() as temporary:
            missing = Path(temporary) / "missing.iso"
            with self.assertRaisesRegex(DiskError, "ISO image does not exist"):
                write_iso(missing, "/dev/sr0", callback=lambda _: None)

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
