import inspect
import logging
import uuid
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import pytest
from celery import Task
from celery.backends.base import DisabledBackend
from celery.backends.redis import RedisBackend
from celery.exceptions import Retry as celery_Retry
from flask import g
from freezegun import freeze_time

from notifications_utils.celery import (
    NotifyCelery,
    celery_task_cpu_time_histogram,
    duration_histogram,
    missed_eta_by_histogram,
)
from notifications_utils.testing.comparisons import AnySupersetOf, RestrictedAny


@pytest.fixture
def notify_celery(celery_app):
    celery = NotifyCelery()
    celery.init_app(celery_app)
    return celery


@pytest.fixture
def celery_task(notify_celery):
    @notify_celery.task(name=uuid.uuid4(), base=notify_celery.task_cls)
    def test_task(delivery_info=None):
        pass

    return test_task


@pytest.fixture
def celery_task_early_debug(notify_celery):
    @notify_celery.task(name=uuid.uuid4(), base=notify_celery.task_cls, early_log_level=logging.DEBUG)
    def test_task(delivery_info=None):
        pass

    return test_task


@pytest.fixture
def celery_task_retrying(notify_celery):
    @notify_celery.task(name=uuid.uuid4(), base=notify_celery.task_cls, bind=True)
    def test_task(self, delivery_info=None, retry_args=None, retry_kwargs=None):
        self.retry(*(retry_args or ()), **(retry_kwargs or {}))

    return test_task


