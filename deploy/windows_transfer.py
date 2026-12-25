"""Transfer the Windows LIVE configuration and SQLite snapshots with AES-GCM."""

import argparse
import io
import secrets
import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


ROOT = Path(__file__).resolve().parents[1]
CAPTURES = ROOT / "captures"
LEGACY_ARCHIVE = CAPTURES / "windows-transfer.zip.enc"
ARCHIVE = Path.home() / ".roadsignal" / "windows-transfer.zip.enc"
KEY = Path.home() / ".roadsignal" / "windows-transfer.key"
FILES = (".env", "captures/telegram-live-owner-test.db", "captures/telegram-live-owner-test-live-parser.db")
FORMAT = b"ROADSignal Windows transfer v1"


def snapshot(path):
    # SQLite may need to recover a hot rollback journal before it can read the database.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)) as source:
        with closing(sqlite3.connect(":memory:")) as copy:
            source.backup(copy)
            return copy.serialize()


def export(archive_path):
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(FILES[0], (ROOT / FILES[0]).read_bytes())
        # A delivery is recorded after its parser event. Copy deliveries first while the monitor runs.
        for name in FILES[1:]:
            archive.writestr(name, snapshot(ROOT / name))
    if not KEY.exists():
        KEY.parent.mkdir(parents=True, exist_ok=True)
        with KEY.open("xb") as file:
            file.write(AESGCM.generate_key(bit_length=256))
    nonce = secrets.token_bytes(12)
    encrypted = AESGCM(KEY.read_bytes()).encrypt(nonce, packed.getvalue(), FORMAT)
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = archive_path.with_suffix(".tmp")
    temporary.write_bytes(nonce + encrypted)
    temporary.replace(archive_path)
    print(f"Encrypted snapshot: {archive_path}\nTransfer the key separately: {KEY}\n"
          "Do not commit the snapshot or the key to Git.")


def restore(archive_path):
    encrypted = archive_path.read_bytes()
    packed = AESGCM(KEY.read_bytes()).decrypt(encrypted[:12], encrypted[12:], FORMAT)
    with zipfile.ZipFile(io.BytesIO(packed)) as archive:
        if sorted(archive.namelist()) != sorted(FILES):
            raise ValueError("Unexpected archive contents.")
        files = [(ROOT / name, archive.read(name)) for name in FILES]
    destinations = [path for path, _ in files]
    destinations.extend(path.with_name(path.name + suffix) for path, _ in files[1:]
                        for suffix in ("-wal", "-shm", "-journal"))
    for path in destinations:
        if path.exists():
            raise FileExistsError(f"Restore would overwrite existing data: {path}")
    created = []
    try:
        for path, data in files:
            with path.open("xb") as file:
                created.append(path)
                file.write(data)
    except OSError:
        for path in created:
            path.unlink()
        raise
    print("Restored Telegram settings and both LIVE databases.")


def default_archive(action, explicit):
    if explicit is not None:
        return explicit
    if action == "restore" and not ARCHIVE.exists() and LEGACY_ARCHIVE.exists():
        return LEGACY_ARCHIVE
    return ARCHIVE


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("export", "restore"))
    parser.add_argument("--archive", type=Path, help="Path to the encrypted snapshot. "
                        "By default it is stored outside the repository in ~/.roadsignal.")
    args = parser.parse_args()
    archive_path = default_archive(args.action, args.archive)
    try:
        (export if args.action == "export" else restore)(archive_path)
    except InvalidTag:
        parser.exit(2, "Wrong transfer key or damaged archive.\n")
    except (OSError, sqlite3.Error, ValueError, zipfile.BadZipFile) as error:
        parser.exit(2, f"{error}\n")
