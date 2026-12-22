"""Who can read what Huginn stores."""

import os
import shlex
import stat
import subprocess
from pathlib import Path

import aiosqlite
import pytest

from huginn.config import HuginnConfig
from huginn.errors import HuginnRuntimeError
from huginn.job_store import JobStore
from huginn.private_files import keep_private, make_own_folder
from huginn.replay_log import ReplayLog
from tests.test_jobs import running, site  # noqa: F401 - site is a fixture


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture
def usual_umask():
    before = os.umask(0o022)
    yield
    os.umask(before)


@pytest.fixture
def config(tmp_path, monkeypatch, usual_umask):
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
    config = HuginnConfig(data_dir=str(tmp_path / "data"))
    config.browser.backend = "starsearch"
    return config


async def test_new_data_is_for_its_owner_only(config, site):  # noqa: F811
    async with running(config):
        assert (mode(config.data_dir), mode(config.db_path)) == (0o700, 0o600)


async def test_old_database_is_closed_to_others_and_its_folder_is_named(config, site, caplog):  # noqa: F811
    """The folder can hold more than Huginn's data, so only a person can say whether to close it."""
    os.mkdir(config.data_dir, 0o755)
    async with running(config):
        assert mode(config.data_dir) == 0o755
    assert caplog.text.splitlines().count(f"chmod 700 {config.data_dir}") == 1
    beside = [f"{config.db_path}-wal", f"{config.db_path}-shm"]
    for path in beside:
        open(path, "w").close()
    for path in (config.db_path, *beside):
        os.chmod(path, 0o644)
    keep_private(config.db_path)
    assert {mode(path) for path in (config.db_path, *beside)} == {0o600}


@pytest.mark.parametrize("kind", [str, Path])
def test_every_folder_that_is_made_is_for_its_owner_only(tmp_path, usual_umask, caplog, kind):
    make_own_folder(kind(f"{tmp_path}/data/vector_db/"))
    make_own_folder(f"{tmp_path}/other/.")
    assert {mode(tmp_path / name) for name in ("data", "data/vector_db", "other")} == {0o700}
    assert caplog.text == ""


async def test_database_of_another_user_is_refused(tmp_path, monkeypatch):
    path = str(tmp_path / "huginn.db")
    keep_private(path)
    monkeypatch.setattr(os, "geteuid", lambda: 12345)
    with pytest.raises(HuginnRuntimeError, match="belongs to the user with the number .* Huginn runs as 12345.* chown"):
        await JobStore(path).init()


async def test_database_with_two_names_is_refused_by_both_and_not_changed(tmp_path, usual_umask):
    """Each name has a lock of its own, so two servers could use the one file."""
    one, two = str(tmp_path / "one.db"), str(tmp_path / "two.db")
    keep_private(one)
    os.chmod(one, 0o644)
    os.link(one, two)
    for path in (one, two):
        with pytest.raises(HuginnRuntimeError, match="2 names .hard links.*Copy it"):
            await JobStore(path).init()
    assert mode(one) == 0o644
    os.unlink(two)
    await (store := JobStore(one)).init()
    await store.close()
    assert mode(one) == 0o600


@pytest.mark.parametrize("store", [JobStore, ReplayLog])
@pytest.mark.parametrize("given", ["./huginn.db", "huginn.db", "{folder}/huginn.db"])
async def test_folder_around_a_database_stays_as_it_is(tmp_path, monkeypatch, usual_umask, store, given):
    """It can be a project, or a folder that others use too."""
    monkeypatch.chdir(tmp_path)
    os.chmod(tmp_path, 0o755)
    opened = store(given.format(folder=tmp_path))
    await opened.init()
    await opened.close()
    assert (mode(tmp_path), mode(tmp_path / "huginn.db")) == (0o755, 0o600)


@pytest.mark.parametrize("path", ["folder", "folder/", "link", "link/", "link/.", "link/../folder"])
def test_folder_that_exists_is_never_changed(tmp_path, usual_umask, caplog, path):
    (tmp_path / "folder").mkdir(mode=0o755)
    (tmp_path / "link").symlink_to("folder")
    make_own_folder(f"{tmp_path}/{path}")
    assert mode(tmp_path / "folder") == 0o755
    assert caplog.text.count("Other users of this machine can open the folder") == 1


