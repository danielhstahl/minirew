"""Logging setup tests (mini-me4.1): one handler, chosen level, two formats.

The CLI, the CI jobs and (later) the HTTP front end all read logs from the same place,
so what matters is the contract: ``minirew`` logs to stderr by default, says nothing at
the default level, one handler no matter how many times it is configured, and a JSON
line that parses when asked for JSON.
"""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from minirew.logging import (
    DEFAULT_LEVEL,
    ENV_LOG_LEVEL,
    ENV_LOG_LEVEL_ALT,
    LOGGER_NAME,
    JsonFormatter,
    TextFormatter,
    configure,
    get_logger,
    level_from_name,
    log_with_fields,
    quiet_stderr,
    setup_logging,
)


@pytest.fixture(autouse=True)
def restore_logging() -> Iterator[None]:
    """Each test configures the package logger; leave no handlers behind."""
    yield
    logger = logging.getLogger(LOGGER_NAME)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    logger.setLevel(logging.NOTSET)


class TestLevels:
    def test_names_numbers_and_defaults_all_work(self) -> None:
        assert level_from_name("debug") == logging.DEBUG
        assert level_from_name("WARNING") == logging.WARNING
        assert level_from_name(10) == 10
        assert level_from_name("10") == 10
        assert level_from_name(None) == level_from_name(DEFAULT_LEVEL)

    def test_an_unknown_level_is_refused_by_name(self) -> None:
        with pytest.raises(ValueError, match="unknown log level"):
            level_from_name("loud")

    def test_default_level_keeps_a_clean_run_silent(self) -> None:
        stream = io.StringIO()
        setup_logging(stream=stream)
        log = get_logger()
        log.info("chatter")
        log.warning("a real problem")
        assert "chatter" not in stream.getvalue()
        assert "a real problem" in stream.getvalue()

    def test_verbosity_maps_like_the_cli(self) -> None:
        quiet = io.StringIO()
        setup_logging(verbosity=0, stream=quiet)
        get_logger().info("quiet run")
        assert quiet.getvalue() == ""

        verbose = io.StringIO()
        setup_logging(verbosity=1, stream=verbose)
        get_logger().info("one -v")
        assert "one -v" in verbose.getvalue()

        loudest = io.StringIO()
        setup_logging(verbosity=2, stream=loudest)
        get_logger().debug("two -v")
        assert "two -v" in loudest.getvalue()

    def test_environment_tells_it_the_level(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ENV_LOG_LEVEL, "DEBUG")
        monkeypatch.delenv(ENV_LOG_LEVEL_ALT, raising=False)
        stream = io.StringIO()
        setup_logging(stream=stream)
        get_logger().debug("from the environment")
        assert "from the environment" in stream.getvalue()

    def test_legacy_pipeline_variable_still_works(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(ENV_LOG_LEVEL, raising=False)
        monkeypatch.setenv(ENV_LOG_LEVEL_ALT, "DEBUG")
        stream = io.StringIO()
        setup_logging(stream=stream)
        get_logger().debug("ci said debug")
        assert "ci said debug" in stream.getvalue()

    def test_explicit_level_beats_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ENV_LOG_LEVEL, "DEBUG")
        stream = io.StringIO()
        setup_logging("ERROR", stream=stream)
        get_logger().debug("ignored")
        assert stream.getvalue() == ""

    def test_quiet_silences_everything(self) -> None:
        stream = io.StringIO()
        setup_logging("DEBUG", stream=stream)
        quiet_stderr()
        get_logger().error("even this")
        assert stream.getvalue() == ""


