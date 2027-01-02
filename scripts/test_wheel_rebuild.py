"""Exercise repeated PEP 517 builds from a disposable source checkout."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]


def build_wheel(checkout: Path, output: Path) -> Path:
    output.mkdir()
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from setuptools.build_meta import build_wheel; build_wheel(sys.argv[1])",
            str(output),
        ],
        cwd=checkout,
        check=True,
    )
    wheel, = output.glob("*.whl")
    return wheel


def check_rebuild(workspace: Path) -> None:
    checkout = workspace / "checkout"
    shutil.copytree(
        ROOT / "src", checkout / "src",
        ignore=shutil.ignore_patterns("*.egg-info", "__pycache__"),
    )
    for name in ("pyproject.toml", "README.md", "LICENSE", "setup.py"):
        if (ROOT / name).is_file():
            shutil.copy2(ROOT / name, checkout / name)

    source = checkout / "src"
    removed = source / "ai_r/parsers/deleted_parser.py"
    removed.write_text("version = 1\n")
    module = source / "ai_reader/__init__.py"
    first = build_wheel(checkout, workspace / "first")
    with ZipFile(first) as archive:
        assert archive.read(removed.relative_to(source).as_posix()) == removed.read_bytes()
        assert archive.read("ai_reader/__init__.py") == module.read_bytes()

    removed.unlink()
    module.write_text("version = 2\n")
    os.utime(module, (946684800, 946684800))  # Source dated 2000, older than the build.
    second = build_wheel(checkout, workspace / "second")
    with ZipFile(second) as archive:
        assert removed.relative_to(source).as_posix() not in archive.namelist()
        assert archive.read("ai_reader/__init__.py") == module.read_bytes()
        template = "ai_r/templates/session_note.md"
        assert archive.read(template) == (source / template).read_bytes()


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        check_rebuild(Path(directory))
