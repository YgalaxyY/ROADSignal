"""Build a single-file Ubuntu installer from committed code and local map assets."""

import hashlib
import io
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path, PurePosixPath


ROOT = Path(__file__).resolve().parents[1]
PROFILE = "traffic_parser/yandex-live.krasnodar.toml"
MODULES = {"traffic_bot", "traffic_parser", "experiments/traffic_canvas"}
FILES = {
    "README.md", "requirements.txt", "requirements-parser.txt", PROFILE,
    "deploy/roadsignal.service", "deploy/roadsignal.env.example", "deploy/prepare_live.py", "deploy/VPS.md",
}


def git(*args):
    return subprocess.check_output(("git", *args), cwd=ROOT)


def add(archive, name, data):
    info = tarfile.TarInfo(name)
    info.mode = 0o644
    info.size = len(data)
    archive.addfile(info, io.BytesIO(data))


def build(output):
    revision = git("rev-parse", "HEAD").decode().strip()
    tracked = git("ls-tree", "-r", "--name-only", "-z", revision).decode().split("\0")
    modules = {name for name in tracked if PurePosixPath(name).parent.as_posix() in MODULES
               and name.endswith(".py") and not PurePosixPath(name).name.startswith("test_")}
    if not FILES <= set(tracked):
        raise ValueError("Сначала сохраните файлы поставки в коммите.")
    profile = tomllib.loads(git("show", f"{revision}:{PROFILE}").decode())
    assets = [(ROOT / PROFILE).parent / profile[key] for key in ("template", "osm_roads")]
    assets.append(ROOT / "captures/krasnodar-city-boundary.geojson")
    captures = (ROOT / "captures").resolve()
    assets = [path.resolve() for path in assets]
    if any(path.parent != captures or path.suffix not in {".png", ".json", ".geojson"} for path in assets):
        raise ValueError("Ожидаются публичные артефакты карты из каталога captures.")
    asset_files = {path.relative_to(ROOT).as_posix(): path.read_bytes() for path in assets}
    asset_hash = hashlib.sha256()
    for name, data in sorted(asset_files.items()):
        asset_hash.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
    build_id = f"{revision[:12]}-{asset_hash.hexdigest()[:8]}"
    header = git("show", f"{revision}:deploy/install-vps.sh").replace(b"\r\n", b"\n")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    try:
        with temporary.open("wb") as bundle:
            bundle.write(header.replace(b"@ROADSIGNAL_VERSION@", build_id.encode()).rstrip(b"\n") + b"\n")
            with tarfile.open(fileobj=bundle, mode="w:gz", compresslevel=6) as archive:
                for name in sorted(FILES | modules):
                    add(archive, name, git("show", f"{revision}:{name}"))
                for name, data in asset_files.items():
                    add(archive, name, data)
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    print(output.resolve())


if __name__ == "__main__":
    if len(sys.argv) > 2:
        raise SystemExit("Использование: python deploy/build_vps.py [путь к .run]")
    build(Path(sys.argv[1]) if len(sys.argv) == 2 else ROOT / "captures/roadsignal-vps.run")
