"""Tests for shared ApplicationService runtime access."""

from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from threading import Barrier, Event

import pytest

from XBrainLab.backend.application import ApplicationService, get_application_service
from XBrainLab.backend.application.runtime import (
    application_service_initialized,
    get_initialized_application_service,
)
from XBrainLab.backend.study import Study


def test_get_application_service_caches_service_on_study():
    study = Study()

    first = get_application_service(study)
    second = get_application_service(study)

    assert first is second
    assert first.study is study
    assert study._application_service is first
    first.close()
    assert not application_service_initialized(study)
    replacement = get_application_service(study)
    assert replacement is not first and replacement.study is study
    replacement.close()


def test_failed_runtime_initialization_is_not_cached_and_can_retry(monkeypatch):
    study = Study()

    def fail(*args):
        raise RuntimeError("initialization failed")

    with monkeypatch.context() as temporary:
        temporary.setattr(ApplicationService, "__init__", fail)
        with pytest.raises(RuntimeError, match="initialization failed"):
            get_application_service(study)
    assert get_initialized_application_service(study) is None
    service = get_application_service(study)
    try:
        assert service.study is study
        assert get_initialized_application_service(study) is service
        assert get_application_service(study) is service
    finally:
        service.close()


def test_get_initialized_application_service_never_constructs_runtime():
    study = Study()

    assert get_initialized_application_service(study) is None
    assert study._application_service is None

    service = get_application_service(study)

    assert get_initialized_application_service(study) is service
    service.close()
    assert get_initialized_application_service(study) is None


def test_direct_construction_is_initialization_only_and_not_cached():
    study = Study()

    first = ApplicationService(study)
    second = ApplicationService(study)

    assert first is not second
    assert first.study is study
    assert second.study is study
    assert study._application_service is None
    assert application_service_initialized(study) is False
    resolved = get_application_service(study)
    assert resolved is not first
    assert resolved is not second
    assert resolved.study is study
    assert study._application_service is resolved
    first.close()
    second.close()
    assert get_application_service(study) is resolved


def test_direct_construction_does_not_replace_runtime_cached_service():
    study = Study()
    cached = get_application_service(study)

    explicit = ApplicationService(study)

    assert explicit is not cached
    assert get_application_service(study) is cached
    assert study._application_service is cached
    explicit.close()


def test_get_application_service_without_study_creates_service():
    service = get_application_service()

    assert isinstance(service, ApplicationService)
    assert isinstance(service.study, Study)
    assert service.study._application_service is service


def test_get_application_service_is_atomic_per_study(monkeypatch):
    study = Study()
    barrier = Barrier(2)
    initialization_started = Event()
    allow_initialization = Event()
    original_init = ApplicationService.__init__

    def synchronized_init(self, current_study=None):
        initialization_started.set()
        assert allow_initialization.wait(timeout=2.0)
        original_init(self, current_study)

    monkeypatch.setattr(ApplicationService, "__init__", synchronized_init)

    def acquire_service(_index):
        barrier.wait(timeout=2)
        return get_application_service(study)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(acquire_service, index) for index in range(2)]
        assert initialization_started.wait(timeout=2.0)
        allow_initialization.set()
        services = [future.result(timeout=2.0) for future in futures]

    assert services[0] is services[1]


def test_close_and_concurrent_lookup_publish_one_open_replacement(monkeypatch) -> None:
    study = Study()
    closing = get_application_service(study)
    cleanup_started = Event()
    release_cleanup = Event()
    original_close = closing.publication_lifecycle.close

    def blocked_close() -> None:
        cleanup_started.set()
        assert release_cleanup.wait(timeout=2.0)
        original_close()

    monkeypatch.setattr(closing.publication_lifecycle, "close", blocked_close)

    with (
        ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="service-close",
        ) as close_executor,
        ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="service-lookup",
        ) as lookup_executor,
    ):
        close_future = close_executor.submit(closing.close)
        assert cleanup_started.wait(timeout=2.0)
        assert application_service_initialized(study) is False
        lookup_barrier = Barrier(2)

        def lookup() -> ApplicationService:
            lookup_barrier.wait(timeout=2.0)
            return get_application_service(study)

        lookup_futures = [lookup_executor.submit(lookup) for _index in range(2)]
        replacements = [future.result(timeout=2.0) for future in lookup_futures]
        release_cleanup.set()
        close_future.result(timeout=2.0)

    replacement = replacements[0]
    assert replacement is replacements[1]
    assert replacement is not closing
    assert replacement.is_closed is False
    assert study._application_service is replacement
    assert application_service_initialized(study) is True
    assert get_application_service(study) is replacement
    replacement.close()


def test_closing_one_study_does_not_block_service_creation_for_another(
    monkeypatch,
) -> None:
    closing_study = Study()
    independent_study = Study()
    closing = get_application_service(closing_study)
    close_started = Event()
    release_close = Event()
    original_begin_close = closing.shutdown_lifecycle.begin_close

    def blocked_begin_close() -> bool:
        close_started.set()
        assert release_close.wait(timeout=2.0)
        return original_begin_close()

    monkeypatch.setattr(closing.shutdown_lifecycle, "begin_close", blocked_begin_close)

    with (
        ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="blocked-study-close",
        ) as close_executor,
        ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="independent-study-create",
        ) as create_executor,
    ):
        close_future = close_executor.submit(closing.close)
        assert close_started.wait(timeout=2.0)
        create_future = create_executor.submit(
            get_application_service,
            independent_study,
        )
        try:
            independent = create_future.result(timeout=0.25)
        except FutureTimeoutError:
            pytest.fail(
                "Closing one Study held the runtime lock needed to create another "
                "Study's ApplicationService."
            )
        finally:
            release_close.set()
            close_future.result(timeout=2.0)

    assert independent.study is independent_study
    assert independent_study._application_service is independent
    independent.close()
