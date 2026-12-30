"""Export only the explicitly listed regular Git blobs from a single reviewed commit."""

import argparse
import subprocess
from pathlib import Path, PurePosixPath


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], check=True, capture_output=True).stdout


def export(ref: str, destination: Path) -> None:
    repo = Path(git("rev-parse", "--show-toplevel").decode().strip()).resolve()
    if destination.resolve().is_relative_to(repo):
        raise ValueError("destination must be outside the repository")
    commit = git("rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
    manifest = git("show", f"{commit}:PUBLIC_FILES.txt").decode().splitlines()
    if not manifest or len(manifest) != len(set(manifest)):
        raise ValueError("empty or duplicate public manifest")
    tracked: dict[str, str] = {}
    for entry in git("ls-tree", "-r", "-z", commit).split(b"\0"):
        if not entry:
            continue
        metadata, raw_path = entry.split(b"\t", 1)
        mode, kind, _sha = metadata.decode().split()
        path = raw_path.decode()
        if kind != "blob" or mode not in {"100644", "100755"}:
            raise ValueError("public snapshot contains a non-regular file")
        posix = PurePosixPath(path)
        if (
            posix.is_absolute()
            or ".." in posix.parts
            or any(part.lower() == ".git" for part in posix.parts)
            or "\\" in path
            or ":" in path
        ):
            raise ValueError("invalid public snapshot path")
        tracked[path] = mode
    if len({path.casefold() for path in tracked}) != len(tracked):
        raise ValueError("case-insensitive path collision")
    if set(manifest) != set(tracked):
        raise ValueError("public manifest differs from exact tracked snapshot; inspect privately")
    destination.mkdir(parents=False, exist_ok=False)
    for path in manifest:
        output = destination / path
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(git("show", f"{commit}:{path}"))
        output.chmod(0o755 if tracked[path] == "100755" else 0o644)
    print(f"Exported {len(manifest)} reviewed paths without Git metadata.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="New destination outside the repository")
    parser.add_argument("--ref", default="HEAD", help="Exact reviewed commit; defaults to HEAD")
    args = parser.parse_args()
    export(args.ref, args.destination)


if __name__ == "__main__":
    main()
