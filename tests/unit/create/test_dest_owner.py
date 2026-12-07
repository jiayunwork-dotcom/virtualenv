from __future__ import annotations

import os
import subprocess
import sys
from argparse import Namespace
from pathlib import Path
from threading import Thread

import pytest

from virtualenv.__main__ import run_with_catch
from virtualenv.activation.activator import Activator
from virtualenv.create.dest_owner import MARKER_FILE_NAME
from virtualenv.run import cli_run, session_via_cli

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="--dest-owner is only supported on Linux")


class _FailingActivator(Activator):
    """An activator whose generation always fails, used to trigger managed run rollbacks."""

    def __init__(self, exception) -> None:
        super().__init__(Namespace(prompt=None))
        self.exception = exception

    def generate(self, creator):  # noqa: ARG002
        raise self.exception


def _managed_args(dest, team, *extra):
    return [str(dest), "--dest-owner", team, "--without-pip", "--no-periodic-update", *extra]


def _marker(dest):
    return Path(dest) / MARKER_FILE_NAME


def _read_marker(dest):
    return _marker(dest).read_bytes().decode("utf-8")  # read bytes so newline sequences are kept as written


def _tree(dest):
    return sorted(os.path.relpath(str(path), str(dest)) for path in Path(dest).rglob("*"))


def test_dest_owner_create_writes_marker(tmp_path, current_fastest):
    dest = tmp_path / "venv"
    session = cli_run(_managed_args(dest, "team-a", "--creator", current_fastest))

    assert _read_marker(dest) == "team-a\n"
    assert session.creator.dest_owner == "team-a"
    # the interpreter of the managed environment works
    process = subprocess.run(
        [str(session.creator.exe), "-c", "import sys; print(sys.prefix)"],
        capture_output=True,
        text=True,
    )
    assert process.returncode == 0, process.stderr
    assert Path(process.stdout.strip()) == session.creator.dest


@pytest.mark.parametrize("team", ["", "has space", "dot.name", "slash/name", "colon:name", "a" * 65, "équipe", "tab\t"])
def test_dest_owner_invalid_team_rejected(tmp_path, team):
    dest = tmp_path / "venv"
    with pytest.raises(ValueError, match="invalid --dest-owner team"):
        cli_run(_managed_args(dest, team))
    assert not dest.exists()


def test_dest_owner_team_is_case_sensitive(tmp_path):
    dest = tmp_path / "venv"
    cli_run(_managed_args(dest, "Team-A"))
    with pytest.raises(ValueError, match="managed by team 'Team-A'"):
        cli_run(_managed_args(dest, "team-a", "--clear"))
    assert _read_marker(dest) == "Team-A\n"


@pytest.mark.parametrize("team", ["a", "A", "0_-z", "x" * 64])
def test_dest_owner_valid_team_names(tmp_path, team):
    dest = tmp_path / "venv"
    cli_run(_managed_args(dest, team))
    assert _read_marker(dest) == f"{team}\n"


def test_dest_owner_requires_existing_parent(tmp_path):
    dest = tmp_path / "missing" / "venv"
    with pytest.raises(ValueError, match="parent folder"):
        cli_run(_managed_args(dest, "team-a"))
    assert not dest.exists()
    assert not dest.parent.exists()


def test_dest_owner_rejects_symlink_destination(tmp_path, link_folder):
    if link_folder is None:
        pytest.skip("filesystem does not support symlinks")
    target = tmp_path / "target"
    target.mkdir()
    dest = tmp_path / "venv"
    link_folder(str(target), str(dest))
    with pytest.raises(ValueError, match="symbolic link"):
        cli_run(_managed_args(dest, "team-a"))
    assert dest.is_symlink()  # the symlink is left as it was
    assert not (target / MARKER_FILE_NAME).exists()


def test_dest_owner_rejects_broken_symlink_destination(tmp_path, link_folder):
    if link_folder is None:
        pytest.skip("filesystem does not support symlinks")
    dest = tmp_path / "venv"
    link_folder(str(tmp_path / "missing"), str(dest))
    with pytest.raises(ValueError, match="symbolic link"):
        cli_run(_managed_args(dest, "team-a"))
    assert dest.is_symlink()


def test_dest_owner_rejects_unmarked_existing_directory(tmp_path):
    dest = tmp_path / "venv"
    dest.mkdir()
    keep = dest / "keep.txt"
    keep.write_text("do not touch", encoding="utf-8")
    with pytest.raises(ValueError, match=r"without a .* marker"):
        cli_run(_managed_args(dest, "team-a"))
    assert keep.read_text(encoding="utf-8") == "do not touch"  # the folder is left as it was
    assert not _marker(dest).exists()


def test_dest_owner_rejects_unmarked_virtualenv(tmp_path, current_fastest):
    dest = tmp_path / "venv"
    cli_run([str(dest), "--without-pip", "--no-periodic-update", "--creator", current_fastest])
    assert not _marker(dest).exists()
    with pytest.raises(ValueError, match=r"without a .* marker"):
        cli_run(_managed_args(dest, "team-a"))
    assert not _marker(dest).exists()


