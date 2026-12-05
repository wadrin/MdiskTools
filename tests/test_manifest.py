import tempfile
import unittest
from pathlib import Path

from mdisk import DiskError, _check_manifest, _content_files, _make_manifest


class ManifestTests(unittest.TestCase):
    def test_manifest_round_trips_spaces_and_newlines(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "folder").mkdir()
            (root / "folder" / "two words\nhere.txt").write_bytes(b"archive data")

            _make_manifest(root, lambda _: None)
            _check_manifest(root, lambda _: None)

            self.assertTrue((root / "manifest.sha256").is_file())
            self.assertEqual(_content_files(root), ["folder/two words\nhere.txt"])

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
