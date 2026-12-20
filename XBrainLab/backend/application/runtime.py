"""Runtime access to the shared ApplicationService command spine."""

from __future__ import annotations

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


def release_application_service(service: ApplicationService) -> None:
    """Drop the closed instance unless a concurrent lookup already replaced it."""
    study = service.study
    with study._application_service_lock:
        if study._application_service is service:
            study._application_service = None
