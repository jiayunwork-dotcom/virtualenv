from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from hashlib import sha256
from pathlib import Path
from stat import S_IWGRP, S_IWOTH, S_IWUSR

import pytest

from virtualenv.app_data import AppDataDiskFolder
from virtualenv.discovery.py_info import PythonInfo
from virtualenv.run import cli_run, session_via_cli
from virtualenv.seed.wheels.embed import BUNDLE_FOLDER, BUNDLE_SUPPORT
from virtualenv.seed.wheels.util import Wheel

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="stable seed links are only supported on Linux")

_WRITE_BITS = S_IWUSR | S_IWGRP | S_IWOTH


def _stable_args(dest, app_data, *extra):
    current = PythonInfo.current_system()
    bundle_ver = BUNDLE_SUPPORT[current.version_release_str]
    args = [
        str(dest),
        "--app-data",
        str(app_data),
        "--stable-seed-links",
        "--seeder",
        "app-data",
        "--no-periodic-update",
        "--no-download",
        "--extra-search-dir",
        str(BUNDLE_FOLDER),
        "--pip",
        bundle_ver["pip"].split("-")[1],
        "--setuptools",
        bundle_ver["setuptools"].split("-")[1],
    ]
    if current.version_release_str == "3.8":
        args += ["--wheel", bundle_ver["wheel"].split("-")[1]]
    return [*args, *extra]


