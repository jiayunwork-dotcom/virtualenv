from __future__ import annotations

import json
import os
import subprocess
import sys
from ast import literal_eval
from textwrap import dedent

import pytest

from virtualenv.activation import PythonActivator
from virtualenv.create.dest_owner import MARKER_FILE_NAME
from virtualenv.info import IS_WIN
from virtualenv.run import cli_run


def _python_tester_class(raise_on_non_source_class):
    class Python(raise_on_non_source_class):
        def __init__(self, session) -> None:
            super().__init__(
                PythonActivator,
                session,
                sys.executable,
                activate_script="activate_this.py",
                extension="py",
                non_source_fail_message="You must use import runpy; runpy.run_path(this_file)",
            )
            self.unix_line_ending = not IS_WIN

        def env(self, tmp_path):
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            for key in ("VIRTUAL_ENV", "PYTHONPATH"):
                env.pop(str(key), None)
            env["PATH"] = os.pathsep.join([str(tmp_path), str(tmp_path / "other")])
            return env

        @staticmethod
        def _get_test_lines(activate_script):
            raw = f"""
            import os
            import sys
            import platform
            import runpy

            def print_r(value):
                print(repr(value))

            print_r(os.environ.get("VIRTUAL_ENV"))
            print_r(os.environ.get("VIRTUAL_ENV_PROMPT"))
            print_r(os.environ.get("PATH").split(os.pathsep))
            print_r(sys.path)

            file_at = {str(activate_script)!r}
            # CPython 2 requires non-ascii path open to be unicode
            runpy.run_path(file_at)
            print_r(os.environ.get("VIRTUAL_ENV"))
            print_r(os.environ.get("VIRTUAL_ENV_PROMPT"))
            print_r(os.environ.get("PATH").split(os.pathsep))
            print_r(sys.path)

            import pydoc_test
            print_r(pydoc_test.__file__)
            """
            return dedent(raw).splitlines()

        def assert_output(self, out, raw, tmp_path):  # noqa: ARG002
            out = [literal_eval(i) for i in out]
            assert out[0] is None  # start with VIRTUAL_ENV None
            assert out[1] is None  # likewise for VIRTUAL_ENV_PROMPT

            prev_path = out[2]
            prev_sys_path = out[3]
            assert out[4] == str(self._creator.dest)  # VIRTUAL_ENV now points to the virtual env folder

            assert out[5] == str(self._creator.env_name)  # VIRTUAL_ENV_PROMPT now has the env name

            new_path = out[6]  # PATH now starts with bin path of current
            assert ([str(self._creator.bin_dir), *prev_path]) == new_path

            # sys path contains the site package at its start
            new_sys_path = out[7]

            new_lib_paths = {str(i) for i in self._creator.libs}
            assert prev_sys_path == new_sys_path[len(new_lib_paths) :]
            assert new_lib_paths == set(new_sys_path[: len(new_lib_paths)])

            # manage to import from activate site package
            dest = self.norm_path(self._creator.purelib / "pydoc_test.py")
            found = self.norm_path(out[8])
            assert found.startswith(dest)

        def non_source_activate(self, activate_script):
            act = str(activate_script)
            return [*self._invoke_script, "-c", f"exec(open({act!r}).read())"]

    return Python


def test_python(raise_on_non_source_class, activation_tester):
    activation_tester(_python_tester_class(raise_on_non_source_class))


@pytest.fixture(scope="session")
def activation_python_managed(tmp_path_factory, special_char_name, current_fastest):
    """A team-managed environment (via --dest-owner) to activate through the repository activation fixtures."""
    dest = os.path.join(str(tmp_path_factory.mktemp("activation-managed-env")), special_char_name)
    cmd = [
        "--without-pip",
        dest,
        "--creator",
        current_fastest,
        "-vv",
        "--no-periodic-update",
        "--dest-owner",
        "team-x",
    ]
    session = cli_run(cmd)
    pydoc_test = session.creator.purelib / "pydoc_test.py"
    pydoc_test.write_text('"""This is pydoc_test.py"""', encoding="utf-8")
    return session


