# Copyright AGNTCY Contributors (https://github.com/agntcy)
# SPDX-License-Identifier: Apache-2.0

import logging
from typing import Dict

from opentelemetry._logs import get_logger_provider, set_logger_provider

from opentelemetry.exporter.otlp.proto.grpc._log_exporter import (
    OTLPLogExporter as GRPCExporter,
)
from opentelemetry.exporter.otlp.proto.http import Compression
from opentelemetry.exporter.otlp.proto.http._log_exporter import (
    OTLPLogExporter as HTTPExporter,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk._logs.export import (
    LogExporter,
    BatchLogRecordProcessor,
    SimpleLogRecordProcessor,
)
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler

from opentelemetry.instrumentation.logging import LoggingInstrumentor


class LoggerWrapper(object):
    resource_attributes: dict = {}
    endpoint: str = None
    headers: Dict[str, str] = {}
    __logging_exporter: LogExporter = None
    __logging_provider: LoggerProvider = None

    def __new__(cls, exporter: LogExporter = None) -> "LoggerWrapper":
        if not hasattr(cls, "instance"):
            obj = cls.instance = super(LoggerWrapper, cls).__new__(cls)
            if not LoggerWrapper.endpoint:
                return obj

            obj.__logging_exporter = (
                exporter
                if exporter
                else init_logging_exporter(
                    LoggerWrapper.endpoint, LoggerWrapper.headers
                )
            )
            obj.__logging_provider = init_logging_provider(
                obj.__logging_exporter, LoggerWrapper.resource_attributes
            )
            # init_logging_provider() puts a LoggingHandler on the root logger
            # unless the app configured logging first. From
            # opentelemetry-instrumentation-logging 0.61b0 the instrumentor adds
            # one of its own as well, which would export every line twice.
            instrument_kwargs = {}
            if any(isinstance(h, LoggingHandler) for h in logging.getLogger().handlers):
                instrument_kwargs["enable_log_auto_instrumentation"] = False
            LoggingInstrumentor().instrument(
                set_logging_format=True, **instrument_kwargs
            )

        return cls.instance

    @staticmethod
    def set_static_params(
        resource_attributes: dict,
        endpoint: str,
        headers: Dict[str, str],
    ) -> None:
        LoggerWrapper.resource_attributes = resource_attributes
        LoggerWrapper.endpoint = endpoint
        LoggerWrapper.headers = headers


def init_logging_exporter(endpoint: str, headers: Dict[str, str]) -> LogExporter:
    if "http" in endpoint.lower() or "https" in endpoint.lower():
        return HTTPExporter(
            endpoint=f"{endpoint}/v1/logs",
            headers=headers,
            compression=Compression.Gzip,
        )
    else:
        return GRPCExporter(endpoint=endpoint, headers=headers)


def init_logging_provider(
    exporter: LogExporter,
    resource_attributes: dict = None,
    install_logging_handler: bool = True,
    use_simple_processor: bool = False,
) -> LoggerProvider:
    resource = (
        Resource.create(resource_attributes)
        if resource_attributes
        else Resource.create()
    )

    logger_provider = LoggerProvider(resource=resource)
    # Runtime/real-time observability events need to be exported with minimal
    # latency (before the corresponding spans flush), so callers can opt into a
    # SimpleLogRecordProcessor which exports each record immediately instead of
    # waiting for the batch schedule delay.
    if use_simple_processor:
        logger_provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    else:
        logger_provider.add_log_record_processor(BatchLogRecordProcessor(exporter))

    current_provider = get_logger_provider()
    if type(current_provider).__name__ == "ProxyLoggerProvider":
        set_logger_provider(logger_provider)

    if install_logging_handler:
        logging_handler = LoggingHandler(
            level=logging.NOTSET, logger_provider=logger_provider
        )
        logging.basicConfig(level=logging.INFO, handlers=[logging_handler])

    return logger_provider
