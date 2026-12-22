import logging
import time
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from os import getpid
from time import thread_time_ns
from typing import Any

from celery import Celery, Task
from celery.app.task import Context
from celery.backends.base import DisabledBackend
from celery.canvas import Signature
from celery.utils.time import get_exponential_backoff_interval
from flask import Flask, current_app, g, request
from flask.ctx import has_app_context, has_request_context
from opentelemetry import metrics

from notifications_utils.greenlet import greenlet_thread_time_ns  # not that we (currently) use greenlets with celery
from notifications_utils.logging.formatting import _ns_per_s
from notifications_utils.semconv import TASK_DURATION_HISTOGRAM_BUCKETS

duration_histogram = metrics.get_meter(__name__).create_histogram(
    "celery.task.duration",
    unit="s",
    description="The amount of time it took for the task to run.",
    explicit_bucket_boundaries_advisory=TASK_DURATION_HISTOGRAM_BUCKETS,
)

celery_task_cpu_time_histogram = metrics.get_meter(__name__).create_histogram(
    "celery.task.cpu_time",
    unit="s",
    description="The total python thread_time used by a celery task execution.",
    explicit_bucket_boundaries_advisory=TASK_DURATION_HISTOGRAM_BUCKETS,
)

MISSED_ETA_BY_HISTOGRAM_BUCKETS = [
    0.25,
    0.5,
    1.0,
    2.0,
    4.0,
    8.0,
    15.0,
    30.0,
    60.0,
    120.0,
]

missed_eta_by_histogram = metrics.get_meter(__name__).create_histogram(
    "celery.task.missed_eta_by",
    unit="s",
    description=(
        "For tasks with an ETA set, the amount of time it took for the task to start execution after it became due."
    ),
    explicit_bucket_boundaries_advisory=MISSED_ETA_BY_HISTOGRAM_BUCKETS,
)