@pytest.mark.parametrize(
    "content",
    ["team-a", "team-a\n\n", "team-a\r\n", "team a\n", "team-a\nextra\n", "team-a team-b\n", "\n", "é\n"],
    ids=["no-newline", "extra-newline", "crlf", "space", "two-lines", "two-teams", "empty", "non-ascii"],
)
def test_dest_owner_rejects_invalid_marker(tmp_path, content):
    dest = tmp_path / "venv"
    dest.mkdir()
    _marker(dest).write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match="invalid"):
        cli_run(_managed_args(dest, "team-a", "--clear"))
    assert _read_marker(dest) == content  # the invalid marker is left as it was


def test_dest_owner_rejects_other_team(tmp_path):
    dest = tmp_path / "venv"
    cli_run(_managed_args(dest, "team-a"))
    with pytest.raises(ValueError, match="managed by team 'team-a', not by 'team-b'"):
        cli_run(_managed_args(dest, "team-b", "--clear"))
    assert _read_marker(dest) == "team-a\n"


def test_dest_owner_same_team_requires_clear(tmp_path):
    dest = tmp_path / "venv"
    cli_run(_managed_args(dest, "team-a"))
    with pytest.raises(ValueError, match="pass --clear to rebuild"):
        cli_run(_managed_args(dest, "team-a"))
    assert _read_marker(dest) == "team-a\n"


def test_dest_owner_rebuild_same_team_with_clear(tmp_path, current_fastest):
    dest = tmp_path / "venv"
    first = cli_run(_managed_args(dest, "team-a", "--creator", current_fastest))
    stale = dest / "stale.txt"
    stale.write_text("from the previous build", encoding="utf-8")

    second = cli_run(_managed_args(dest, "team-a", "--creator", current_fastest, "--clear"))

    assert _read_marker(dest) == "team-a\n"
    assert not stale.exists()  # the rebuild cleared the previous content
    assert second.creator.dest == first.creator.dest
    process = subprocess.run([str(second.creator.exe), "-c", "print(1)"], capture_output=True, text=True)
    assert process.returncode == 0, process.stderr


def test_dest_owner_create_failure_leaves_no_destination(tmp_path):
    dest = tmp_path / "venv"
    boom = RuntimeError("boom")
    session = session_via_cli(_managed_args(dest, "team-a"))
    session.activators.append(_FailingActivator(boom))

    with pytest.raises(RuntimeError, match="boom") as context:
        session.run()
    assert context.value is boom  # the original exception is preserved
    assert not dest.exists()

    cli_run(_managed_args(dest, "team-a"))  # the path can be retried
    assert _read_marker(dest) == "team-a\n"


def test_dest_owner_rebuild_failure_restores_previous_state(tmp_path, link_file):
    dest = tmp_path / "venv"
    cli_run(_managed_args(dest, "team-a"))
    # plant custom content, including a symlink, that must survive a failed rebuild
    custom = dest / "custom" / "sub"
    custom.mkdir(parents=True)
    (custom / "file.txt").write_text("keep me", encoding="utf-8")
    link = dest / "custom" / "link"
    if link_file is not None:
        link_file("sub/file.txt", str(link))
    before = _tree(dest)

    boom = RuntimeError("boom")
    session = session_via_cli(_managed_args(dest, "team-a", "--clear"))
    session.activators.append(_FailingActivator(boom))
    with pytest.raises(RuntimeError, match="boom") as context:
        session.run()

    assert context.value is boom
    assert _tree(dest) == before  # files, links and the marker are restored as they were
    assert (custom / "file.txt").read_text(encoding="utf-8") == "keep me"
    if link_file is not None:
        assert link.is_symlink()
        assert os.readlink(str(link)) == "sub/file.txt"
    assert _read_marker(dest) == "team-a\n"
    assert not list(tmp_path.glob("*.virtualenv-backup-*"))  # no backup is left behind

    cli_run(_managed_args(dest, "team-a", "--clear"))  # the path can be retried
    assert _read_marker(dest) == "team-a\n"
    assert not custom.exists()  # the successful rebuild cleared the old content


def test_dest_owner_session_judges_ownership_at_run_time(tmp_path):
    dest = tmp_path / "venv"
    session = session_via_cli(_managed_args(dest, "team-a"))
    # another job claims the destination after our session was prepared
    cli_run(_managed_args(dest, "team-b"))
    with pytest.raises(ValueError, match="managed by team 'team-b', not by 'team-a'"):
        session.run()
    assert _read_marker(dest) == "team-b\n"


def test_dest_owner_session_prepared_session_does_not_claim(tmp_path):
    dest = tmp_path / "venv"
    session = session_via_cli(_managed_args(dest, "team-a"))
    assert not dest.exists()  # preparing the session does not claim the destination
    # another job of the same team gets there first; our prepared session then refuses to overwrite it
    cli_run(_managed_args(dest, "team-a"))
    with pytest.raises(ValueError, match="pass --clear to rebuild"):
        session.run()


