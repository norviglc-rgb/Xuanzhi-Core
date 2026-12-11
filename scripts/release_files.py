"""Build-independent SHA-256 manifest and validation of the actual distributables."""
import argparse
import hashlib
from pathlib import Path
import re
import sys

def manifest(root):
    names = sorted(root.glob("xuanzhi_core-*"))
    wheel = [p for p in names if re.fullmatch(r"xuanzhi_core-[0-9]+\.[0-9]+\.[0-9]+-py3-none-any\.whl", p.name)]
    sdist = [p for p in names if re.fullmatch(r"xuanzhi_core-[0-9]+\.[0-9]+\.[0-9]+\.tar\.gz", p.name)]
    if len(wheel) != 1 or len(sdist) != 1 or len(names) != 2:
        raise ValueError("expected exactly one Xuanzhi wheel and one source archive")
    version = wheel[0].name.split("-")[1]
    if sdist[0].name != f"xuanzhi_core-{version}.tar.gz":
        raise ValueError("wheel and source versions do not match")
    lines = []
    for p in names:
        h = hashlib.sha256()
        with p.open("rb") as f:
            for part in iter(lambda: f.read(1024 * 1024), b""):
                h.update(part)
        lines.append(f"{h.hexdigest()}  {p.name}\n")
    return "".join(lines).encode("ascii")

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["write", "verify"])
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        expected = manifest(args.directory)
        target = args.directory / "SHA256SUMS"
        if args.operation == "write":
            with target.open("xb") as f:
                f.write(expected)
        elif target.read_bytes() != expected:
            raise ValueError("SHA256SUMS does not match the downloaded files")
    except (OSError, ValueError) as exc:
        sys.exit(str(exc))
    print(expected.decode("ascii"), end="")

if __name__ == "__main__":
    main()
