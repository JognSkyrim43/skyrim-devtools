"""Make a verified MO2 profile backup while Mod Organizer is closed."""

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import tempfile


def manifest(root):
    entries = {}
    for path in root.iterdir():
        if path.is_symlink() or path.is_junction():
            raise ValueError(f"Cannot back up a linked entry: {path}")
        if path.is_dir():
            entries[path.name] = manifest(path)
        elif path.is_file():
            with path.open("rb") as stream:
                entries[path.name] = hashlib.file_digest(stream, "sha256").hexdigest()
        else:
            raise ValueError(f"Cannot back up this entry: {path}")
    return entries


def backup(profiles, ini, destination):
    if not profiles.is_dir() or not ini.is_file():
        raise ValueError("A profiles directory and ModOrganizer.ini file are required")
    if profiles.is_symlink() or profiles.is_junction() or ini.is_symlink():
        raise ValueError("Pass the actual profiles and INI paths")
    destination = destination.absolute()
    if destination.resolve().is_relative_to(profiles.resolve()):
        raise ValueError("The backup destination must be outside the profiles directory")
    if os.path.lexists(destination):
        raise FileExistsError(destination)

    profiles_before = manifest(profiles)
    if not profiles_before:
        raise ValueError(f"The profiles directory is empty: {profiles}")
    with ini.open("rb") as stream:
        ini_before = hashlib.file_digest(stream, "sha256").hexdigest()
    expected = {"profiles": profiles_before, "ModOrganizer.ini": ini_before}
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".mo2-backup-", dir=destination.parent) as staging:
        copy = Path(staging) / "backup"
        shutil.copytree(profiles, copy / "profiles", symlinks=True)
        shutil.copy2(ini, copy / "ModOrganizer.ini")
        if manifest(copy) != expected:
            raise OSError("Backup verification failed. Check that MO2 is closed and the source files are stable.")
        copy.rename(destination)
    return sum(path.is_file() for path in destination.rglob("*"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("instance", type=Path, help="MO2 instance directory containing ModOrganizer.ini")
    parser.add_argument("destination", type=Path, help="New backup directory")
    parser.add_argument("--profiles", type=Path, help="Profiles directory if stored outside the instance")
    args = parser.parse_args()
    try:
        count = backup(args.profiles or args.instance / "profiles", args.instance / "ModOrganizer.ini", args.destination)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Backup failed: {error}\n")
    print(f"Verified {count} files in {args.destination.resolve()}")


if __name__ == "__main__":
    main()
