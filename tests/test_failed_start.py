"""A server that cannot start ends, so that whatever runs it can start it again."""

import os
import subprocess
import sys

import pytest


def _no_browser(folder, env):
    env["PLAYWRIGHT_BROWSERS_PATH"] = str(folder / "none")


def _broken_database(folder, env):
    (folder / "huginn.db").write_bytes(b"This is no database. " * 100)


@pytest.mark.parametrize(("breaks", "says"), [
    (_no_browser, "Playwright has no Chromium here. Run: playwright install chromium"),
    (_broken_database, "or its database cannot be used"),
])
def test_it_ends_with_an_error_code_and_one_line(tmp_path, breaks, says):
    env = {name: value for name, value in os.environ.items() if not name.startswith("HUGINN_")}
    env["HUGINN_DATA_DIR"] = str(tmp_path)
    breaks(tmp_path, env)

    ended = subprocess.run(
        [sys.executable, "-m", "huginn.cli", "serve", "--port", "0"],
        env=env, capture_output=True, text=True, timeout=60,
    )

    assert ended.returncode == 3
    [line] = [line for line in ended.stderr.splitlines() if "did not start" in line]
    assert says in line
    assert "Traceback" not in ended.stderr
