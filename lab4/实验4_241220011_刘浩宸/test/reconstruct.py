"""Reconstruct a test subject from the distributed fixed sources and patches."""
import argparse
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", choices=["baseline", "seeded"])
    parser.add_argument("destination", type=Path, help="new directory to create")
    args = parser.parse_args()
    destination = args.destination.resolve()
    if destination.exists():
        parser.error("destination already exists")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        subject = Path(temp) / "subject"
        shutil.copytree(ROOT / "project" / "boan", subject / "boan",
                        ignore=shutil.ignore_patterns("__pycache__"))
        patches = ["baseline"] if args.version == "baseline" else ["baseline", "seeded"]
        for name in patches:
            patch = ROOT / "test" / f"{name}.patch"
            subprocess.run(["patch", "-p1", "-i", str(patch)], cwd=subject, check=True)
        subject.rename(destination)


if __name__ == "__main__":
    main()