@pytest.mark.skipif(sys.platform != "linux", reason="--dest-owner is only supported on Linux")
def test_python_managed(raise_on_non_source_class, activation_python_managed, monkeypatch, tmp_path, is_inside_ci):
    # the generated script records the owning team, and activation works while the marker matches
    script = (activation_python_managed.creator.bin_dir / "activate_this.py").read_text(encoding="utf-8")
    assert "_expected_owner = 'team-x'" in script

    tester = _python_tester_class(raise_on_non_source_class)(activation_python_managed)
    if not tester.of_class.supports(activation_python_managed.creator.interpreter):
        pytest.skip(f"{tester.of_class.__name__} not supported")
    version = tester.get_version(raise_on_fail=is_inside_ci)
    if not isinstance(version, str):
        pytest.skip(reason=str(version))
    tester(monkeypatch, tmp_path)


def _run_activate_this(activate_script):
    probe = f"""
    import json
    import os
    import runpy
    import sys

    before_env = dict(os.environ)
    before_path = list(sys.path)
    try:
        runpy.run_path({str(activate_script)!r})
    except RuntimeError as exc:
        outcome = "runtime-error"
        detail = str(exc)
    else:
        outcome = "activated"
        detail = os.environ.get("VIRTUAL_ENV")
    print(json.dumps({{
        "outcome": outcome,
        "detail": detail,
        "env_same": os.environ == before_env,
        "path_same": sys.path == before_path,
    }}))
    """
    process = subprocess.run(
        [sys.executable, "-I", "-c", dedent(probe)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert process.returncode == 0, process.stderr
    return json.loads(process.stdout.strip())


@pytest.mark.skipif(sys.platform != "linux", reason="--dest-owner is only supported on Linux")
@pytest.mark.parametrize("tamper", ["missing", "invalid", "non-utf8", "other-team"])
def test_python_activate_this_checks_owner_marker(tmp_path, current_fastest, tamper):
    dest = tmp_path / "venv"
    args = [str(dest), "--without-pip", "--no-periodic-update", "--creator", current_fastest, "--dest-owner", "team-a"]
    cli_run(args)
    marker = dest / MARKER_FILE_NAME
    if tamper == "missing":
        marker.unlink()
    elif tamper == "invalid":
        marker.write_text("not a team\n", encoding="utf-8")
    elif tamper == "non-utf8":
        marker.write_bytes(b"\xff\xfe\n")
    else:
        marker.write_text("team-b\n", encoding="utf-8")

    result = _run_activate_this(dest / "bin" / "activate_this.py")

    assert result["outcome"] == "runtime-error", result
    assert "team-a" in result["detail"]
    # the process environment and the Python search path are left untouched
    assert result["env_same"] is True, result
    assert result["path_same"] is True, result


@pytest.mark.skipif(sys.platform != "linux", reason="--dest-owner is only supported on Linux")
def test_python_activate_this_managed_marker_matches(tmp_path, current_fastest):
    dest = tmp_path / "venv"
    args = [str(dest), "--without-pip", "--no-periodic-update", "--creator", current_fastest, "--dest-owner", "team-a"]
    cli_run(args)
    result = _run_activate_this(dest / "bin" / "activate_this.py")
    assert result["outcome"] == "activated", result
    assert result["detail"] == str(dest)
    assert result["env_same"] is False  # activation did change the process environment


def test_python_activate_this_unmanaged_has_no_owner_check(tmp_path, current_fastest):
    dest = tmp_path / "venv"
    cli_run([str(dest), "--without-pip", "--no-periodic-update", "--creator", current_fastest])
    script = (dest / "bin" / "activate_this.py").read_text(encoding="utf-8")
    assert "_expected_owner = None" in script  # plain environments carry no owner check
    result = _run_activate_this(dest / "bin" / "activate_this.py")
    assert result["outcome"] == "activated", result
    assert result["detail"] == str(dest)
