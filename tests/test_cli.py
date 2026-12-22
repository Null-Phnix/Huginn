"""Tests for Huginn CLI."""

from click.testing import CliRunner

from huginn.cli import cli

runner = CliRunner()


class TestCLIHelp:
    """Test CLI help output."""

    def test_main_help(self):
        result = runner.invoke(cli, ["--help"])
        assert result.exit_code == 0
        # The help text is sourced from _branding, not hardcoded.
        from huginn import _branding
        assert _branding.name in result.output
        assert "scrape" in result.output
        assert "crawl" in result.output

    def test_help_uses_branding_name(self):
        """The CLI's help text must reflect _branding.name, not 'Huginn'."""
        from huginn import _branding
        result = runner.invoke(cli, ["--help"])
        assert result.exit_code == 0
        # If branding ever changes, this still passes (it follows the source)
        assert _branding.name in result.output

    def test_version_uses_branding_name(self):
        """`huginn --version` must show the branded program name."""
        from huginn import _branding
        result = runner.invoke(cli, ["--version"])
        assert result.exit_code == 0
        assert _branding.name in result.output
        assert _branding.package  # sanity check: package name is set


class TestCLITemplates:
    """Test templates subcommand."""

    def test_templates_list(self):
        result = runner.invoke(cli, ["templates"])
        assert result.exit_code == 0
        assert "product" in result.output
        assert "article" in result.output
        assert "Extraction Templates" in result.output


class TestCLIDoctor:
    """Test doctor subcommand."""

    def test_doctor_runs(self):
        result = runner.invoke(cli, ["doctor"])
        assert result.exit_code == 0
        assert "System Health" in result.output
        assert "Python" in result.output


class TestCLIConfig:
    """Test config subcommand."""

    def test_config_shows_data(self):
        result = runner.invoke(cli, ["config"])
        assert result.exit_code == 0
        assert "data_dir" in result.output
        assert "db_path" in result.output
        assert "browser" in result.output


class TestCLIServe:
    """Server flags must not erase environment/YAML configuration."""

    def test_serve_uses_environment_when_flags_are_omitted(self, monkeypatch):
        calls = {}

        def fake_create_app(config):
            calls["config"] = config
            return object()

        def fake_run(app, **kwargs):
            calls["app"] = app
            calls.update(kwargs)

        monkeypatch.setattr("huginn.api.create_app", fake_create_app)
        monkeypatch.setattr("uvicorn.run", fake_run)

        result = runner.invoke(
            cli,
            ["serve"],
            env={
                "HUGINN_HOST": "127.0.0.9",
                "HUGINN_PORT": "7440",
                "HUGINN_LOG_LEVEL": "WARNING",
            },
        )

        assert result.exit_code == 0, result.output
        assert calls["config"].server.host == "127.0.0.9"
        assert calls["host"] == "127.0.0.9"
        assert calls["port"] == 7440
        assert calls["log_level"] == "warning"


class TestCLIScreenshot:
    """Test the new screenshot convenience command."""

    def test_screenshot_format_option_in_scrape(self):
        result = runner.invoke(cli, ["scrape", "--help"])
        assert result.exit_code == 0
        assert "screenshot" in result.output
        assert "raw_html" in result.output
        assert "metadata" in result.output
        assert "all" in result.output
