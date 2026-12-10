# Copyright AGNTCY Contributors (https://github.com/agntcy)
# SPDX-License-Identifier: Apache-2.0

import logging
import sys

import pytest
from opentelemetry.instrumentation import logging as instrumentation_logging
from opentelemetry.instrumentation.logging import LoggingInstrumentor
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter

from ioa_observe.sdk.logging.logging import LoggerWrapper

# `ioa_observe.sdk.logging` resolves to the stdlib module on the sdk package.
observe_logging = sys.modules[LoggerWrapper.__module__]


class ProxyLoggerProvider:
    """The unset global provider, which init_logging_provider() knows by name."""


@pytest.fixture
def logger_wrapper(monkeypatch):
    """A fresh LoggerWrapper class, put back as it was after the test."""
    # Leave the process-wide logger provider alone for the other tests, but let
    # this module and the instrumentor see the one LoggerWrapper sets.
    provider = {}
    monkeypatch.setattr(
        observe_logging, "set_logger_provider", lambda p: provider.__setitem__("p", p)
    )
    monkeypatch.setattr(
        observe_logging,
        "get_logger_provider",
        lambda: provider.get("p", ProxyLoggerProvider()),
    )
    monkeypatch.setattr(
        instrumentation_logging, "get_logger_provider", lambda: provider["p"]
    )
    params = (
        LoggerWrapper.resource_attributes,
        LoggerWrapper.endpoint,
        LoggerWrapper.headers,
    )
    if hasattr(LoggerWrapper, "instance"):
        del LoggerWrapper.instance
    LoggerWrapper.set_static_params({}, "http://localhost:4318", {})
    yield LoggerWrapper
    LoggingInstrumentor().uninstrument()
    if hasattr(LoggerWrapper, "instance"):
        del LoggerWrapper.instance
    LoggerWrapper.set_static_params(*params)


def empty_root_logger(monkeypatch):
    # Called from the test body: pytest adds its capture handlers to the root
    # logger just before the test runs.
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    return root


def otel_handlers(root):
    return [h for h in root.handlers if type(h).__name__ == "LoggingHandler"]


def test_each_log_line_is_exported_once(logger_wrapper, monkeypatch):
    root = empty_root_logger(monkeypatch)
    exporter = InMemoryLogRecordExporter()
    wrapper = logger_wrapper(exporter=exporter)

    assert len(otel_handlers(root)) == 1

    logging.getLogger("agent.run").warning("tool call failed")
    wrapper._LoggerWrapper__logging_provider.force_flush()
    [record] = [
        data.log_record
        for data in exporter.get_finished_logs()
        if "tool call failed" in str(data.log_record.body)
    ]
    assert record.attributes["code.function.name"] == (
        "test_each_log_line_is_exported_once"
    )


def test_app_that_configured_logging_first_still_gets_a_handler(
    logger_wrapper, monkeypatch
):
    # Before 0.61b0 the instrumentor added no handler of its own.
    pytest.importorskip("opentelemetry.instrumentation.logging.handler")
    root = empty_root_logger(monkeypatch)
    root.addHandler(logging.StreamHandler())

    logger_wrapper(exporter=InMemoryLogRecordExporter())

    assert len(otel_handlers(root)) == 1


def test_export_survives_reconfiguring_logging(logger_wrapper, monkeypatch):
    # Apps and frameworks often call basicConfig(force=True) after setup.
    pytest.importorskip("opentelemetry.instrumentation.logging.handler")
    root = empty_root_logger(monkeypatch)
    exporter = InMemoryLogRecordExporter()
    wrapper = logger_wrapper(exporter=exporter)

    logging.basicConfig(force=True)
    logging.getLogger("agent.run").warning("after reconfiguration")
    wrapper._LoggerWrapper__logging_provider.force_flush()

    assert len(otel_handlers(root)) == 1
    assert [
        data.log_record
        for data in exporter.get_finished_logs()
        if "after reconfiguration" in str(data.log_record.body)
    ] != []
