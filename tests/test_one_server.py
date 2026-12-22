"""Two servers never share a database, because one that starts ends the jobs it finds running."""

import asyncio
import errno
import fcntl
import json
import os
import signal
import socket
import subprocess
import sys

import pytest

from huginn import data_lock
from huginn.errors import HuginnRuntimeError
from huginn.job_store import INTERRUPTED, JobStore


@pytest.fixture
def huginn(tmp_path):
    """Start the command line on the data in tmp_path. What still runs after the test is ended."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("HUGINN_")}
    # A browser service that does not answer is no reason not to start.
    env.update(HUGINN_DATA_DIR=str(tmp_path), HUGINN_BROWSER_BACKEND="starsearch", HUGINN_STARSEARCH_TCP="127.0.0.1:1")
    started = []

    def start(*command):
        started.append(subprocess.Popen(
            [sys.executable, "-m", "huginn.cli", *command], env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ))
        return started[-1]

    yield start
    for process in started:
        process.kill()
        process.communicate()


def serve(huginn):
    """Start a server and wait until it listens."""
    server = huginn("serve", "--port", free_port())
    log = []
    for line in server.stderr:
        log.append(line)
        if "Uvicorn running" in line:
            return server
    pytest.fail("".join(log))


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return str(listener.getsockname()[1])


def in_store(folder, act):
    async def run():
        store = JobStore(str(folder / "huginn.db"))
        await store.init()
        try:
            return await act(store)
        finally:
            await store.close()

    return asyncio.run(run())


def test_a_second_server_is_refused_and_leaves_the_jobs_alone(tmp_path, huginn):
    first = serve(huginn)
    job_id = in_store(tmp_path, lambda store: store.create_job("sweep", {"url": "https://site.example/"}))

    second = huginn("serve", "--port", free_port())
    _, log = second.communicate(timeout=20)

    assert second.returncode == 3
    [line] = [line for line in log.splitlines() if "did not start" in line]
    assert f"Another Huginn runs with the database {tmp_path}/huginn.db. Stop it first" in line
    assert "Traceback" not in log

    in_store(tmp_path, lambda store: store.update_job(job_id, status="running"))
    listed, _ = huginn("jobs").communicate(timeout=20)
    [job] = json.loads(listed)["jobs"]
    assert (job["id"], job["status"]) == (job_id, "running")
    job = in_store(tmp_path, lambda store: store.get_job(job_id))
    assert (job["status"], job["error"]) == ("running", None)

    first.send_signal(signal.SIGKILL)
    first.wait(10)
    serve(huginn)
    job = in_store(tmp_path, lambda store: store.get_job(job_id))
    assert (job["status"], job["error"]) == ("failed", INTERRUPTED)


def test_two_ways_to_the_same_database_are_one_lock(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "link").symlink_to("data")
    lock = data_lock.lock_database(str(tmp_path / "data" / "huginn.db"))
    try:
        with pytest.raises(HuginnRuntimeError, match="Another Huginn runs"):
            data_lock.lock_database(str(tmp_path / "link" / "huginn.db"))
    finally:
        os.close(lock)


def test_pipe_in_the_place_of_the_lock_stops_the_start(tmp_path, huginn):
    os.mkfifo(tmp_path / "huginn.db.lock")
    server = huginn("serve", "--port", free_port())
    _, log = server.communicate(timeout=20)
    assert server.returncode == 3 and "huginn.db.lock is no regular file" in log


def test_a_drive_without_locks_is_used_with_a_warning(tmp_path, monkeypatch, caplog):
    def no_locks(file, how):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(fcntl, "flock", no_locks)
    assert data_lock.lock_database(str(tmp_path / "huginn.db")) is None
    assert "Make sure that only one Huginn uses it" in caplog.text