@pytest.mark.parametrize("name", ["data", "my data; it's $HOME"])
def test_command_that_closes_a_folder_can_be_pasted(tmp_path, monkeypatch, usual_umask, caplog, name):
    folder = tmp_path / name
    folder.mkdir(mode=0o755)
    (tmp_path / "link").symlink_to(folder)
    monkeypatch.chdir(folder)
    for path in (".", "../link", f"{folder}/"):
        caplog.clear()
        make_own_folder(path)
        command = caplog.records[-1].getMessage().split("\n")[-1]
        assert shlex.split(command) == ["chmod", "700", str(folder)]
    subprocess.run(["sh", "-c", command], check=True)
    assert (mode(folder), mode(tmp_path)) == (0o700, 0o700)


@pytest.mark.parametrize("folder", ["/", "/tmp", "/usr", "/usr/lib", "/var/lib", "of another user", "sticky"])
def test_folder_that_others_need_gets_no_command(tmp_path, monkeypatch, usual_umask, caplog, folder):
    if not folder.startswith("/"):
        os.mkdir(tmp_path / folder)
        os.chmod(tmp_path / folder, 0o1777 if folder == "sticky" else 0o755)
        folder = str(tmp_path / folder)
    owner = os.stat(folder).st_uid  # As root, to whom the folders of the system belong.
    monkeypatch.setattr(os, "geteuid", lambda: owner + 1 if folder.endswith("user") else owner)
    make_own_folder(folder)
    [record] = caplog.records
    assert "chmod" not in record.getMessage() and "a folder of its own with HUGINN_DATA_DIR" in record.getMessage()


@pytest.mark.parametrize("name", ["huginn.db", "huginn.db-wal", "huginn.db-shm", "huginn.db-journal"])
@pytest.mark.parametrize(("make", "says"), [
    (lambda path: path.symlink_to("private"), "is a link"),
    (lambda path: path.symlink_to("nowhere"), "is a link"),
    (lambda path: path.mkdir(), "is no regular file"),
    (lambda path: os.mkfifo(path, 0o600), "is no regular file"),
], ids=["link", "link to nothing", "folder", "pipe"])
async def test_only_a_regular_file_is_a_database(tmp_path, name, make, says):
    (tmp_path / "private").touch(0o600)
    make(tmp_path / name)
    with pytest.raises(HuginnRuntimeError, match=f"{name} {says}"):
        await JobStore(str(tmp_path / "huginn.db")).init()
    assert (tmp_path / "private").read_bytes() == b"" and not (tmp_path / "nowhere").exists()


@pytest.mark.parametrize("replace", ["link", "file", "nothing"])
async def test_database_that_is_replaced_before_it_is_open_is_not_used(tmp_path, monkeypatch, usual_umask, replace):
    path, other = tmp_path / "huginn.db", tmp_path / "other"
    other.touch(0o600)
    connect = aiosqlite.connect

    def replaced(*given, **options):
        path.rename(tmp_path / "before")
        if replace == "link":
            path.symlink_to(other)
        elif replace == "file":
            other.rename(path)
        return connect(*given, **options)

    monkeypatch.setattr(aiosqlite, "connect", replaced)
    with pytest.raises(HuginnRuntimeError, match="was replaced while|is a link"):
        await JobStore(str(path)).init()
    assert all(file.stat().st_size == 0 for file in tmp_path.iterdir())  # No table was made anywhere.


async def test_drive_without_permissions_gets_a_warning(tmp_path, monkeypatch, usual_umask, caplog):
    path = tmp_path / "huginn.db"
    path.touch(0o644)
    monkeypatch.setattr(os, "chmod", lambda *_: (_ for _ in ()).throw(PermissionError()))
    keep_private(str(path))
    assert "its permissions could not be changed (PermissionError)" in caplog.text
