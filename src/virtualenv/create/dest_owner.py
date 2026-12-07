"""
Team-owned managed destinations (``--dest-owner``) for Linux build fleets.

When several build jobs share one machine they may accidentally point at the same virtualenv directory: a later
job recreating the environment with ``--clear`` would wipe the environment another job is still using. Passing
``--dest-owner TEAM`` makes virtualenv manage the destination on behalf of a team:

- the destination is created only when it does not exist yet, and a ``.virtualenv-owner`` marker file recording
  the team is written into it on success,
- an already managed destination can only be rebuilt by the same team explicitly passing ``--clear``,
- anything else (an unmarked destination, a foreign or invalid marker, a missing parent folder, a symlinked
  destination, or an invalid team name) is rejected with a :exc:`ValueError` before anything on disk is touched.

All runs targeting the same real destination path - managed or not - are serialized across threads and processes,
so concurrent runs behave as if they had been executed one after another.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import gettempdir
from uuid import uuid4

from virtualenv.util.lock import ReentrantFileLock
from virtualenv.util.path import safe_delete

LOGGER = logging.getLogger(__name__)

#: name of the marker file recording the owning team inside a managed destination
MARKER_FILE_NAME = ".virtualenv-owner"

#: a team name is 1-64 characters of letters, digits, underscore or dash; matching is case sensitive
OWNER_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")


def ensure_dest_owner_supported():
    """Managed destinations are only supported on Linux."""
    if sys.platform != "linux":
        msg = "--dest-owner managed destinations are only supported on Linux"
        raise ValueError(msg)


def validate_dest_owner(team):
    """Ensure *team* is a valid destination owner name; raise :exc:`ValueError` otherwise."""
    if not isinstance(team, str) or OWNER_PATTERN.fullmatch(team) is None:
        msg = f"invalid --dest-owner team {team!r}: must match [A-Za-z0-9_-]{{1,64}} (case sensitive)"
        raise ValueError(msg)


def read_dest_owner(dest):
    """
    Return the team owning *dest*, or ``None`` when the destination carries no marker.

    :raise ValueError: when the marker exists but does not hold exactly one valid team line
    """
    marker = Path(dest) / MARKER_FILE_NAME
    try:
        raw = marker.read_bytes().decode("utf-8")  # read bytes so newline sequences are not normalized away
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exception:
        msg = f"the {MARKER_FILE_NAME} marker of {dest} cannot be read: {exception}"
        raise ValueError(msg) from exception
    if not raw.endswith("\n") or OWNER_PATTERN.fullmatch(raw[:-1]) is None:
        msg = f"the {MARKER_FILE_NAME} marker of {dest} is invalid: {raw!r}"
        raise ValueError(msg)
    return raw[:-1]


def write_dest_owner(dest, team):
    """Record *team* as the owner of *dest*: one line holding the team name, newline terminated."""
    (Path(dest) / MARKER_FILE_NAME).write_bytes(f"{team}\n".encode())


def _lock_folder():
    getuid = getattr(os, "getuid", None)  # Windows has no getuid, but its temp folder is already per user
    user = str(getuid()) if getuid is not None else "shared"
    return Path(gettempdir()) / f"virtualenv-{user}" / "dest"


@contextmanager
def locked_dest(dest):
    """Serialize all runs targeting the same real destination path, across threads and processes."""
    key = sha256(os.path.realpath(str(dest)).encode("utf-8")).hexdigest()
    # a fresh, unshared lock per use: serialization happens via the underlying file lock, so concurrent
    # runs on the same real path behave as if executed one after another (same pattern as the seeder)
    with ReentrantFileLock(str(_lock_folder())).non_reentrant_lock_for_key(key):
        yield


def _validate_managed_dest(creator):
    """Check the managed destination rules right before creation starts; raise :exc:`ValueError` on violation."""
    dest, team = creator.dest, creator.dest_owner
    if not dest.parent.is_dir():
        msg = f"--dest-owner requires the parent folder of the destination to exist, but {dest.parent} does not"
        raise ValueError(msg)
    if dest.is_symlink():
        msg = f"--dest-owner requires the destination {dest} to not be a symbolic link"
        raise ValueError(msg)
    if not dest.exists():
        return  # a fresh managed environment may be created here
    owner = read_dest_owner(dest)
    if owner is None:
        msg = (
            f"the destination {dest} already exists without a {MARKER_FILE_NAME} marker; "
            f"refusing to adopt an unmanaged folder for team {team!r}"
        )
        raise ValueError(msg)
    if owner != team:
        msg = f"the destination {dest} is managed by team {owner!r}, not by {team!r}"
        raise ValueError(msg)
    if not creator.clear:
        msg = f"the destination {dest} is already managed by team {team!r}; pass --clear to rebuild it"
        raise ValueError(msg)


def _validate_unmanaged_dest(creator):
    """A run without ``--dest-owner`` may use unmarked destinations only; managed ones are left to their team."""
    owner = read_dest_owner(creator.dest)  # raises ValueError on an invalid marker
    if owner is not None:
        msg = (
            f"the destination {creator.dest} is managed by team {owner!r}; "
            f"pass --dest-owner {owner} --clear to rebuild it"
        )
        raise ValueError(msg)


@contextmanager
def session_destination(creator):
    """
    Guard the creation of ``creator.dest`` for a session run.

    Every run - managed or not - is serialized per real destination path, and a destination already managed by a
    team is left to that team (a run without ``--dest-owner`` may only use unmarked destinations). A managed run
    additionally validates the ownership right before creation starts, rolls back on failure (a failed first
    creation leaves no destination behind, a failed rebuild restores the previous files, links and marker), and
    records the owning team on success.
    """
    with locked_dest(creator.dest):
        team = creator.dest_owner
        if team is None:
            _validate_unmanaged_dest(creator)
            yield
            return
        _validate_managed_dest(creator)
        dest = creator.dest
        backup = None
        if dest.exists():  # managed rebuild: move the current environment aside to restore it on failure
            backup = dest.parent / f".{dest.name}.virtualenv-backup-{uuid4().hex}"
            os.rename(str(dest), str(backup))
        try:
            yield
            write_dest_owner(dest, team)
        except BaseException:
            # keep the original exception: a failed first creation leaves no destination behind, while a failed
            # rebuild restores the previous environment so the path can be retried (rollback is best effort)
            try:
                safe_delete(dest)
            except OSError:
                LOGGER.exception("could not clean up failed managed destination %s", dest)
            if backup is not None:
                try:
                    os.rename(str(backup), str(dest))
                except OSError:
                    LOGGER.exception("could not restore managed destination %s from %s", dest, backup)
            raise
        else:
            if backup is not None:
                safe_delete(backup)


__all__ = [
    "MARKER_FILE_NAME",
    "OWNER_PATTERN",
    "ensure_dest_owner_supported",
    "locked_dest",
    "read_dest_owner",
    "session_destination",
    "validate_dest_owner",
    "write_dest_owner",
]