class NotifyTask(Task):
    abstract = True
    start: float
    start_thread_time_ns: int
    app: "NotifyCelery"
    missed_eta_by: float | None = None

    def __init__(self, *args, **kwargs):
        # custom task-decorator arguments magically get applied as class attributes (!),
        # provide a default if this is missing
        self.early_log_level = getattr(self, "early_log_level", logging.INFO)
        super().__init__(*args, **kwargs)

    @property
    def queue_name(self):
        delivery_info = self.request.delivery_info or {}
        return delivery_info.get("routing_key", "none")

    @property
    def request_id(self):
        # Note that each header is a direct attribute of the
        # task context (aka "request").
        return self.request.get("notify_request_id") or self.request.id

    @property
    def message_group_id(self):
        return self.request.get("notify_message_group_id")

    def signature_from_request(
        self,
        request: Context | None = None,
        args: tuple[Any, ...] | None = None,
        kwargs: dict[str, Any] | None = None,
        queue: str | None = None,
        **extra_options,
    ) -> Signature:
        sig = super().signature_from_request(request=request, args=args, kwargs=kwargs, queue=queue, **extra_options)
        req = self.request if request is None else request
        req_mgid = req.get("notify_message_group_id")
        if sig.options.get("MessageGroupId") or not req_mgid:
            return sig

        # NotifyCelery is responsible for stripping this if ENABLE_SQS_MESSAGE_GROUP_IDS is disabled
        return sig.set(MessageGroupId=req_mgid)  # type: ignore[call-arg]  # celery stubs don't acknowledge arbitrary args

    subtask_from_request = signature_from_request  # ensure this alias is also overridden

    @contextmanager
    def app_context(self):
        # we don't want to push a *another* app context if we already have one and this isn't an async call
        with self.app.flask_app.app_context() if self.request.id or not has_app_context() else nullcontext():
            # Add 'request_id' to 'g' so that it gets logged.
            g.request_id = self.request_id
            yield

    def _record_histogram(self, histogram: metrics.Histogram, value: float, status: str | None = None) -> None:
        histogram.record(
            value,
            {
                "celery.task.name": self.name,
                "sqs.queue.name": self.queue_name,
                **({"celery.task.status": status} if status is not None else {}),
            },
        )

    def retry_with_backoff(self, **kwargs):
        """
        Performs a retry using the same mechanism usually only exposed by celery.app.autoretry, driven
        by the same `retry_backoff`, `retry_backoff_max`, and `retry_jitter` task options.
        """
        if kwargs.get("eta") or kwargs.get("countdown"):
            raise TypeError("Calling retry_with_backoff makes no sense with eta or countdown arguments")

        if not (retry_backoff := getattr(self, "retry_backoff", None)):
            raise TypeError("Calling retry_with_backoff makes no sense with retry_backoff unset")

        # defaults matching those used in celery.app.autoretry
        retry_backoff_max = getattr(self, "retry_backoff_max", 600)
        retry_jitter = getattr(self, "retry_jitter", True)

        kwargs["countdown"] = get_exponential_backoff_interval(
            factor=int(max(1.0, retry_backoff)),
            retries=self.request.retries,
            maximum=retry_backoff_max,
            full_jitter=retry_jitter,
        )

        return self.retry(**kwargs)

    def on_success(self, retval, task_id, args, kwargs):
        # enables request id tracing for these logs
        with self.app_context():
            elapsed_time = time.monotonic() - self.start
            elapsed_thread_time = (
                (greenlet_thread_time_ns() or thread_time_ns()) - self.start_thread_time_ns
            ) * _ns_per_s

            self.app.flask_app.logger.info(
                "Celery task %s (queue: %s) took %.4f",
                self.name,
                self.queue_name,
                elapsed_time,
                extra={
                    "celery_task": self.name,
                    "celery_task_id": self.request.id,
                    "queue_name": self.queue_name,
                    "retry_number": self.request.retries,
                    "duration": elapsed_time,
                    "celery_task_cpu_time": elapsed_thread_time,
                    "missed_eta_by": self.missed_eta_by,
                    # avoid name collision with LogRecord's own `process` attribute
                    "process_": getpid(),
                },
            )

            self._record_histogram(duration_histogram, elapsed_time, "success")
            self._record_histogram(celery_task_cpu_time_histogram, elapsed_thread_time, "success")

    def on_retry(self, exc, task_id, args, kwargs, einfo):
        # enables request id tracing for these logs
        with self.app_context():
            elapsed_time = time.monotonic() - self.start
            elapsed_thread_time = (
                (greenlet_thread_time_ns() or thread_time_ns()) - self.start_thread_time_ns
            ) * _ns_per_s

            self.app.flask_app.logger.warning(
                "Celery task %s (queue: %s) failed for retry after %.4f",
                self.name,
                self.queue_name,
                elapsed_time,
                exc_info=True,
                extra={
                    "celery_task": self.name,
                    "celery_task_id": self.request.id,
                    "queue_name": self.queue_name,
                    "retry_number": self.request.retries,
                    "duration": elapsed_time,
                    "celery_task_cpu_time": elapsed_thread_time,
                    "missed_eta_by": self.missed_eta_by,
                    # avoid name collision with LogRecord's own `process` attribute
                    "process_": getpid(),
                    # countdown and eta are merged to a common field in Retry exceptions
                    "new_retry_when": getattr(exc, "when", None),
                },
            )

            self._record_histogram(duration_histogram, elapsed_time, "retry")
            self._record_histogram(celery_task_cpu_time_histogram, elapsed_thread_time, "retry")

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        # enables request id tracing for these logs
        with self.app_context():
            elapsed_time = time.monotonic() - self.start
            elapsed_thread_time = (
                (greenlet_thread_time_ns() or thread_time_ns()) - self.start_thread_time_ns
            ) * _ns_per_s

            self.app.flask_app.logger.exception(
                "Celery task %s (queue: %s) failed after %.4f",
                self.name,
                self.queue_name,
                elapsed_time,
                extra={
                    "celery_task": self.name,
                    "celery_task_id": self.request.id,
                    "queue_name": self.queue_name,
                    "retry_number": self.request.retries,
                    "duration": elapsed_time,
                    "celery_task_cpu_time": elapsed_thread_time,
                    "missed_eta_by": self.missed_eta_by,
                    # avoid name collision with LogRecord's own `process` attribute
                    "process_": getpid(),
                },
            )

            self._record_histogram(duration_histogram, elapsed_time, "failure")
            self._record_histogram(celery_task_cpu_time_histogram, elapsed_thread_time, "failure")

    def __call__(self, *args, **kwargs):
        # ensure task has flask context to access config, logger, etc
        with self.app_context():
            if self.request.eta is not None:
                try:
                    assert isinstance(self.request.eta, str)  # celery-stubs package incorrectly thinks this is an int
                    eta = datetime.fromisoformat(self.request.eta)
                except (AssertionError, ValueError):
                    self.app.flask_app.logger.warning(
                        "Failed to parse eta timestamp %r, skipping missed_eta_by metric",
                        self.request.eta,
                        extra={"eta": self.request.eta},
                    )
                else:
                    if eta.tzinfo is None:
                        eta = eta.replace(tzinfo=UTC)

                    # max() to clip -ve values to 0 (these would likely be a result of clock skew between
                    # instances) and round() to discard unnecessary precision and improve compressibility
                    # of log lines
                    self.missed_eta_by = round(max((datetime.now(UTC) - eta).total_seconds(), 0), 3)
                    self._record_histogram(missed_eta_by_histogram, self.missed_eta_by)

            self.start = time.monotonic()
            self.start_thread_time_ns = greenlet_thread_time_ns() or thread_time_ns()

            if self.request.id is not None:
                # we're not being called synchronously
                self.app.flask_app.logger.log(
                    self.early_log_level,
                    "Celery task %s (queue: %s) started",
                    self.name,
                    self.queue_name,
                    extra={
                        "celery_task": self.name,
                        "celery_task_id": self.request.id,
                        "queue_name": self.queue_name,
                        "retry_number": self.request.retries,
                        # avoid name collision with LogRecord's own `process` attribute
                        "process_": getpid(),
                        "missed_eta_by": self.missed_eta_by,
                    },
                )

            return super().__call__(*args, **kwargs)


