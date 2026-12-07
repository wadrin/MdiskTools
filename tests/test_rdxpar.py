import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from mdisk import DiskError, OperationCancelled, _check_manifest
from rdxpar import archive_folder_name, create_rdx_archive


class RdxArchiveTests(unittest.TestCase):
    def test_copies_source_and_creates_manifest_and_parity_without_modifying_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "Photos"
            destination = root / "RDX"
            photo = source / "CONTENT" / "Album" / "photo.jpg"
            photo.parent.mkdir(parents=True)
            destination.mkdir()
            photo.write_bytes(b"photo bytes")
            source_manifest = source / "manifest.sha256"
            source_manifest.write_text("old manifest")
            old_parity = source / "redundancy" / "old.par2"
            old_parity.parent.mkdir()
            old_parity.write_bytes(b"old parity")

            def fake_parity(target, recovery, block_size, callback, file_progress, cancel_event):
                self.assertEqual(recovery, 15)
                self.assertEqual(block_size, 4_194_304)
                self.assertIsNotNone(callback)
                self.assertIsNone(file_progress)
                self.assertIsNone(cancel_event)
                parity = target / "redundancy" / "Album.par2"
                parity.parent.mkdir(exist_ok=True)
                parity.write_bytes(b"new parity")

            with patch("rdxpar._create_parity_files", side_effect=fake_parity):
                archive = create_rdx_archive(
                    source,
                    destination,
                    callback=lambda _: None,
                )

            self.assertEqual(archive, destination / archive_folder_name(source))
            self.assertEqual((archive / "CONTENT" / "Album" / "photo.jpg").read_bytes(), b"photo bytes")
            self.assertEqual((archive / "redundancy" / "Album.par2").read_bytes(), b"new parity")
            self.assertFalse((archive / "redundancy" / "old.par2").exists())
            self.assertEqual(source_manifest.read_text(), "old manifest")
            self.assertEqual(old_parity.read_bytes(), b"old parity")
            _check_manifest(archive, lambda _: None)

    def test_no_parity_still_copies_empty_directories_and_manifest(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "Archive"
            destination = root / "RDX"
            source.mkdir()
            destination.mkdir()
            (source / "empty").mkdir()
            (source / "data.bin").write_bytes(b"data")

            archive = create_rdx_archive(
                source,
                destination,
                make_parity=False,
                callback=lambda _: None,
            )

            self.assertTrue((archive / "empty").is_dir())
            self.assertTrue((archive / "manifest.sha256").is_file())
            self.assertFalse((archive / "redundancy").exists())
            _check_manifest(archive, lambda _: None)

    def test_refuses_to_overwrite_an_existing_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "Archive"
            destination = root / "RDX"
            source.mkdir()
            destination.mkdir()
            (source / "data.bin").write_bytes(b"data")
            (destination / archive_folder_name(source)).mkdir()

            with self.assertRaisesRegex(DiskError, "already exists"):
                create_rdx_archive(source, destination, make_parity=False, callback=lambda _: None)

    def test_destination_must_be_outside_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "Archive"
            destination = source / "RDX"
            destination.mkdir(parents=True)
            (source / "data.bin").write_bytes(b"data")

            with self.assertRaisesRegex(DiskError, "outside the source"):
                create_rdx_archive(source, destination, make_parity=False, callback=lambda _: None)

    def test_cancellation_removes_partial_staging_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "Archive"
            destination = root / "RDX"
            (source / "CONTENT" / "Album").mkdir(parents=True)
            destination.mkdir()
            (source / "CONTENT" / "Album" / "data.bin").write_bytes(b"data")
            cancel_event = threading.Event()

            def cancel_parity(target, recovery, block_size, callback, file_progress, event):
                self.assertEqual(recovery, 15)
                self.assertEqual(block_size, 4_194_304)
                self.assertIsNotNone(callback)
                self.assertIsNone(file_progress)
                self.assertIs(event, cancel_event)
                partial = target / "redundancy" / "partial.par2"
                partial.parent.mkdir(exist_ok=True)
                partial.write_bytes(b"partial")
                event.set()

            with patch("rdxpar._create_parity_files", side_effect=cancel_parity):
                with self.assertRaises(OperationCancelled):
                    create_rdx_archive(
                        source,
                        destination,
                        callback=lambda _: None,
                        cancel_event=cancel_event,
                    )

            self.assertFalse((destination / archive_folder_name(source)).exists())
            self.assertFalse((destination / f".{archive_folder_name(source)}.rdxpar-partial").exists())


if __name__ == "__main__":
    unittest.main()
