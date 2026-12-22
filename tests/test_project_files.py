"""Files that tools outside the repository rely on."""

from pathlib import Path


def test_requirements_file_brings_what_the_tests_need():
    """A CI outside GitHub installs this file and runs pytest. Without the dev extra nothing collects."""
    lines = (Path(__file__).parent.parent / "requirements.txt").read_text().splitlines()
    assert [line for line in lines if line and not line.startswith("#")] == ["-e .[dev]"]