def test_dest_owner_unmarked_directory_without_flag_created_as_usual(tmp_path, current_fastest):
    dest = tmp_path / "venv"
    dest.mkdir()
    (dest / "keep.txt").write_text("unmanaged content", encoding="utf-8")
    session = cli_run([str(dest), "--without-pip", "--no-periodic-update", "--creator", current_fastest])
    assert session.creator.dest_owner is None
    assert not _marker(dest).exists()
    assert (dest / "keep.txt").exists()  # without --clear existing content stays


@pytest.mark.parametrize("clear", [True, False], ids=["clear", "no-clear"])
def test_dest_owner_unmanaged_run_on_marked_directory_rejected(tmp_path, clear):
    dest = tmp_path / "venv"
    cli_run(_managed_args(dest, "team-a"))
    args = [str(dest), "--without-pip", "--no-periodic-update"] + (["--clear"] if clear else [])
    with pytest.raises(ValueError, match="managed by team 'team-a'"):
        cli_run(args)
    assert _read_marker(dest) == "team-a\n"  # the managed environment is left untouched
    assert (dest / "bin" / "activate_this.py").exists()


def test_dest_owner_unmanaged_run_on_invalid_marker_rejected(tmp_path):
    dest = tmp_path / "venv"
    dest.mkdir()
    _marker(dest).write_text("not a team\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid"):
        cli_run([str(dest), "--without-pip", "--no-periodic-update", "--clear"])
    assert _read_marker(dest) == "not a team\n"


def test_dest_owner_same_real_path_via_different_spellings(tmp_path, link_folder):
    if link_folder is None:
        pytest.skip("filesystem does not support symlinks")
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    link_folder(str(real), str(alias))

    # create through the symlinked parent, rebuild through the direct path: it is the same managed destination
    cli_run(_managed_args(alias / "venv", "team-a"))
    assert _read_marker(real / "venv") == "team-a\n"
    cli_run(_managed_args(real / "venv", "team-a", "--clear"))
    assert _read_marker(real / "venv") == "team-a\n"
    # and a foreign team is rejected no matter which spelling it uses
    with pytest.raises(ValueError, match="managed by team 'team-a'"):
        cli_run(_managed_args(alias / "venv", "team-b", "--clear"))
    assert _read_marker(real / "venv") == "team-a\n"


def test_dest_owner_concurrent_same_team_rebuilds(tmp_path, current_fastest):
    dest = tmp_path / "venv"
    cli_run(_managed_args(dest, "team-a", "--creator", current_fastest))

    outcomes = []

    def rebuild(team):
        try:
            cli_run(_managed_args(dest, team, "--creator", current_fastest, "--clear"))
        except ValueError as exception:
            outcomes.append((team, f"ValueError: {exception}"))
        except BaseException as exception:  # noqa: BLE001
            outcomes.append((team, f"UNEXPECTED {exception!r}"))
        else:
            outcomes.append((team, "ok"))

    threads = [Thread(target=rebuild, args=("team-a",)) for _ in range(3)]
    threads += [Thread(target=rebuild, args=("team-b",)) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # equivalent to some sequential execution: the same-team rebuilds all succeed, the foreign ones all fail
    assert len(outcomes) == 6
    by_team = {team: sorted(o for t, o in outcomes if t == team) for team in ("team-a", "team-b")}
    assert by_team["team-a"] == ["ok"] * 3
    assert len(by_team["team-b"]) == 3
    assert all(outcome.startswith("ValueError") for outcome in by_team["team-b"])
    assert _read_marker(dest) == "team-a\n"
    assert (dest / "bin" / "python").exists() or (dest / "bin" / "python3").exists()


def test_dest_owner_concurrent_unmanaged_creates(tmp_path, current_fastest):
    dest = tmp_path / "venv"
    errors = []

    def create():
        try:
            cli_run([str(dest), "--without-pip", "--no-periodic-update", "--creator", current_fastest])
        except Exception as exception:  # noqa: BLE001
            errors.append(repr(exception))

    threads = [Thread(target=create) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert not _marker(dest).exists()


def test_dest_owner_cli_exits_non_zero_and_keeps_destination(tmp_path, capsys):
    dest = tmp_path / "venv"
    cli_run(_managed_args(dest, "team-a"))
    with pytest.raises(SystemExit) as context:
        run_with_catch(args=_managed_args(dest, "team-b", "--clear"))
    assert context.value.code != 0
    out, _ = capsys.readouterr()
    assert "ValueError" in out
    assert _read_marker(dest) == "team-a\n"


@pytest.mark.slow
def test_dest_owner_seeded_environment_is_usable(tmp_path, current_fastest):
    dest = tmp_path / "venv"
    session = cli_run(
        [
            str(dest),
            "--dest-owner",
            "team-a",
            "--creator",
            current_fastest,
            "--seeder",
            "app-data",
            "--no-periodic-update",
            "--no-download",
        ],
    )
    assert _read_marker(dest) == "team-a\n"
    # the interpreter and the seeded pip command both run from the managed destination
    for cmd in ([str(session.creator.exe), "--version"], [str(session.creator.script("pip")), "--version"]):
        process = subprocess.run(cmd, capture_output=True, text=True)
        assert process.returncode == 0, process.stderr
