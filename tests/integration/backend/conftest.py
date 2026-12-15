"""Real application ownership for backend workflows."""

import pytest

from XBrainLab.backend.application import ApplicationService


@pytest.fixture
def service_factory(request):
    """Recipe replay can need several independent sessions in one workflow."""

    def create():
        service = ApplicationService()
        request.addfinalizer(service.close)
        return service

    return create


@pytest.fixture
def service(service_factory):
    return service_factory()
