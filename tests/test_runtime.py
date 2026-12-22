import logging

import pytest

from wedge import runtime
from wedge.runtime import configure_logging


@pytest.fixture()
def isolated_wedge_logger():
    """Detach existing handlers so tests can assert on handler attachment."""

    logger = logging.getLogger("wedge")
    original_handlers = list(logger.handlers)
    original_level = logger.level
    original_propagate = logger.propagate
    for handler in original_handlers:
        logger.removeHandler(handler)
    try:
        yield logger
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            if getattr(handler, "_wedge_managed_file_handler", False):
                handler.close()
        for handler in original_handlers:
            logger.addHandler(handler)
        logger.setLevel(original_level)
        logger.propagate = original_propagate


def test_configure_logging_skips_default_file_handler_under_pytest(
    tmp_path, monkeypatch, isolated_wedge_logger
):
    default_log = tmp_path / "logs" / "wedge.log"
    monkeypatch.setattr(runtime.config, "LOG_PATH", default_log)
    monkeypatch.setenv(
        "PYTEST_CURRENT_TEST",
        "tests/test_runtime.py::test_configure_logging_skips_default",
    )

    logger = configure_logging()
    logger.info("should not create production log")
    assert not default_log.exists()
    assert not any(
        getattr(handler, "_wedge_managed_file_handler", False)
        for handler in logger.handlers
    )

    default_log.parent.mkdir(parents=True)
    default_log.write_text("existing entry\n", encoding="utf-8")
    configure_logging()
    logger.warning("should not append to production log")
    assert default_log.read_text(encoding="utf-8") == "existing entry\n"


def test_configure_logging_attaches_explicit_log_path_under_pytest(
    tmp_path, monkeypatch, isolated_wedge_logger
):
    explicit_log = tmp_path / "explicit.log"
    monkeypatch.setenv(
        "PYTEST_CURRENT_TEST",
        "tests/test_runtime.py::test_configure_logging_explicit",
    )

    logger = configure_logging(explicit_log)
    logger.info("explicit log path works")
    for handler in logger.handlers:
        handler.flush()

    assert "explicit log path works" in explicit_log.read_text(encoding="utf-8")
