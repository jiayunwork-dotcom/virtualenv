from __future__ import annotations

import pytest

from virtualenv.app_data.na import AppDataDisabled
from virtualenv.app_data.via_disk_folder import AppDataDiskFolder
from virtualenv.app_data.via_tempdir import TempAppData


def test_initial_epoch_is_zero(tmp_path):
    app_data = AppDataDiskFolder(str(tmp_path))
    assert app_data.stable_seed_epoch == 0
    assert app_data.can_stable_seed is True


def test_stable_seed_image_keyed_by_epoch_and_digest(tmp_path):
    app_data = AppDataDiskFolder(str(tmp_path))
    image = app_data.stable_seed_image("abc123")
    assert image == tmp_path / "stable-seed" / "0" / "abc123"


def test_reset_bumps_epoch_and_keeps_stable_store(tmp_path):
    app_data = AppDataDiskFolder(str(tmp_path))
    old_image = app_data.stable_seed_image("digest-1")
    old_image.mkdir(parents=True)
    (old_image / "wheel-content").write_text("delivered", encoding="utf-8")
    # regular cache content that a reset must clear
    house = tmp_path / "wheel" / "house"
    house.mkdir(parents=True)
    (house / "some.whl").write_text("cached", encoding="utf-8")

    app_data.reset()

    assert app_data.stable_seed_epoch == 1
    # old generation stays intact for already delivered environments
    assert (old_image / "wheel-content").read_text(encoding="utf-8") == "delivered"
    # ordinary cache content is gone
    assert not (house / "some.whl").exists()
    # new images land in the new generation
    assert app_data.stable_seed_image("digest-1") == tmp_path / "stable-seed" / "1" / "digest-1"


def test_reset_keeps_every_historic_generation(tmp_path):
    app_data = AppDataDiskFolder(str(tmp_path))
    generations = []
    for digest in ("a", "b", "c"):
        generations.append(app_data.stable_seed_image(digest))
        generations[-1].mkdir(parents=True)
        app_data.reset()
    assert app_data.stable_seed_epoch == 3
    for generation in generations:
        assert generation.exists()


def test_epoch_change_on_disk_is_observed_by_long_lived_instance(tmp_path):
    first = AppDataDiskFolder(str(tmp_path))
    assert first.stable_seed_epoch == 0
    # another process resets the cache
    AppDataDiskFolder(str(tmp_path)).reset()
    # the long-lived instance must not rely on a stale cached value
    assert first.stable_seed_epoch == 1
    assert first.stable_seed_image("d") == tmp_path / "stable-seed" / "1" / "d"


def test_marker_removal_falls_back_to_epoch_zero(tmp_path):
    app_data = AppDataDiskFolder(str(tmp_path))
    app_data.reset()
    assert app_data.stable_seed_epoch == 1
    (tmp_path / "stable-seed" / "epoch").unlink()
    assert app_data.stable_seed_epoch == 0


@pytest.mark.parametrize(
    ("factory", "expected"),
    [(AppDataDisabled, False), (TempAppData, False)],
)
def test_non_persistent_app_data_cannot_host_stable_seeds(factory, expected):
    # the capability flag tells FromAppData validation to reject --stable-seed-links
    app_data = factory()
    assert app_data.can_stable_seed is expected


def test_disabled_app_data_has_no_stable_image():
    app_data = AppDataDisabled()
    with pytest.raises(RuntimeError):
        app_data.stable_seed_image("digest")