@pytest.fixture
def async_task(celery_task):
    celery_task.push_request(
        called_directly=False,
        delivery_info={"routing_key": "test-queue"},
        id=1234,
        eta=(datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
    )
    yield celery_task
    celery_task.pop_request()


@pytest.fixture
def async_task_early_debug(celery_task_early_debug):
    celery_task_early_debug.push_request(
        called_directly=False,
        delivery_info={"routing_key": "test-queue"},
        id=1234,
        eta=(datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
    )
    yield celery_task_early_debug
    celery_task_early_debug.pop_request()


@pytest.fixture
def async_task_no_eta(celery_task):
    celery_task.push_request(
        called_directly=False,
        delivery_info={"routing_key": "test-queue"},
        id=1234,
    )
    yield celery_task
    celery_task.pop_request()


@pytest.fixture
def async_task_unparseable_eta(celery_task):
    celery_task.push_request(
        called_directly=False,
        delivery_info={"routing_key": "test-queue"},
        id=1234,
        eta="bananas",
    )
    yield celery_task
    celery_task.pop_request()


@pytest.fixture
def async_task_naive_eta(celery_task):
    celery_task.push_request(
        called_directly=False,
        delivery_info={"routing_key": "test-queue"},
        id=1234,
        eta=(datetime.utcnow() - timedelta(seconds=1)).isoformat(),
    )
    yield celery_task
    celery_task.pop_request()


@pytest.fixture
def request_id_task(celery_task):
    # Note that each header is a direct attribute of the
    # task context (aka "request").
    celery_task.push_request(
        called_directly=False,
        notify_request_id="1234",
        id=1234,
        eta=(datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
    )
    yield celery_task
    celery_task.pop_request()


@pytest.fixture
def message_group_id_retrying_task(celery_task_retrying):
    celery_task_retrying.push_request(called_directly=False, notify_message_group_id="9876", id=1234)
    yield celery_task_retrying
    celery_task_retrying.pop_request()


@pytest.fixture
def no_message_group_id_retrying_task(celery_task_retrying):
    celery_task_retrying.push_request(called_directly=False, id=1234)
    yield celery_task_retrying
    celery_task_retrying.pop_request()


def test_success_should_log_and_record_timing(async_task, caplog, mocker):
    duration_record_mock = mocker.patch.object(duration_histogram, "record")
    cputime_record_mock = mocker.patch.object(celery_task_cpu_time_histogram, "record")
    missed_eta_record_mock = mocker.patch.object(missed_eta_by_histogram, "record")

    with freeze_time() as frozen, caplog.at_level(logging.INFO):
        async_task()
        frozen.tick(5)

        async_task.on_success(retval=None, task_id=1234, args=[], kwargs={})

    assert duration_record_mock.mock_calls == [
        mocker.call(
            5.0,
            {
                "celery.task.name": async_task.name,
                "celery.task.status": "success",
                "sqs.queue.name": "test-queue",
            },
        )
    ]
    assert cputime_record_mock.mock_calls == [
        mocker.call(
            RestrictedAny(lambda x: x > 0),
            {
                "celery.task.name": async_task.name,
                "celery.task.status": "success",
                "sqs.queue.name": "test-queue",
            },
        )
    ]
    assert missed_eta_record_mock.mock_calls == [
        mocker.call(
            RestrictedAny(lambda x: 1 <= x < 2),
            {
                "celery.task.name": async_task.name,
                "sqs.queue.name": "test-queue",
            },
        )
    ]

    assert f"Celery task {async_task.name} (queue: test-queue) started" in caplog.messages
    assert f"Celery task {async_task.name} (queue: test-queue) took 5.0000" in caplog.messages


def test_success_no_early_log(async_task_early_debug, caplog, mocker):
    duration_record_mock = mocker.patch.object(duration_histogram, "record")
    cputime_record_mock = mocker.patch.object(celery_task_cpu_time_histogram, "record")
    missed_eta_record_mock = mocker.patch.object(missed_eta_by_histogram, "record")

    with freeze_time() as frozen, caplog.at_level(logging.INFO):
        async_task_early_debug()
        frozen.tick(5)

        async_task_early_debug.on_success(retval=None, task_id=1234, args=[], kwargs={})

    assert duration_record_mock.mock_calls == [
        mocker.call(
            5.0,
            {
                "celery.task.name": async_task_early_debug.name,
                "celery.task.status": "success",
                "sqs.queue.name": "test-queue",
            },
        )
    ]
    assert cputime_record_mock.mock_calls == [
        mocker.call(
            RestrictedAny(lambda x: x > 0),
            {
                "celery.task.name": async_task_early_debug.name,
                "celery.task.status": "success",
                "sqs.queue.name": "test-queue",
            },
        )
    ]
    assert missed_eta_record_mock.mock_calls == [
        mocker.call(
            RestrictedAny(lambda x: 1 <= x < 2),
            {
                "celery.task.name": async_task_early_debug.name,
                "sqs.queue.name": "test-queue",
            },
        )
    ]

    assert f"Celery task {async_task_early_debug.name} (queue: test-queue) started" not in caplog.messages
    assert f"Celery task {async_task_early_debug.name} (queue: test-queue) took 5.0000" in caplog.messages


def test_success_no_eta(async_task_no_eta, caplog, mocker):
    duration_record_mock = mocker.patch.object(duration_histogram, "record")
    cputime_record_mock = mocker.patch.object(celery_task_cpu_time_histogram, "record")
    missed_eta_record_mock = mocker.patch.object(missed_eta_by_histogram, "record")

    with freeze_time() as frozen, caplog.at_level(logging.INFO):
        async_task_no_eta()
        frozen.tick(5)

        async_task_no_eta.on_success(retval=None, task_id=1234, args=[], kwargs={})

    assert duration_record_mock.mock_calls == [
        mocker.call(
            5.0,
            {
                "celery.task.name": async_task_no_eta.name,
                "celery.task.status": "success",
                "sqs.queue.name": "test-queue",
            },
        )
    ]
    assert cputime_record_mock.mock_calls == [
        mocker.call(
            RestrictedAny(lambda x: x > 0),
            {
                "celery.task.name": async_task_no_eta.name,
                "celery.task.status": "success",
                "sqs.queue.name": "test-queue",
            },
        )
    ]
    assert not missed_eta_record_mock.mock_calls

    assert f"Celery task {async_task_no_eta.name} (queue: test-queue) started" in caplog.messages
    assert f"Celery task {async_task_no_eta.name} (queue: test-queue) took 5.0000" in caplog.messages


def test_success_unparseable_eta(async_task_unparseable_eta, caplog, mocker):
    duration_record_mock = mocker.patch.object(duration_histogram, "record")
    cputime_record_mock = mocker.patch.object(celery_task_cpu_time_histogram, "record")
    missed_eta_record_mock = mocker.patch.object(missed_eta_by_histogram, "record")

    with freeze_time() as frozen, caplog.at_level(logging.INFO):
        async_task_unparseable_eta()
        frozen.tick(5)

        async_task_unparseable_eta.on_success(retval=None, task_id=1234, args=[], kwargs={})

    assert duration_record_mock.mock_calls == [
        mocker.call(
            5.0,
            {
                "celery.task.name": async_task_unparseable_eta.name,
                "celery.task.status": "success",
                "sqs.queue.name": "test-queue",
            },
        )
    ]
    assert cputime_record_mock.mock_calls == [
        mocker.call(
            RestrictedAny(lambda x: x > 0),
            {
                "celery.task.name": async_task_unparseable_eta.name,
                "celery.task.status": "success",
                "sqs.queue.name": "test-queue",
            },
        )
    ]
    assert not missed_eta_record_mock.mock_calls

    assert f"Celery task {async_task_unparseable_eta.name} (queue: test-queue) started" in caplog.messages
    assert f"Celery task {async_task_unparseable_eta.name} (queue: test-queue) took 5.0000" in caplog.messages
    assert "Failed to parse eta timestamp 'bananas', skipping missed_eta_by metric" in caplog.messages


def test_success_naive_eta(async_task_naive_eta, caplog, mocker):
    duration_record_mock = mocker.patch.object(duration_histogram, "record")
    cputime_record_mock = mocker.patch.object(celery_task_cpu_time_histogram, "record")
    missed_eta_record_mock = mocker.patch.object(missed_eta_by_histogram, "record")

    with freeze_time() as frozen, caplog.at_level(logging.INFO):
        async_task_naive_eta()
        frozen.tick(5)

        async_task_naive_eta.on_success(retval=None, task_id=1234, args=[], kwargs={})

    assert duration_record_mock.mock_calls == [
        mocker.call(
            5.0,
            {
                "celery.task.name": async_task_naive_eta.name,
                "celery.task.status": "success",
                "sqs.queue.name": "test-queue",
            },
        )
    ]
    assert cputime_record_mock.mock_calls == [
        mocker.call(
            RestrictedAny(lambda x: x > 0),
            {
                "celery.task.name": async_task_naive_eta.name,
                "celery.task.status": "success",
                "sqs.queue.name": "test-queue",
            },
        )
    ]
    assert missed_eta_record_mock.mock_calls == [
        mocker.call(
            RestrictedAny(lambda x: 1 <= x < 2),
            {
                "celery.task.name": async_task_naive_eta.name,
                "sqs.queue.name": "test-queue",
            },
        )
    ]

    assert f"Celery task {async_task_naive_eta.name} (queue: test-queue) started" in caplog.messages
    assert f"Celery task {async_task_naive_eta.name} (queue: test-queue) took 5.0000" in caplog.messages


def test_success_queue_when_applied_synchronously(celery_task, caplog, mocker):
    duration_record_mock = mocker.patch.object(duration_histogram, "record")
    cputime_record_mock = mocker.patch.object(celery_task_cpu_time_histogram, "record")
    missed_eta_record_mock = mocker.patch.object(missed_eta_by_histogram, "record")

    with freeze_time() as frozen, caplog.at_level(logging.INFO):
        celery_task()
        frozen.tick(5)

        celery_task.on_success(retval=None, task_id=1234, args=[], kwargs={})

    assert duration_record_mock.mock_calls == [
        mocker.call(
            5.0,
            {
                "celery.task.name": celery_task.name,
                "celery.task.status": "success",
                "sqs.queue.name": "none",
            },
        )
    ]
    assert cputime_record_mock.mock_calls == [
        mocker.call(
            RestrictedAny(lambda x: x > 0),
            {
                "celery.task.name": celery_task.name,
                "celery.task.status": "success",
                "sqs.queue.name": "none",
            },
        )
    ]
    assert not missed_eta_record_mock.mock_calls

    assert f"Celery task {celery_task.name} (queue: none) started" not in caplog.messages
    assert f"Celery task {celery_task.name} (queue: none) took 5.0000" in caplog.messages


def test_retry_should_log_and_record_metrics(async_task, caplog, mocker):
    duration_record_mock = mocker.patch.object(duration_histogram, "record")
    cputime_record_mock = mocker.patch.object(celery_task_cpu_time_histogram, "record")
    missed_eta_record_mock = mocker.patch.object(missed_eta_by_histogram, "record")

    with freeze_time() as frozen, caplog.at_level(logging.WARNING):
        async_task()
        frozen.tick(5)

        async_task.on_retry(exc=Exception, task_id="1234", args=[], kwargs={}, einfo=None)

    assert duration_record_mock.mock_calls == [
        mocker.call(
            5.0,
            {
                "celery.task.name": async_task.name,
                "celery.task.status": "retry",
                "sqs.queue.name": "test-queue",
            },
        )
    ]
    assert cputime_record_mock.mock_calls == [
        mocker.call(
            RestrictedAny(lambda x: x > 0),
            {
                "celery.task.name": async_task.name,
                "celery.task.status": "retry",
                "sqs.queue.name": "test-queue",
            },
        )
    ]
    assert missed_eta_record_mock.mock_calls == [
        mocker.call(
            RestrictedAny(lambda x: 1 <= x < 2),
            {
                "celery.task.name": async_task.name,
                "sqs.queue.name": "test-queue",
            },
        )
    ]

    assert f"Celery task {async_task.name} (queue: test-queue) started" not in caplog.messages  # log level too low
    assert f"Celery task {async_task.name} (queue: test-queue) failed for retry after 5.0000" in caplog.messages


def test_retry_queue_when_applied_synchronously(celery_task, caplog, mocker):
    duration_record_mock = mocker.patch.object(duration_histogram, "record")
    cputime_record_mock = mocker.patch.object(celery_task_cpu_time_histogram, "record")
    missed_eta_record_mock = mocker.patch.object(missed_eta_by_histogram, "record")

    with freeze_time() as frozen, caplog.at_level(logging.WARNING):
        celery_task()
        frozen.tick(5)

        celery_task.on_retry(exc=Exception, task_id="1234", args=[], kwargs={}, einfo=None)

    assert duration_record_mock.mock_calls == [
        mocker.call(
            5.0,
            {
                "celery.task.name": celery_task.name,
                "celery.task.status": "retry",
                "sqs.queue.name": "none",
            },
        )
    ]
    assert cputime_record_mock.mock_calls == [
        mocker.call(
            RestrictedAny(lambda x: x > 0),
            {
                "celery.task.name": celery_task.name,
                "celery.task.status": "retry",
                "sqs.queue.name": "none",
            },
        )
    ]
    assert not missed_eta_record_mock.mock_calls

    assert f"Celery task {celery_task.name} (queue: none) started" not in caplog.messages  # log level too low
    assert f"Celery task {celery_task.name} (queue: none) failed for retry after 5.0000" in caplog.messages


def test_failure_should_log_and_record_metrics(async_task, caplog, mocker):
    duration_record_mock = mocker.patch.object(duration_histogram, "record")
    cputime_record_mock = mocker.patch.object(celery_task_cpu_time_histogram, "record")
    missed_eta_record_mock = mocker.patch.object(missed_eta_by_histogram, "record")

    with freeze_time() as frozen, caplog.at_level(logging.INFO):
        async_task()
        frozen.tick(5)

        async_task.on_failure(exc=Exception, task_id=1234, args=[], kwargs={}, einfo=None)

    assert duration_record_mock.mock_calls == [
        mocker.call(
            5.0,
            {
                "celery.task.name": async_task.name,
                "celery.task.status": "failure",
                "sqs.queue.name": "test-queue",
            },
        )
    ]
    assert cputime_record_mock.mock_calls == [
        mocker.call(
            RestrictedAny(lambda x: x > 0),
            {
                "celery.task.name": async_task.name,
                "celery.task.status": "failure",
                "sqs.queue.name": "test-queue",
            },
        )
    ]
    assert missed_eta_record_mock.mock_calls == [
        mocker.call(
            RestrictedAny(lambda x: 1 <= x < 2),
            {
                "celery.task.name": async_task.name,
                "sqs.queue.name": "test-queue",
            },
        )
    ]

    assert f"Celery task {async_task.name} (queue: test-queue) started" in caplog.messages
    assert f"Celery task {async_task.name} (queue: test-queue) failed after 5.0000" in caplog.messages


def test_failure_queue_when_applied_synchronously(celery_task, caplog, mocker):
    duration_record_mock = mocker.patch.object(duration_histogram, "record")
    cputime_record_mock = mocker.patch.object(celery_task_cpu_time_histogram, "record")
    missed_eta_record_mock = mocker.patch.object(missed_eta_by_histogram, "record")

    with freeze_time() as frozen, caplog.at_level(logging.ERROR):
        celery_task()
        frozen.tick(5)
        celery_task.on_failure(exc=Exception, task_id=1234, args=[], kwargs={}, einfo=None)

    assert duration_record_mock.mock_calls == [
        mocker.call(
            5.0,
            {
                "celery.task.name": celery_task.name,
                "celery.task.status": "failure",
                "sqs.queue.name": "none",
            },
        )
    ]
    assert cputime_record_mock.mock_calls == [
        mocker.call(
            RestrictedAny(lambda x: x > 0),
            {
                "celery.task.name": celery_task.name,
                "celery.task.status": "failure",
                "sqs.queue.name": "none",
            },
        )
    ]
    assert not missed_eta_record_mock.mock_calls

    assert f"Celery task {celery_task.name} (queue: none) started" not in caplog.messages  # log level too low
    assert f"Celery task {celery_task.name} (queue: none) failed after 5.0000" in caplog.messages


def test_call_exports_request_id_from_headers(request_id_task, mocker):
    g = mocker.patch("notifications_utils.celery.g", spec=())
    request_id_task()
    assert g.request_id == "1234"


def test_copes_if_request_id_not_in_headers(celery_task, mocker):
    g = mocker.patch("notifications_utils.celery.g", spec=())
    celery_task()
    assert g.request_id is None


def test_injects_celery_task_id_if_no_request_id(celery_task, mocker):
    mocker.patch("celery.app.task.uuid", return_value="my-random-uuid")
    g = mocker.patch("notifications_utils.celery.g", spec=())
    celery_task.apply()
    assert g.request_id == "my-random-uuid"


def test_send_task_injects_global_request_id_into_headers(
    notify_celery,
    mocker,
):
    super_send = mocker.patch("celery.Celery.send_task")
    g.request_id = "1234"
    notify_celery.send_task("some-task")

    super_send.assert_called_with(
        "some-task",  # name
        None,  # args
        None,  # kwargs
        headers={"notify_request_id": "1234"},  # other kwargs
    )


def test_send_task_injects_request_id_with_existing_headers(
    notify_celery,
    mocker,
):
    super_send = mocker.patch("celery.Celery.send_task")
    g.request_id = "1234"

    notify_celery.send_task("some-task", None, None, headers={"something": "else"})  # args  # kwargs  # other kwargs

    super_send.assert_called_with(
        "some-task",  # name
        None,  # args
        None,  # kwargs
        headers={"notify_request_id": "1234", "something": "else"},  # other kwargs
    )


def test_send_task_injects_request_id_with_none_headers(
    notify_celery,
    mocker,
):
    super_send = mocker.patch("celery.Celery.send_task")
    g.request_id = "1234"

    notify_celery.send_task(
        "some-task",  # name
        None,  # args
        None,  # kwargs
        headers=None,  # other kwargs (task retry set headers to "None")
    )

    super_send.assert_called_with(
        "some-task",  # name
        None,  # args
        None,  # kwargs
        headers={"notify_request_id": "1234"},  # other kwargs
    )


def test_send_task_injects_id_from_request(
    notify_celery,
    celery_app,
    mocker,
):
    super_send = mocker.patch("celery.Celery.send_task")
    request_id_header = celery_app.config["NOTIFY_TRACE_ID_HEADER"]
    request_headers = {request_id_header: "1234"}

    with celery_app.test_request_context(headers=request_headers):
        notify_celery.send_task("some-task")

    super_send.assert_called_with(
        "some-task",  # name
        None,  # args
        None,  # kwargs
        headers={"notify_request_id": "1234"},  # other kwargs
    )


def _strip_signature_annotations(sig: inspect.Signature) -> inspect.Signature:
    "Return copy of Signature object with annotations removed"
    return sig.replace(
        parameters=[param.replace(annotation=inspect.Parameter.empty) for param in sig.parameters.values()],
        return_annotation=inspect.Signature.empty,
    )


@pytest.mark.parametrize("method, _value", list(inspect.getmembers(Task, predicate=inspect.isfunction)))
def test_method_signatures(celery_app, async_task, method, _value):
    if method == "run":
        return

    # this is a naive check - ideally we'd be checking properties like liskov substitutability
    # but that is a little tricky to do. also we have to compare signatures with annotations
    # stripped because we can't guarantee both sides are annotated.
    assert _strip_signature_annotations(
        inspect.signature(getattr(async_task.__class__, method))
    ) == _strip_signature_annotations(inspect.signature(getattr(Task, method)))


def test__get_backend_returns_DisabledBackground_object_when_result_backend_is_set_to_None(notify_celery, mocker):
    # result_backend is None by default
    assert isinstance(notify_celery._get_backend(), DisabledBackend)


def test_get_backend_does_not_return_DisabledBackground_object_when_result_backend_has_a_value(notify_celery, mocker):
    notify_celery.conf.update({"result_backend": "redis"})
    assert isinstance(notify_celery._get_backend(), RedisBackend)


def test_backends_by_url_is_not_called_when_result_backend_is_None(notify_celery, mocker):
    # Celery.app.backends.by_url is the function notify_celery.get_backend calls to get/construct a backend
    # This test validates that it is not called when no value has been provided for result_backend
    mock_backend_cls = mocker.MagicMock()
    mock_by_url = mocker.patch("celery.app.backends.by_url", return_value=(mock_backend_cls, "redis"))
    notify_celery._get_backend()
    mock_by_url.assert_not_called()


def test_celery_backends_by_url_is_called_when_result_backend_has_a_value(notify_celery, mocker):
    # Celery.app.backends.by_url is the function notify_celery.get_backend calls to get/construct a backend
    # This test validates that it is called when a value has been provided for result_backend
    notify_celery.conf.update({"result_backend": "redis"})
    mock_backend_cls = mocker.MagicMock()
    mock_by_url = mocker.patch("celery.app.backends.by_url", return_value=(mock_backend_cls, "redis"))
    notify_celery._get_backend()
    mock_by_url.assert_called()


def test_message_group_id_returns_header_when_present(celery_task):
    celery_task.push_request(notify_message_group_id="my-group-123", id=1234)
    try:
        assert celery_task.message_group_id == "my-group-123"
    finally:
        celery_task.pop_request()


def test_message_group_id_returns_none_when_header_absent(celery_task):
    celery_task.push_request(id=1234)
    try:
        assert celery_task.message_group_id is None
    finally:
        celery_task.pop_request()


def test_send_task_pops_message_group_id_when_sqs_message_group_ids_disabled(
    notify_celery,
    celery_app,
    mocker,
):
    celery_app.config["ENABLE_SQS_MESSAGE_GROUP_IDS"] = False
    super_send = mocker.patch("celery.Celery.send_task")

    notify_celery.send_task("some-task", MessageGroupId="some-group")

    call_kwargs = super_send.call_args[1]
    assert "MessageGroupId" not in call_kwargs
    assert "notify_message_group_id" not in call_kwargs["headers"]


def test_send_task_propagates_message_group_id_in_headers_when_sqs_message_group_ids_enabled(
    notify_celery,
    celery_app,
    mocker,
):
    celery_app.config["ENABLE_SQS_MESSAGE_GROUP_IDS"] = True
    super_send = mocker.patch("celery.Celery.send_task")

    notify_celery.send_task("some-task", MessageGroupId="some-group")

    call_kwargs = super_send.call_args[1]
    assert call_kwargs["headers"]["notify_message_group_id"] == "some-group"


def test_send_task_strips_falsy_message_group_id_when_sqs_message_group_ids_enabled(
    notify_celery,
    celery_app,
    mocker,
):
    celery_app.config["ENABLE_SQS_MESSAGE_GROUP_IDS"] = True
    super_send = mocker.patch("celery.Celery.send_task")

    notify_celery.send_task("some-task", MessageGroupId="")

    call_kwargs = super_send.call_args[1]
    assert "MessageGroupId" not in call_kwargs
    assert "notify_message_group_id" not in call_kwargs["headers"]


def test_send_task_warns_when_message_group_id_explicitly_empty(
    notify_celery,
    celery_app,
    caplog,
    mocker,
):
    super_send = mocker.patch("celery.Celery.send_task")
    celery_app.config["ENABLE_SQS_MESSAGE_GROUP_IDS"] = True

    with caplog.at_level(logging.WARNING):
        notify_celery.send_task("some-task", MessageGroupId="")

    assert "MessageGroupId argument specified explicitly with empty value" in caplog.text
    assert "some-task" in caplog.text
    call_kwargs = super_send.call_args[1]
    assert "MessageGroupId" not in call_kwargs
    super_send.assert_called_once()


def test_retrying_automatically_inherits_message_group_id_if_enabled(
    celery_app,
    message_group_id_retrying_task,
    mocker,
):
    super_send = mocker.patch("celery.Celery.send_task")
    celery_app.config["ENABLE_SQS_MESSAGE_GROUP_IDS"] = True
    with pytest.raises(celery_Retry):
        message_group_id_retrying_task()

    assert super_send.mock_calls == [
        (
            mocker.ANY,
            AnySupersetOf({"MessageGroupId": "9876", "headers": AnySupersetOf({"notify_message_group_id": "9876"})}),
        ),
    ]


def test_retrying_doesnt_automatically_inherit_message_group_id_if_disabled(
    celery_app,
    message_group_id_retrying_task,
    mocker,
):
    super_send = mocker.patch("celery.Celery.send_task")
    celery_app.config["ENABLE_SQS_MESSAGE_GROUP_IDS"] = False
    with pytest.raises(celery_Retry):
        message_group_id_retrying_task()

    assert super_send.mock_calls == [
        (
            mocker.ANY,
            RestrictedAny(lambda x: "MessageGroupId" not in x and "notify_message_group_id" not in x["headers"]),
        ),
    ]


def test_retrying_with_explicit_message_group_id_overrides_automatic(
    celery_app,
    message_group_id_retrying_task,
    mocker,
):
    super_send = mocker.patch("celery.Celery.send_task")
    celery_app.config["ENABLE_SQS_MESSAGE_GROUP_IDS"] = True
    with pytest.raises(celery_Retry):
        message_group_id_retrying_task(retry_kwargs={"MessageGroupId": "31415"})

    assert super_send.mock_calls == [
        (
            mocker.ANY,
            AnySupersetOf({"MessageGroupId": "31415", "headers": AnySupersetOf({"notify_message_group_id": "31415"})}),
        ),
    ]


def test_retrying_without_message_group_id_ignores_it(
    celery_app,
    no_message_group_id_retrying_task,
    mocker,
):
    super_send = mocker.patch("celery.Celery.send_task")
    celery_app.config["ENABLE_SQS_MESSAGE_GROUP_IDS"] = True
    with pytest.raises(celery_Retry):
        no_message_group_id_retrying_task()

    assert super_send.mock_calls == [
        (
            mocker.ANY,
            RestrictedAny(lambda x: "MessageGroupId" not in x and "notify_message_group_id" not in x["headers"]),
        ),
    ]


def test_retrying_automatically_inherits_message_group_id_if_not_throwing(
    celery_app,
    message_group_id_retrying_task,
    mocker,
):
    super_send = mocker.patch("celery.Celery.send_task")
    celery_app.config["ENABLE_SQS_MESSAGE_GROUP_IDS"] = True

    message_group_id_retrying_task(retry_kwargs={"throw": False})

    assert super_send.mock_calls == [
        (
            mocker.ANY,
            AnySupersetOf({"MessageGroupId": "9876", "headers": AnySupersetOf({"notify_message_group_id": "9876"})}),
        ),
    ]


@pytest.mark.parametrize(
    (
        "retry_count",
        "max_retries",
        "retry_backoff",
        "retry_backoff_max",
        "retry_jitter",
        "expected_randrange_arg",
        "randrange_retval",
        "expected_countdown",
    ),
    (
        (0, 8, 20, 300, True, 21, 20, 20),
        (2, 8, 20, 300, True, 81, 111, 111),
        (7, 8, 20, 300, True, 301, 222, 222),
        (3, 20, 15, 3000, False, None, None, 120),
        (1, 20, 200, 200, False, None, None, 200),
    ),
)
@pytest.mark.parametrize("throw", (False, True))
def test_retry_with_backoff(
    celery_app,
    notify_celery,
    throw,
    retry_count,
    max_retries,
    retry_backoff,
    retry_backoff_max,
    retry_jitter,
    expected_randrange_arg,
    randrange_retval,
    expected_countdown,
    mocker,
):
    super_send = mocker.patch("celery.Celery.send_task", autospec=True)
    mock_randrange = mocker.patch("celery.utils.time.random.randrange", autospec=True, return_value=randrange_retval)
    celery_app.config["ENABLE_SQS_MESSAGE_GROUP_IDS"] = True

    @notify_celery.task(
        bind=True,
        name=uuid.uuid4(),
        max_retries=max_retries,
        retry_backoff=retry_backoff,
        retry_backoff_max=retry_backoff_max,
        retry_jitter=retry_jitter,
        base=notify_celery.task_cls,
    )
    def example_task(self):
        self.retry_with_backoff(throw=throw)
        assert not throw, "Execution shouldn't reach here in throw mode"

    example_task.push_request(
        retries=retry_count,
        called_directly=False,
        delivery_info={"routing_key": "test-queue"},
        id=1234,
        notify_message_group_id="9090",
    )

    try:
        with pytest.raises(celery_Retry) if throw else nullcontext():
            example_task()
    finally:
        example_task.pop_request()

    assert mock_randrange.mock_calls == (
        [
            mocker.call(expected_randrange_arg),
        ]
        if expected_randrange_arg is not None
        else []
    )

    assert super_send.mock_calls == [
        (
            mocker.ANY,
            AnySupersetOf(
                {
                    "countdown": expected_countdown,
                    "retries": retry_count + 1,
                    "MessageGroupId": "9090",
                    "headers": AnySupersetOf({"notify_message_group_id": "9090"}),
                }
            ),
        ),
    ]


@pytest.mark.parametrize("throw", (False, True))
@pytest.mark.parametrize("kwarg_key,kwarg_value", (
    ("countdown", 99),
    ("eta", "2025-06-06T12:34:56.1234Z"),
))
def test_retry_with_backoff_countdown_bad_arg(
    celery_app,
    notify_celery,
    throw,
    kwarg_key,
    kwarg_value,
    mocker,
):
    super_send = mocker.patch("celery.Celery.send_task", autospec=True)

    @notify_celery.task(
        bind=True,
        name=uuid.uuid4(),
        max_retries=4,
        retry_backoff=4,
        retry_backoff_max=40,
        retry_jitter=True,
        base=notify_celery.task_cls,
    )
    def example_task(self):
        self.retry_with_backoff(throw=throw, **{kwarg_key: kwarg_value})

    example_task.push_request(
        retries=2,
        called_directly=False,
        delivery_info={"routing_key": "test-queue"},
        id=1234,
    )

    try:
        with pytest.raises(celery_Retry) if throw else nullcontext():
            example_task()
    finally:
        example_task.pop_request()

    assert not super_send.mock_calls


@pytest.mark.parametrize("throw", (False, True))
def test_retry_with_backoff_retry_backoff_not_set(
    celery_app,
    notify_celery,
    throw,
    mocker,
):
    super_send = mocker.patch("celery.Celery.send_task", autospec=True)

    @notify_celery.task(
        bind=True,
        name=uuid.uuid4(),
        max_retries=4,
        base=notify_celery.task_cls,
    )
    def example_task(self):
        self.retry_with_backoff(throw=throw)

    example_task.push_request(
        retries=1,
        called_directly=False,
        delivery_info={"routing_key": "test-queue"},
        id=1234,
    )

    try:
        with pytest.raises(TypeError, match="Calling retry_with_backoff makes no sense with retry_backoff unset"):
            example_task()
    finally:
        example_task.pop_request()

    assert not super_send.mock_calls