def _wheel_digest(path):
    hasher = sha256()
    with Path(path).open("rb") as file_handler:
        for chunk in iter(lambda: file_handler.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _seed_entries_are_symlinks(creator):
    """Every seed package entry delivered into site-packages must be a symlink."""
    skip = {"_virtualenv.py", "_virtualenv.pth", "__pycache__"}
    for entry in creator.purelib.iterdir():
        if entry.name in skip:
            continue
        assert entry.is_symlink(), f"{entry.name} was not symlinked into site-packages"
        assert entry.resolve().exists(), f"dangling symlink {entry}"


@pytest.mark.slow
def test_stable_seed_links_creates_symlinks_and_manifest(tmp_path, current_fastest):
    app_data, dest = tmp_path / "app-data", tmp_path / "venv"
    result = cli_run([*_stable_args(dest, app_data, "--creator", current_fastest)])

    _seed_entries_are_symlinks(result.creator)

    origin_file = dest / "seed-origin.json"
    origin = json.loads(origin_file.read_text(encoding="utf-8"))
    current = PythonInfo.current_system()
    expected = {}
    for name, wheel_name in BUNDLE_SUPPORT[current.version_release_str].items():
        expected[name] = _wheel_digest(BUNDLE_FOLDER / wheel_name)
        target = (result.creator.purelib / name).resolve()
        assert target.parent.parent.name == "0"  # first generation before any reset
        assert target.parent.name == expected[name]
    assert origin == expected

    process = subprocess.run(  # generated console commands still run
        [str(result.creator.script("pip")), "--version", "--disable-pip-version-check"],
        capture_output=True,
        text=True,
    )
    assert process.returncode == 0, process.stderr


@pytest.mark.slow
def test_seed_origin_maps_to_selected_wheel_digest(tmp_path, current_fastest):
    app_data, dest = tmp_path / "app-data", tmp_path / "venv"
    cli_run([*_stable_args(dest, app_data, "--creator", current_fastest, "--no-setuptools")])
    origin = json.loads((dest / "seed-origin.json").read_text(encoding="utf-8"))
    current = PythonInfo.current_system()
    wheel = Wheel(BUNDLE_FOLDER / BUNDLE_SUPPORT[current.version_release_str]["pip"])
    assert origin == {"pip": wheel.digest}  # selection still follows the existing package options


@pytest.mark.slow
def test_stable_seed_links_survives_app_data_reset(tmp_path, current_fastest):
    app_data = tmp_path / "app-data"
    first = tmp_path / "first"
    result = cli_run([*_stable_args(first, app_data, "--creator", current_fastest)])
    old_pip_target = (result.creator.purelib / "pip").resolve()
    assert old_pip_target.exists()

    # reset the cache while creating an unrelated environment
    other = tmp_path / "other"
    cli_run(
        [
            str(other),
            "--app-data",
            str(app_data),
            "--reset-app-data",
            "--no-seed",
            "--no-periodic-update",
            "--creator",
            current_fastest,
        ],
    )
    # the already delivered environment is untouched and still functional
    assert (result.creator.purelib / "pip").resolve() == old_pip_target
    assert old_pip_target.exists()
    process = subprocess.run(
        [str(result.creator.script("pip")), "--version", "--disable-pip-version-check"],
        capture_output=True,
        text=True,
    )
    assert process.returncode == 0, process.stderr

    # a new environment must not reuse the pre-reset targets, even with identical wheel bytes
    second = tmp_path / "second"
    second_result = cli_run([*_stable_args(second, app_data, "--creator", current_fastest)])
    new_pip_target = (second_result.creator.purelib / "pip").resolve()
    assert new_pip_target != old_pip_target
    assert new_pip_target.exists()
    assert new_pip_target.parts[new_pip_target.parts.index("stable-seed") + 1] == "1"
    assert old_pip_target.parts[old_pip_target.parts.index("stable-seed") + 1] == "0"


@pytest.mark.slow
def test_stable_seed_links_session_prepared_before_reset(tmp_path, current_fastest):
    app_data = tmp_path / "app-data"
    first = tmp_path / "first"
    first_session = session_via_cli([*_stable_args(first, app_data, "--creator", current_fastest)])
    with first_session:
        first_session.run()
    old_target = (first_session.creator.purelib / "pip").resolve()

    # prepare the new session while the cache is still on the old generation ...
    second = tmp_path / "second"
    prepared = session_via_cli([*_stable_args(second, app_data, "--creator", current_fastest)])
    assert prepared.seeder.app_data.stable_seed_epoch == 0

    # ... reset the cache before the prepared session runs
    AppDataDiskFolder(str(app_data)).reset()
    assert prepared.seeder.app_data.stable_seed_epoch == 1

    with prepared:
        prepared.run()
    new_target = (prepared.creator.purelib / "pip").resolve()
    assert new_target != old_target
    assert old_target.exists()
    assert new_target.exists()


@pytest.mark.slow
def test_stable_seed_links_isolates_same_name_different_digest_wheels(tmp_path, current_fastest):
    app_data = tmp_path / "app-data"
    wheel_source = tmp_path / "wheels"
    current = PythonInfo.current_system()
    pip_wheel = BUNDLE_FOLDER / BUNDLE_SUPPORT[current.version_release_str]["pip"]
    old_version = pip_wheel.name.split("-")[1]
    new_version = "99.0.0"
    old_info = f"pip-{old_version}.dist-info"
    new_info = f"pip-{new_version}.dist-info"

    def build_variant(folder, trailer):
        folder.mkdir(parents=True, exist_ok=True)
        out = folder / f"pip-{new_version}-py3-none-any.whl"  # same final filename in every folder
        with zipfile.ZipFile(str(pip_wheel)) as zin, zipfile.ZipFile(str(out), "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                name = item.filename.replace(old_info, new_info)
                data = zin.read(item.filename)
                if name.endswith("METADATA"):
                    data = data.replace(f"Version: {old_version}".encode(), f"Version: {new_version}".encode())
                if name.endswith("RECORD"):
                    data = data.replace(old_info.encode(), new_info.encode()) + trailer
                zout.writestr(name, data)
        return out

    wheel_a = build_variant(wheel_source / "a", b"")
    wheel_b = build_variant(wheel_source / "b", b"\n")
    assert wheel_a.name == wheel_b.name  # identical filenames, different bytes
    digest_a, digest_b = _wheel_digest(wheel_a), _wheel_digest(wheel_b)
    assert digest_a != digest_b

    env_a = cli_run(
        [
            str(tmp_path / "env-a"),
            "--app-data",
            str(app_data),
            "--stable-seed-links",
            "--no-periodic-update",
            "--no-download",
            "--no-setuptools",
            "--extra-search-dir",
            str(wheel_a.parent),
            "--creator",
            current_fastest,
        ],
    )
    env_b = cli_run(
        [
            str(tmp_path / "env-b"),
            "--app-data",
            str(app_data),
            "--stable-seed-links",
            "--no-periodic-update",
            "--no-download",
            "--no-setuptools",
            "--extra-search-dir",
            str(wheel_b.parent),
            "--creator",
            current_fastest,
        ],
    )

    target_a = (env_a.creator.purelib / "pip").resolve()
    target_b = (env_b.creator.purelib / "pip").resolve()
    assert target_a.parent.name == digest_a
    assert target_b.parent.name == digest_b
    assert target_a != target_b
    origin_a = json.loads((tmp_path / "env-a" / "seed-origin.json").read_text(encoding="utf-8"))
    origin_b = json.loads((tmp_path / "env-b" / "seed-origin.json").read_text(encoding="utf-8"))
    assert origin_a == {"pip": digest_a}
    assert origin_b == {"pip": digest_b}


@pytest.mark.slow
def test_stable_seed_links_works_after_wheel_removed(tmp_path, current_fastest):
    wheel_folder = tmp_path / "wheels"
    wheel_folder.mkdir()
    current = PythonInfo.current_system()
    for name in BUNDLE_SUPPORT[current.version_release_str].values():
        (wheel_folder / name).write_bytes((BUNDLE_FOLDER / name).read_bytes())

    app_data, dest = tmp_path / "app-data", tmp_path / "venv"
    result = cli_run(
        [
            str(dest),
            "--app-data",
            str(app_data),
            "--stable-seed-links",
            "--no-periodic-update",
            "--no-download",
            "--extra-search-dir",
            str(wheel_folder),
            "--creator",
            current_fastest,
        ],
    )
    shutil.rmtree(wheel_folder)
    # the environment keeps importing and running from its stable link targets
    for statement in ("import pip", "import setuptools"):
        process = subprocess.run(
            [str(result.creator.exe), "-c", statement],
            capture_output=True,
            text=True,
        )
        assert process.returncode == 0, process.stderr
    pip_cmd = subprocess.run(
        [str(result.creator.script("pip")), "--version", "--disable-pip-version-check"],
        capture_output=True,
        text=True,
    )
    assert pip_cmd.returncode == 0, pip_cmd.stderr


@pytest.mark.parametrize(
    "extra",
    [
        ["--no-seed"],
        ["--no-pip", "--no-setuptools"],
        ["--seeder", "pip"],
    ],
)
def test_stable_seed_links_rejects_unsupported(tmp_path, extra):
    args = [
        str(tmp_path / "venv"),
        "--app-data",
        str(tmp_path / "app-data"),
        "--stable-seed-links",
        *extra,
    ]
    with pytest.raises(ValueError, match="--stable-seed-links cannot be used"):
        session_via_cli(args)
    assert not (tmp_path / "venv").exists()


def test_stable_seed_links_rejects_read_only_cache(tmp_path, current_fastest):
    app_data = tmp_path / "app-data"
    cli_run(
        [
            str(tmp_path / "populated"),
            "--app-data",
            str(app_data),
            "--no-periodic-update",
            "--creator",
            current_fastest,
        ],
    )

    def flip(write_bits):
        for root, _, files in os.walk(str(app_data)):
            mode = os.stat(root).st_mode
            os.chmod(root, mode & ~write_bits if write_bits else mode | _WRITE_BITS)
            for file in files:
                path = os.path.join(root, file)
                file_mode = os.stat(path).st_mode
                os.chmod(path, file_mode & ~write_bits if write_bits else file_mode | _WRITE_BITS)

    flip(_WRITE_BITS)
    try:
        with pytest.raises(ValueError, match="persistent, writable"):
            session_via_cli(
                [
                    str(tmp_path / "venv"),
                    "--app-data",
                    str(app_data),
                    "--stable-seed-links",
                    "--read-only-app-data",
                    "--no-periodic-update",
                ],
            )
    finally:
        flip(0)
    assert not (tmp_path / "venv").exists()


@pytest.mark.slow
def test_without_flag_behavior_unchanged(tmp_path, current_fastest):
    app_data, dest = tmp_path / "app-data", tmp_path / "venv"
    result = cli_run(
        [
            str(dest),
            "--app-data",
            str(app_data),
            "--no-periodic-update",
            "--no-download",
            "--extra-search-dir",
            str(BUNDLE_FOLDER),
            "--creator",
            current_fastest,
        ],
    )
    # copy-based install leaves real directories and writes no manifest
    assert (result.creator.purelib / "pip").is_dir()
    assert not (result.creator.purelib / "pip").is_symlink()
    assert not (dest / "seed-origin.json").exists()
    assert not (app_data / "stable-seed").exists()
