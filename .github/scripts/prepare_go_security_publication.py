import argparse
import stat
from pathlib import Path


DEPENDENCY_FILES = (
    "go.mod",
    "go.sum",
    "test/e2e/testdata/fake-device-plugin/go.mod",
    "test/e2e/testdata/fake-device-plugin/go.sum",
)
REPORT_FILE = "go-security-updates.md"


def prepare_publication(candidate, root, report):
    if candidate.is_symlink() or not candidate.is_dir():
        raise ValueError("Publication artifact must be a regular directory.")
    expected = {*DEPENDENCY_FILES, REPORT_FILE}
    files = {}
    for path in candidate.rglob("*"):
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        if not stat.S_ISREG(mode):
            raise ValueError(f"Publication artifact contains a non-regular file: {path}")
        relative = path.relative_to(candidate).as_posix()
        if relative not in expected:
            raise ValueError(f"Unexpected publication file: {relative}")
        files[relative] = path
    missing = expected - files.keys()
    if missing:
        raise ValueError(f"Missing publication files: {', '.join(sorted(missing))}")
    for relative in DEPENDENCY_FILES:
        (root / relative).write_bytes(files[relative].read_bytes())
    report.write_bytes(files[REPORT_FILE].read_bytes())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    prepare_publication(args.candidate, Path.cwd(), args.report)
    print("Validated dependency-only artifact for publication.")


if __name__ == "__main__":
    main()
