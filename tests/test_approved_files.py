import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
import stat
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from scripts import approved_files
from scripts.approved_files import FileOperationError, prepare_operation


class ApprovedFilesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve() / "workspace"
        self.work.mkdir()
        self.source = self.work / "source.txt"
        self.source.write_bytes(b"synthetic contents\n")
        self.destination = self.work / "destination.txt"

    def assert_error(self, code):
        return self.assertRaisesRegex(FileOperationError, "^" + code + "$")

    def test_detail_binds_file_bytes_and_absent_destination_and_executes_once(self):
        with prepare_operation(self.work, "rename", self.source.name, self.destination.name) as approved:
            details = asdict(approved.details)
            file = details["source"]["file"]
            self.assertEqual(file["inode"], self.source.stat().st_ino)
            self.assertEqual(file["sha256"], hashlib.sha256(self.source.read_bytes()).hexdigest())
            self.assertIsNone(details["destination"]["file"])
            self.assertFalse(self.destination.exists())
            approved.execute(lambda: self.assertTrue(self.source.is_file()))
            with self.assert_error("operation_used"):
                approved.execute(lambda: self.fail("authorization called twice"))
        self.assertFalse(self.source.exists())
        self.assertEqual(self.destination.read_bytes(), b"synthetic contents\n")

    def test_move_across_directories_and_delete(self):
        nested = self.work / "nested"
        nested.mkdir()
        relative = "nested/destination.txt"
        with prepare_operation(self.work, "move", self.source.name, relative) as approved:
            approved.execute(lambda: None)
        self.assertFalse(self.source.exists())
        self.assertEqual((self.work / relative).read_bytes(), b"synthetic contents\n")
        with prepare_operation(self.work, "delete", relative) as approved:
            approved.execute(lambda: None)
        self.assertFalse((self.work / relative).exists())

    def test_overwrite_preserves_source_and_target_mode(self):
        self.destination.write_bytes(b"old\n")
        self.destination.chmod(0o640)
        previous_inode = self.destination.stat().st_ino
        with prepare_operation(self.work, "overwrite", self.source.name, self.destination.name) as approved:
            self.assertEqual(sorted(os.listdir(self.work)), [self.destination.name, self.source.name])
            approved.execute(lambda: self.assertEqual(self.destination.read_bytes(), b"old\n"))
        self.assertEqual(self.destination.read_bytes(), self.source.read_bytes())
        self.assertNotEqual(self.destination.stat().st_ino, previous_inode)
        self.assertEqual(stat.S_IMODE(self.destination.stat().st_mode), 0o640)
        self.assertEqual(sorted(os.listdir(self.work)), [self.destination.name, self.source.name])

    def test_authorization_failure_cleans_staged_file_and_spends_attempt(self):
        self.destination.write_bytes(b"old\n")

        def deny():
            raise RuntimeError("approval expired")

        with prepare_operation(self.work, "overwrite", self.source.name, self.destination.name) as approved:
            with self.assertRaisesRegex(RuntimeError, "^approval expired$"):
                approved.execute(deny)
            with self.assert_error("operation_used"):
                approved.execute(lambda: self.fail("authorization called twice"))
        self.assertEqual(self.destination.read_bytes(), b"old\n")
        self.assertEqual(sorted(os.listdir(self.work)), [self.destination.name, self.source.name])

    def test_detects_changed_source_even_when_original_mtime_is_restored(self):
        status = self.source.stat()
        with prepare_operation(self.work, "delete", self.source.name) as approved:
            self.source.write_bytes(b"different contents\n")
            os.utime(self.source, ns=(status.st_atime_ns, status.st_mtime_ns))
            with self.assert_error("resource_changed"):
                approved.execute(lambda: self.fail("stale approval was consumed"))
        self.assertEqual(self.source.read_bytes(), b"different contents\n")

    def test_detects_overwrite_target_swap(self):
        self.destination.write_bytes(b"old\n")
        with prepare_operation(self.work, "overwrite", self.source.name, self.destination.name) as approved:
            replacement = self.work / "replacement.txt"
            replacement.write_bytes(b"old\n")
            replacement.replace(self.destination)
            with self.assert_error("resource_changed"):
                approved.execute(lambda: self.fail("stale approval was consumed"))
        self.assertEqual(self.destination.read_bytes(), b"old\n")

    def test_checks_source_metadata_after_hashing_destination(self):
        self.destination.write_bytes(b"old\n")
        target_inode = self.destination.stat().st_ino
        read_digest = approved_files._read_digest

        def modify_source_during_destination_hash(descriptor, target=None):
            if os.fstat(descriptor).st_ino == target_inode:
                self.source.write_bytes(b"changed during target hash")
            return read_digest(descriptor, target)

        with prepare_operation(self.work, "overwrite", self.source.name, self.destination.name) as approved:
            with patch.object(approved_files, "_read_digest", side_effect=modify_source_during_destination_hash):
                with self.assert_error("resource_changed"):
                    approved.execute(lambda: self.fail("stale approval was consumed"))
        self.assertEqual(self.destination.read_bytes(), b"old\n")

    def test_detects_root_and_directory_substitutions(self):
        nested = self.work / "nested"
        nested.mkdir()
        source = nested / "source.txt"
        self.source.rename(source)
        with prepare_operation(self.work, "delete", "nested/source.txt") as approved:
            nested.rename(self.work / "previous")
            nested.mkdir()
            with self.assert_error("resource_changed"):
                approved.execute(lambda: self.fail("detached directory was accepted"))
        self.assertTrue((self.work / "previous/source.txt").is_file())
        with prepare_operation(self.work, "delete", "previous/source.txt") as approved:
            moved = self.work.with_name("moved-workspace")
            self.work.rename(moved)
            self.work.mkdir()
            with self.assert_error("resource_changed"):
                approved.execute(lambda: self.fail("detached root was accepted"))
        self.assertTrue((moved / "previous/source.txt").is_file())

    def test_rejects_traversal_metadata_aliases_symlinks_hardlinks_and_special_files(self):
        nested = self.work / "nested"
        nested.mkdir()
        (self.work / "link-dir").symlink_to(nested, target_is_directory=True)
        (self.work / "link.txt").symlink_to(self.source)
        os.link(self.source, self.work / "hard.txt")
        os.mkfifo(self.work / "fifo")
        for name in ("../source.txt", "/source.txt", "nested//name", "nested/./name", ".GIT/config", "a\nfile"):
            with self.subTest(name=name), self.assert_error("invalid_path"):
                with prepare_operation(self.work, "delete", name):
                    self.fail("invalid path accepted")
        for name in ("link.txt", "hard.txt", "source.txt", "fifo", "nested"):
            with self.subTest(name=name), self.assert_error("unsafe_resource"):
                with prepare_operation(self.work, "delete", name):
                    self.fail("unsafe resource accepted")
        with self.assert_error("unsafe_resource"):
            with prepare_operation(self.work, "delete", "link-dir/file"):
                self.fail("symlink directory accepted")
        with self.assert_error("invalid_workspace"):
            with prepare_operation(self.work / "link-dir", "delete", "file"):
                self.fail("symlink root accepted")

    def test_operation_scope_and_existing_destination(self):
        self.destination.write_bytes(b"old\n")
        for op in ("move", "rename"):
            with self.subTest(op=op), self.assert_error("destination_exists"):
                with prepare_operation(self.work, op, self.source.name, self.destination.name):
                    self.fail("existing destination was accepted")
        (self.work / "dir").mkdir()
        with self.assert_error("invalid_operation"):
            with prepare_operation(self.work, "rename", self.source.name, "dir/file"):
                self.fail("rename across directories was accepted")
        with self.assert_error("invalid_operation"):
            with prepare_operation(self.work, "overwrite", self.source.name, self.source.name):
                self.fail("self overwrite was accepted")

    def test_atomic_move_does_not_replace_destination_at_mutation_boundary(self):
        def create_destination():
            self.destination.write_bytes(b"racing file")

        with prepare_operation(self.work, "move", self.source.name, self.destination.name) as approved:
            with self.assert_error("destination_exists"):
                approved.execute(create_destination)
        self.assertEqual(self.destination.read_bytes(), b"racing file")
        self.assertTrue(self.source.is_file())

    def test_root_lock_excludes_another_prepared_operation_until_exit(self):
        with prepare_operation(self.work, "delete", self.source.name):
            with self.assert_error("workspace_busy"):
                with prepare_operation(self.work, "delete", self.source.name):
                    self.fail("second operation acquired held lock")
        with prepare_operation(self.work, "delete", self.source.name):
            self.assertTrue(self.source.is_file())

    def test_operand_lock_excludes_operations_through_nested_workspace_roots(self):
        nested = self.work / "nested"
        deepest = nested / "deepest"
        deepest.mkdir(parents=True)
        source = deepest / self.source.name
        self.source.rename(source)
        with prepare_operation(self.work, "delete", "nested/deepest/source.txt"):
            with self.assert_error("workspace_busy"):
                with prepare_operation(nested, "delete", "deepest/source.txt"):
                    self.fail("second root acquired the held operand directory")
        with prepare_operation(nested, "delete", "deepest/source.txt"):
            self.assertTrue(source.is_file())

    def test_overwrite_refuses_special_permissions_without_consuming_approval(self):
        self.destination.write_bytes(b"old\n")
        self.destination.chmod(0o4640)
        with prepare_operation(self.work, "overwrite", self.source.name, self.destination.name) as approved:
            with self.assert_error("unsupported_metadata"):
                approved.execute(lambda: self.fail("unsupported metadata consumed approval"))
        self.assertEqual(self.destination.read_bytes(), b"old\n")
        self.assertEqual(stat.S_IMODE(self.destination.stat().st_mode), 0o4640)
        self.assertEqual(sorted(os.listdir(self.work)), [self.destination.name, self.source.name])

    def test_closed_preparation_cannot_execute(self):
        with prepare_operation(self.work, "delete", self.source.name) as approved:
            pass
        with self.assert_error("operation_used"):
            approved.execute(lambda: self.fail("closed authorization was called"))
        self.assertTrue(self.source.is_file())

    def test_concurrent_calls_to_execute_consume_at_most_one_approval(self):
        entered = Event()
        release = Event()

        def authorize():
            entered.set()
            self.assertTrue(release.wait(2))

        with prepare_operation(self.work, "delete", self.source.name) as approved:
            with ThreadPoolExecutor(max_workers=2) as executor:
                first = executor.submit(approved.execute, authorize)
                self.assertTrue(entered.wait(2))
                second = executor.submit(approved.execute, lambda: self.fail("approval consumed twice"))
                release.set()
                first.result(2)
                with self.assert_error("operation_used"):
                    second.result(2)
        self.assertFalse(self.source.exists())

    def test_mutation_failure_and_post_mutation_sync_failure_are_uncertain(self):
        with prepare_operation(self.work, "delete", self.source.name) as approved:
            with patch("scripts.approved_files.os.unlink", side_effect=OSError("private details")):
                with self.assert_error("outcome_uncertain"):
                    approved.execute(lambda: None)
        self.assertTrue(self.source.is_file())
        with prepare_operation(self.work, "delete", self.source.name) as approved:
            with patch("scripts.approved_files.os.fsync", side_effect=OSError("private details")):
                with self.assert_error("outcome_uncertain"):
                    approved.execute(lambda: None)
        self.assertFalse(self.source.exists())


if __name__ == "__main__":
    unittest.main()
