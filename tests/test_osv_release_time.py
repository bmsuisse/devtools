"""Request counts of `OsvClient.release_time` against a fake `requests.Session` (no network)."""

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any

import pytest
import requests

from bmsdna.devtools.deps import osv
from bmsdna.devtools.deps.osv import DataError, OsvClient


class FakeResponse:
    def __init__(self, status: int = 200, payload: Any = None, headers: dict[str, str] | None = None) -> None:
        self.status_code, self._payload, self.headers = status, payload, headers or {}

    @property
    def ok(self) -> bool:
        return self.status_code < 400

    def json(self) -> Any:
        return self._payload


class FakeSession:
    """Answers by URL substring; records every request."""

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes, self.urls = routes, []

    def _answer(self, url: str) -> FakeResponse:
        self.urls.append(url)
        for fragment, answer in self.routes.items():
            if fragment in url:
                if isinstance(answer, Exception):
                    raise answer
                return answer() if callable(answer) else answer
        raise AssertionError(f"unexpected request {url}")

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        return self._answer(url)

    def head(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._answer(url)


@pytest.fixture(autouse=True)
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(osv.time, "sleep", recorded.append)
    return recorded


PYPI_OK = FakeResponse(payload={"urls": [{"upload_time_iso_8601": "2026-01-02T03:04:05Z"}]})
CRATES_OK = FakeResponse(payload={"version": {"created_at": "2026-01-02T03:04:05Z"}})
NUGET_OK = FakeResponse(payload={"published": "2026-01-02T03:04:05Z"})
MAVEN_OK = FakeResponse(headers={"Last-Modified": "Fri, 02 Jan 2026 03:04:05 GMT"})
NPM_OK = FakeResponse(payload={"time": {"1.0.0": "2026-01-02T03:04:05Z", "1.1.0": "2026-02-02T03:04:05Z"}})


@pytest.mark.parametrize(
    ("ecosystem", "name", "route", "ok"),
    [
        ("PyPI", "requests", "pypi.org", PYPI_OK),
        ("crates.io", "serde", "crates.io", CRATES_OK),
        ("NuGet", "Newtonsoft.Json", "api.nuget.org", NUGET_OK),
        ("Maven", "org.foo:bar", "repo1.maven.org", MAVEN_OK),
    ],
)
def test_duplicate_findings_cost_one_request(ecosystem: Any, name: str, route: str, ok: FakeResponse) -> None:
    session = FakeSession({route: ok})
    client = OsvClient(session=session)  # type: ignore[arg-type]
    first = client.release_time(ecosystem, name, "1.0.0")
    for _ in range(20):  # the same package locked by 20 lockfiles
        assert client.release_time(ecosystem, name, "1.0.0") == first
    assert first == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert len(session.urls) == 1


def test_distinct_versions_are_distinct_requests_and_npm_stays_one_per_package() -> None:
    session = FakeSession({"pypi.org": PYPI_OK, "registry.npmjs.org": NPM_OK})
    client = OsvClient(session=session)  # type: ignore[arg-type]
    for version in ("1.0.0", "1.1.0", "1.0.0"):
        client.release_time("PyPI", "requests", version)
        client.release_time("npm", "left-pad", version)
    assert len([u for u in session.urls if "pypi.org" in u]) == 2
    assert len([u for u in session.urls if "npmjs.org" in u]) == 1


def test_not_found_is_cached() -> None:
    session = FakeSession({"pypi.org": FakeResponse(404)})
    client = OsvClient(session=session)  # type: ignore[arg-type]
    assert [client.release_time("PyPI", "private", "1.0.0") for _ in range(5)] == [None] * 5
    assert len(session.urls) == 1


def test_failure_is_cached_and_reraised_without_new_requests() -> None:
    session = FakeSession({"pypi.org": FakeResponse(403)})
    client = OsvClient(session=session)  # type: ignore[arg-type]
    for _ in range(5):
        with pytest.raises(DataError):
            client.release_time("PyPI", "requests", "1.0.0")
    assert len(session.urls) == 1


def test_unreachable_registry_is_skipped_after_a_few_lookups() -> None:
    session = FakeSession({"pypi.org": requests.ConnectionError("down"), "crates.io": CRATES_OK})
    client = OsvClient(session=session)  # type: ignore[arg-type]
    for i in range(10):
        with pytest.raises(DataError):
            client.release_time("PyPI", f"pkg{i}", "1.0.0")
    assert len(session.urls) == osv.REGISTRY_TRIP_AFTER * osv.RETRY_ATTEMPTS
    assert client.release_time("crates.io", "serde", "1.0.0") is not None  # other ecosystems are unaffected


def test_retry_after_is_honoured_and_capped(sleeps: list[float]) -> None:
    answers = iter(
        [FakeResponse(429, headers={"Retry-After": "7"}), FakeResponse(429, headers={"Retry-After": "9999"}), PYPI_OK]
    )
    session = FakeSession({"pypi.org": lambda: next(answers)})
    client = OsvClient(session=session)  # type: ignore[arg-type]
    assert client.release_time("PyPI", "requests", "1.0.0") is not None
    assert sleeps == [7.0, osv.MAX_RETRY_AFTER_SECS]
    assert len(session.urls) == 3


def test_retry_after_http_date_and_garbage(sleeps: list[float]) -> None:
    soon = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)
    answers = iter(
        [FakeResponse(503, headers={"Retry-After": soon}), FakeResponse(503, headers={"Retry-After": "x"}), PYPI_OK]
    )
    client = OsvClient(session=FakeSession({"pypi.org": lambda: next(answers)}))  # type: ignore[arg-type]
    client.release_time("PyPI", "requests", "1.0.0")
    assert 25 < sleeps[0] <= 30
    assert sleeps[1] == 2 * osv.RETRY_BACKOFF_SECS


