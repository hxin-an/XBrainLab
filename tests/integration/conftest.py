"""Real application ownership for integration workflows."""

import pytest


@pytest.fixture
def service_factory(request):
    """Recipe replay can need several independent sessions in one workflow."""

    from XBrainLab.backend.application import ApplicationService

    def create():
        service = ApplicationService()
        request.addfinalizer(service.close)
        return service

    return create


@pytest.fixture
def service(service_factory):
    return service_factory()
