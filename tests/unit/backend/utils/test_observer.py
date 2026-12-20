"""Unit tests for Observable (Observer pattern)."""

import pytest

from XBrainLab.backend.utils.observer import Observable, ObserverDeliveryStatus


@pytest.fixture
def obs():
    return Observable()


def test_subscription_is_unique_and_scoped_to_the_event(obs):
    delivered: list[str] = []
    receive = delivered.append
    obs.subscribe("a", receive)
    obs.subscribe("a", receive)
    obs.subscribe("b", receive)
    obs.notify("a", "first")
    assert delivered == ["first"]

    obs.unsubscribe("a", receive)
    obs.notify("a", "unexpected")
    obs.notify("b", "second")
    assert delivered == ["first", "second"]


def test_unknown_unsubscribe_preserves_existing_delivery(obs):
    delivered: list[str] = []
    obs.subscribe("evt", delivered.append)
    obs.unsubscribe("missing", delivered.append)
    obs.unsubscribe("evt", delivered.remove)

    assert obs.notify_delivery("missing") is ObserverDeliveryStatus.NO_SUBSCRIBERS
    obs.notify("evt", "kept")
    assert delivered == ["kept"]


class TestNotify:
    def test_notify_calls_subscribers(self, obs):
        received = []
        obs.subscribe("evt", lambda *a, **k: received.append((a, k)))
        obs.notify("evt", 1, 2, key="val")
        assert len(received) == 1
        assert received[0] == ((1, 2), {"key": "val"})

    def test_notify_no_subscribers(self, obs):
        assert obs.notify("no_event") is True
        assert obs.notifications_deferred is False

    def test_notify_multiple_subscribers(self, obs):
        calls = []
        obs.subscribe("evt", lambda: calls.append("a"))
        obs.subscribe("evt", lambda: calls.append("b"))
        obs.notify("evt")
        assert calls == ["a", "b"]

    @pytest.mark.parametrize(
        ("outcomes", "expected"),
        [
            ([], ObserverDeliveryStatus.NO_SUBSCRIBERS),
            ([None], ObserverDeliveryStatus.UNACKNOWLEDGED),
            ([ObserverDeliveryStatus.DEFERRED, None], ObserverDeliveryStatus.DEFERRED),
            ([ObserverDeliveryStatus.DEFERRED, False], ObserverDeliveryStatus.FAILED),
            (
                [None, ObserverDeliveryStatus.DEFERRED, True],
                ObserverDeliveryStatus.DEFERRED,
            ),
            ([None, True], ObserverDeliveryStatus.DELIVERED),
        ],
    )
    def test_notify_delivery_combines_subscriber_responses(
        self, obs, outcomes, expected
    ):
        for outcome in outcomes:
            obs.subscribe("evt", lambda result=outcome: result)
        assert obs.notify_delivery("evt") is expected


class TestSafeCall:
    def test_error_in_subscriber_does_not_propagate(self, obs):
        def bad_callback():
            raise RuntimeError("boom")

        received = []
        logged = []
        obs.subscribe("evt", bad_callback)
        obs.subscribe("evt", lambda: received.append("ok"))
        with pytest.MonkeyPatch.context() as monkeypatch:

            def error(*args, **_kwargs):
                logged.append(args[0])

            monkeypatch.setattr(
                "XBrainLab.backend.utils.observer.logger.error",
                error,
            )
            obs.notify("evt")

        assert logged == ["Error in subscriber for %s: %s"]
        assert received == ["ok"]