def test_exhausted_retries_do_not_sleep_after_the_last_attempt(sleeps: list[float]) -> None:
    session = FakeSession({"pypi.org": FakeResponse(503, headers={"Retry-After": "30"})})
    client = OsvClient(session=session)  # type: ignore[arg-type]
    with pytest.raises(DataError, match="unreachable"):
        client.release_time("PyPI", "requests", "1.0.0")
    assert len(session.urls) == osv.RETRY_ATTEMPTS
    assert sleeps == [30.0] * (osv.RETRY_ATTEMPTS - 1)


def test_answering_errors_reset_the_unreachable_count() -> None:
    """Two outages, a 403 (the registry answered), two more outages: never three in a row, so no lookup is skipped."""

    def answer(session: FakeSession) -> FakeResponse:
        name = session.urls[-1].split("/")[-3]
        if name == "forbidden":
            return FakeResponse(403)
        raise requests.ConnectionError("down")

    session = FakeSession({})
    session.routes = {"pypi.org": lambda: answer(session)}
    client = OsvClient(session=session)  # type: ignore[arg-type]
    for name in ("down1", "down2", "forbidden", "down3", "down4", "down5"):
        with pytest.raises(DataError) as info:
            client.release_time("PyPI", name, "1")
        assert "skipped" not in str(info.value)
    assert len(session.urls) == 5 * osv.RETRY_ATTEMPTS + 1  # the 403 is not retried
    with pytest.raises(DataError, match="skipped"):  # down3..down5 are three in a row
        client.release_time("PyPI", "down6", "1")


def test_maven_retries_and_backs_off_per_repository(sleeps: list[float]) -> None:
    answers = iter([FakeResponse(429, headers={"Retry-After": "5"}), MAVEN_OK])
    session = FakeSession({"repo1.maven.org": lambda: next(answers)})
    client = OsvClient(session=session)  # type: ignore[arg-type]
    assert client.release_time("Maven", "org.foo:bar", "1.0.0") is not None
    assert sleeps == [5.0]
    assert len(session.urls) == 2


def test_npm_versions_of_a_known_package_still_resolve_after_the_breaker_trips() -> None:
    session = FakeSession({"registry.npmjs.org": NPM_OK})
    client = OsvClient(session=session)  # type: ignore[arg-type]
    client.release_time("npm", "left-pad", "1.0.0")
    client._unreachable["npm"] = osv.REGISTRY_TRIP_AFTER
    assert client.release_time("npm", "left-pad", "1.1.0") == datetime(2026, 2, 2, 3, 4, 5, tzinfo=UTC)
    with pytest.raises(DataError, match="skipped"):
        client.release_time("npm", "other", "1.0.0")
    assert len(session.urls) == 1


def test_cached_failures_raise_a_fresh_error_each_time() -> None:
    client = OsvClient(session=FakeSession({"pypi.org": FakeResponse(403)}))  # type: ignore[arg-type]
    errors = []
    for _ in range(2):
        with pytest.raises(DataError) as info:
            client.release_time("PyPI", "requests", "1.0.0")
        errors.append(info.value)
    assert errors[0] is not errors[1]
    assert str(errors[0]) == str(errors[1])


def test_maven_is_never_skipped_by_the_breaker_and_overflowing_retry_after_is_ignored(sleeps: list[float]) -> None:
    session = FakeSession({"repo1.maven.org": MAVEN_OK})
    client = OsvClient(session=session)  # type: ignore[arg-type]
    client._unreachable["Maven"] = osv.REGISTRY_TRIP_AFTER
    assert client.release_time("Maven", "org.foo:bar", "1.0.0") is not None
    answers = iter([FakeResponse(503, headers={"Retry-After": "Fri, 01 Jan 99999 00:00:00 GMT"}), PYPI_OK])
    client = OsvClient(session=FakeSession({"pypi.org": lambda: next(answers)}))  # type: ignore[arg-type]
    assert client.release_time("PyPI", "requests", "1.0.0") is not None
    assert sleeps == [osv.RETRY_BACKOFF_SECS]
