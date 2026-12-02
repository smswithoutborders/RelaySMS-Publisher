# SPDX-License-Identifier: GPL-3.0-only

import logging
from contextlib import contextmanager

import pytest
from celery.app.trace import LOG_RECEIVED, LOG_SUCCESS
from kombu.transport import sqlalchemy

from publisher.tasks import broker, celery_app
from publisher.tasks.heartbeat_task import ping_worker_heartbeat


@pytest.mark.parametrize("name", ["celery.worker.strategy", "celery.app.trace"])
def test_the_task_arguments_extra_is_dropped(caplog, name):
    caplog.set_level(logging.INFO, logger=name)

    logging.getLogger(name).info("Task received", extra={"data": {"args": "payload"}})

    [record] = caplog.records
    assert not hasattr(record, "data")


HEARTBEAT = ping_worker_heartbeat.name
SENT = "Scheduler: Sending due task %s (%s)"


def _log_task_lines(task: str, level: int = logging.INFO) -> None:
    context = {"id": "1", "name": task, "runtime": 1.0, "return_value": None}
    logging.getLogger("celery.beat").log(level, SENT, "worker-heartbeat", task)
    logging.getLogger("celery.worker.strategy").log(level, LOG_RECEIVED, context)
    logging.getLogger("celery.app.trace").log(level, LOG_SUCCESS, context)


def test_the_heartbeat_info_lines_are_dropped(caplog):
    caplog.set_level(logging.INFO)

    _log_task_lines(HEARTBEAT)

    assert caplog.records == []


@pytest.mark.parametrize(
    ("task", "level"),
    [
        ("tasks.publication_task.publish_message", logging.INFO),
        (HEARTBEAT, logging.ERROR),
    ],
)
def test_other_task_lines_and_heartbeat_errors_are_kept(caplog, task, level):
    caplog.set_level(logging.INFO)

    _log_task_lines(task, level)

    assert len(caplog.records) == 3


def test_the_sqlite_broker_uses_the_publisher_transport():
    app = celery_app.celery_app

    with app.connection_for_read() as conn:
        assert isinstance(conn.transport, broker.Transport)
        assert conn.hostname == app.conf.broker_url


def test_the_sqlite_broker_leaves_query_parameters_out_of_errors():
    with celery_app.celery_app.connection_for_read() as conn:
        channel = conn.channel()
        assert channel._engine_from_config().hide_parameters


def test_broker_polls_run_with_instrumentation_suppressed(monkeypatch):
    calls = []

    @contextmanager
    def suppress():
        calls.append("enter")
        yield
        calls.append("exit")

    monkeypatch.setattr(broker, "suppress_instrumentation", suppress)
    monkeypatch.setattr(
        sqlalchemy.Channel, "_get", lambda self, queue: calls.append(f"get {queue}")
    )

    broker.Channel._get(object.__new__(broker.Channel), "celery")

    assert calls == ["enter", "get celery", "exit"]
