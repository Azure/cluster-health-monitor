import tempfile
import unittest
from pathlib import Path

from prepare_go_security_publication import prepare_publication


class PublicationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.candidate = self.directory / "candidate"
        self.root = self.directory / "checkout"
        self.report = self.directory / "report.md"
        self.dependencies = (
            "go.mod", "go.sum",
            "test/e2e/testdata/fake-device-plugin/go.mod",
            "test/e2e/testdata/fake-device-plugin/go.sum",
        )
        for relative in self.dependencies:
            source = self.candidate / relative
            destination = self.root / relative
            source.parent.mkdir(parents=True, exist_ok=True)
            destination.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(b"updated dependency data\n")
            destination.write_bytes(b"original dependency data\n")
        (self.candidate / "go-security-updates.md").write_text("Update report\n")
        (self.root / "README.md").write_text("Keep unchanged\n")

    def assert_checkout_unchanged(self):
        for relative in self.dependencies:
            self.assertEqual((self.root / relative).read_bytes(), b"original dependency data\n")
        self.assertFalse(self.report.exists())

    def test_copies_only_dependency_files_and_report(self):
        prepare_publication(self.candidate, self.root, self.report)
        for relative in self.dependencies:
            self.assertEqual((self.root / relative).read_bytes(), b"updated dependency data\n")
        self.assertEqual(self.report.read_text(), "Update report\n")
        self.assertEqual((self.root / "README.md").read_text(), "Keep unchanged\n")

    def test_rejects_git_configuration_before_copying_any_files(self):
        configuration = self.candidate / ".git/config"
        configuration.parent.mkdir()
        configuration.write_text("[core]\n\thooksPath = /tmp/untrusted\n")
        with self.assertRaisesRegex(ValueError, "Unexpected publication file"):
            prepare_publication(self.candidate, self.root, self.report)
        self.assert_checkout_unchanged()

    def test_rejects_symlinked_file_directory_or_artifact_root(self):
        for relative in ("go.mod", "extra-directory", None):
            with self.subTest(relative=relative):
                if relative is None:
                    link = self.directory / "candidate-link"
                    link.symlink_to(self.candidate, target_is_directory=True)
                    candidate = link
                else:
                    link = self.candidate / relative
                    if link.exists():
                        link.unlink()
                    link.symlink_to(self.root if relative == "extra-directory" else self.root / "go.mod")
                    candidate = self.candidate
                try:
                    with self.assertRaises(ValueError):
                        prepare_publication(candidate, self.root, self.report)
                    self.assert_checkout_unchanged()
                finally:
                    link.unlink()
                    if relative == "go.mod":
                        link.write_bytes(b"updated dependency data\n")

    def test_rejects_incomplete_artifact_before_copying_any_files(self):
        (self.candidate / "go-security-updates.md").unlink()
        with self.assertRaisesRegex(ValueError, "Missing publication files"):
            prepare_publication(self.candidate, self.root, self.report)
        self.assert_checkout_unchanged()


if __name__ == "__main__":
    unittest.main()
