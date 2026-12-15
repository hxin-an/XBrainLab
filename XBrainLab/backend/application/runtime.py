"""Runtime access to the shared ApplicationService command spine."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from XBrainLab.backend.study import Study

if TYPE_CHECKING:
    from .service import ApplicationService


def application_service_initialized(study: Study) -> bool:
    """Read runtime readiness without constructing the service."""
    return get_initialized_application_service(study) is not None


def get_initialized_application_service(study: Study) -> ApplicationService | None:
    """Return the existing open service without constructing a new runtime."""
    with study._application_service_lock:
        service = study._application_service
        return service if service is not None and not service.is_closed else None


def get_application_service(study: Study | None = None) -> ApplicationService:
    """Publish a service only once construction succeeds, under the Study lock."""
    from .service import ApplicationService  # noqa: PLC0415

    if study is None:
        study = Study()
    with study._application_service_lock:
        service = study._application_service
        if service is None or service.is_closed:
            service = ApplicationService(study)
            study._application_service = service
        return service


def begin_application_service_close(
    study: Study,
    service: ApplicationService,
    begin_close: Callable[[], bool],
) -> bool:
    """Atomically mark one service closing and release only its cache ownership.

    The runtime lock is always acquired before the service admission lock used by
    ``begin_close``. Runtime lookup never acquires that service lock independently,
    which keeps this ordering deadlock-free.
    """
    with study._application_service_lock:
        if not begin_close():
            return False
        if study._application_service is service:
            study._application_service = None
        return True