class NotifyCelery(Celery):
    flask_app: Flask

    def __init__(self, *args, **kwargs):
        kwargs["task_cls"] = NotifyTask
        super().__init__(*args, **kwargs)

    def init_app(self, app):
        self.flask_app = app

        # Configure Celery app with options from the main app config.
        self.conf.update(app.config["CELERY"])

    def send_task(self, name, args=None, kwargs=None, *positional_args, **other_kwargs):
        other_kwargs["headers"] = other_kwargs.get("headers") or {}

        if has_request_context() and hasattr(request, "request_id"):
            other_kwargs["headers"]["notify_request_id"] = request.request_id

        elif has_app_context() and "request_id" in g:
            other_kwargs["headers"]["notify_request_id"] = g.request_id

        use_message_group_ids = has_app_context() and current_app.config.get("ENABLE_SQS_MESSAGE_GROUP_IDS", False)
        message_group_id = other_kwargs.get("MessageGroupId")
        drop_message_group_id = not (use_message_group_ids and message_group_id)

        if "MessageGroupId" in other_kwargs and not message_group_id:
            logger = current_app.logger if has_app_context() else logging.getLogger(__name__)
            logger.warning(
                "MessageGroupId argument specified explicitly with empty value when calling task %s",
                name,
                extra={"celery_task": name},
            )

        if use_message_group_ids:
            # Kombu doesn't expose MessageGroupId from received SQS messages, so store in headers
            # so the running task can read it (e.g. for retries) via self.message_group_id
            other_kwargs["headers"]["notify_message_group_id"] = message_group_id
        if drop_message_group_id:
            other_kwargs.pop("MessageGroupId", None)
            other_kwargs["headers"].pop("notify_message_group_id", None)

        return super().send_task(name, args, kwargs, *positional_args, **other_kwargs)

    def _get_backend(self):
        # We want it to instantly return a DisabledBackend object if result_backend is None without expending
        # resources in scanning for a none existent backend store.
        if self.conf.result_backend is None:
            return DisabledBackend(app=self)
        return super()._get_backend()  # type: ignore[misc]
