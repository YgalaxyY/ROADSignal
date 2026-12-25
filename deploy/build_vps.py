"""Build a single-file Ubuntu installer with sources or a compiled runtime."""

import argparse
import hashlib
import io
import subprocess
import tarfile
import tomllib
from pathlib import Path, PurePosixPath


ROOT = Path(__file__).resolve().parents[1]
PROFILE = "traffic_parser/yandex-live.krasnodar.toml"
MODULES = {"traffic_bot", "traffic_parser", "experiments/traffic_canvas"}
RUNTIME_NAME = "roadsignal_runtime.cpython-312-x86_64-linux-gnu.so"
SERVICE = "deploy/roadsignal.service"
FILES = {
    "README.md", "OPERATIONS.md", "requirements.txt", "requirements-parser.txt", PROFILE,
    SERVICE, "deploy/roadsignal.env.example",
}


def git(*args):
    return subprocess.check_output(("git", *args), cwd=ROOT)


def add(archive, name, data):
    info = tarfile.TarInfo(name)
    info.mode = 0o644
    info.size = len(data)
    archive.addfile(info, io.BytesIO(data))


def compiled_service(service):
    replacements = (
        (b'-m deploy.prepare_live', b'-c "from roadsignal_runtime import prepare; raise SystemExit(prepare())"'),
        (b'-m traffic_bot --channel', b'-c "from roadsignal_runtime import run; raise SystemExit(run())" --channel'),
    )
    for source, target in replacements:
        if service.count(source) != 1:
            raise ValueError(f"В штатной службе не найдена однозначная команда {source.decode()}.")
        service = service.replace(source, target)
    return service


def build(output, *, compiled_runtime=None):
    revision = git("rev-parse", "HEAD").decode().strip()
    tracked = git("ls-tree", "-r", "--name-only", "-z", revision).decode().split("\0")
    modules = {name for name in tracked if PurePosixPath(name).parent.as_posix() in MODULES
               and name.endswith(".py") and not PurePosixPath(name).name.startswith("test_")}
    if not FILES <= set(tracked):
        raise ValueError("Сначала сохраните файлы поставки в коммите.")
    bundle_files = FILES | modules | {"deploy/prepare_live.py", "deploy/VPS.md"}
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
    overrides = {}
    if compiled_runtime is not None:
        runtime = compiled_runtime.read_bytes()
        if (compiled_runtime.name != RUNTIME_NAME or runtime[:6] != b"\x7fELF\x02\x01"
                or runtime[16:20] != b"\x03\x00\x3e\x00"):
            raise ValueError(f"Ожидается Linux x86_64 ELF для CPython 3.12: {RUNTIME_NAME}")
        bundle_files = FILES - {"README.md", SERVICE}
        overrides[RUNTIME_NAME] = runtime
        overrides[SERVICE] = compiled_service(git("show", f"{revision}:{SERVICE}"))
        build_id += f"-binary-{hashlib.sha256(runtime).hexdigest()[:12]}"

    header = git("show", f"{revision}:deploy/install-vps.sh").replace(b"\r\n", b"\n")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    try:
        with temporary.open("wb") as bundle:
            bundle.write(header.replace(b"@ROADSIGNAL_VERSION@", build_id.encode()).rstrip(b"\n") + b"\n")
            with tarfile.open(fileobj=bundle, mode="w:gz", compresslevel=6) as archive:
                for name in sorted(bundle_files):
                    add(archive, name, git("show", f"{revision}:{name}"))
                for name, data in sorted((asset_files | overrides).items()):
                    add(archive, name, data)
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    print(output.resolve())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, nargs="?")
    parser.add_argument("--compiled-runtime", type=Path, metavar="SO")
    args = parser.parse_args()
    name = "roadsignal-vps-binary.run" if args.compiled_runtime else "roadsignal-vps.run"
    build(args.output or ROOT / "captures" / name, compiled_runtime=args.compiled_runtime)