class TestFormats:
    def test_text_line_is_time_level_logger_message(self) -> None:
        stream = io.StringIO()
        setup_logging("INFO", fmt="text", stream=stream)
        get_logger("session").info("job %s done spl %.1f dB", "L@mlp", 75.1)
        line = stream.getvalue().strip()
        assert line.endswith("minirew.session: job L@mlp done spl 75.1 dB")
        assert " INFO" in line

    def test_json_line_parses_and_carries_the_fields(self) -> None:
        stream = io.StringIO()
        setup_logging("INFO", fmt="json", stream=stream)
        log_with_fields(get_logger("spl"), "info", "measured", job="L@mlp", spl=75.1)
        record = json.loads(stream.getvalue().strip())
        assert record["level"] == "INFO"
        assert record["logger"] == "minirew.spl"
        assert record["msg"] == "measured"
        assert record["job"] == "L@mlp"
        assert record["spl"] == pytest.approx(75.1)
        assert "T" in record["ts"]  # ISO-8601

    def test_json_format_is_one_object_per_line(self) -> None:
        stream = io.StringIO()
        setup_logging("INFO", fmt="json", stream=stream)
        log = get_logger()
        log.info("one")
        log.warning("two")
        lines = [line for line in stream.getvalue().splitlines() if line]
        assert len(lines) == 2
        assert [json.loads(line)["msg"] for line in lines] == ["one", "two"]

    def test_an_exception_reaches_both_formats(self) -> None:
        text = io.StringIO()
        setup_logging("INFO", fmt="text", stream=text)
        try:
            raise ValueError("bad sweep")
        except ValueError:
            get_logger().exception("sweep failed")
        assert "ValueError: bad sweep" in text.getvalue()

        json_stream = io.StringIO()
        setup_logging("INFO", fmt="json", stream=json_stream)
        try:
            raise ValueError("bad sweep")
        except ValueError:
            get_logger().exception("sweep failed")
        record = json.loads(json_stream.getvalue().strip())
        assert "ValueError: bad sweep" in record["exc"]

    def test_an_unknown_format_is_refused(self) -> None:
        with pytest.raises(ValueError, match="unknown log format"):
            setup_logging(fmt="syslog")

    def test_formatters_are_reusable_objects(self) -> None:
        record = logging.LogRecord("minirew.x", logging.INFO, __file__, 1, "hello", None, None)
        assert JsonFormatter().format(record).startswith("{")
        assert TextFormatter().format(record).endswith("minirew.x: hello")


class TestHandlers:
    def test_configuring_twice_does_not_double_the_output(self) -> None:
        stream = io.StringIO()
        setup_logging("INFO", stream=stream)
        setup_logging("INFO", stream=stream)
        setup_logging("INFO", stream=stream)
        get_logger().info("once")
        assert stream.getvalue().count("once") == 1
        assert len(logging.getLogger(LOGGER_NAME).handlers) == 1

    def test_switching_streams_moves_the_output(self) -> None:
        first, second = io.StringIO(), io.StringIO()
        setup_logging("INFO", stream=first)
        setup_logging("INFO", stream=second)
        get_logger().info("elsewhere")
        assert first.getvalue() == ""
        assert "elsewhere" in second.getvalue()

    def test_configure_is_an_alias_for_setup_logging(self) -> None:
        assert configure is setup_logging

    def test_a_file_destination_is_created_and_appended_to(self, tmp_path: Path) -> None:
        log_path = tmp_path / "logs" / "run.log"
        setup_logging("INFO", filename=log_path)
        get_logger("audio_io").info("first")
        setup_logging("INFO", filename=log_path)
        get_logger("audio_io").info("second")
        text = log_path.read_text()
        assert "first" in text and "second" in text
        assert text.count("audio_io") == 2

    def test_per_module_levels_narrow_one_child(self) -> None:
        stream = io.StringIO()
        setup_logging("WARNING", fmt="text", stream=stream, module_levels={"session": "DEBUG"})
        get_logger("session").debug("session chatter")
        get_logger("spl").debug("spl chatter")
        assert "session chatter" in stream.getvalue()
        assert "spl chatter" not in stream.getvalue()


class TestLoggerNaming:
    def test_children_share_the_minirew_namespace(self) -> None:
        assert get_logger().name == "minirew"
        assert get_logger("minirew").name == "minirew"
        assert get_logger("measure").name == "minirew.measure"
        assert get_logger("minirew.measure").name == "minirew.measure"

    def test_no_propagation_to_the_root_logger(self) -> None:
        stream = io.StringIO()
        root_handler = logging.StreamHandler(stream)
        root = logging.getLogger()
        root.addHandler(root_handler)
        try:
            setup_logging("INFO", stream=io.StringIO())
            get_logger("session").info("only ours")
            assert stream.getvalue() == ""
        finally:
            root.removeHandler(root_handler)
