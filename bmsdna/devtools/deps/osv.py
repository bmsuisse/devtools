"""The network side of `bdt deps advisories`: OSV (advisories), CISA KEV (exploited CVEs) and the registries (release
times). Every failure that makes an answer incomplete raises `DataError`; callers must not turn it into "nothing found".
"""

from __future__ import annotations

import time
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol, cast
from urllib.parse import quote

import requests

from bmsdna.devtools.cli_tools import HTTP_TIMEOUT_SECS
from bmsdna.devtools.deps.versions import Ecosystem

OSV_URL = "https://api.osv.dev"
KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
PYPI_URL = "https://pypi.org/pypi"
NPM_URL = "https://registry.npmjs.org"
CRATES_URL = "https://crates.io/api/v1/crates"
CRATES_USER_AGENT = (
    "bdt (bmsuisse devtools; https://github.com/bmsuisse/devtools)"  # crates.io rejects clients without one
)
NUGET_URL = "https://api.nuget.org/v3/registration5-gz-semver2"
# Where a Gradle dependency can live, in lookup order: the first repository that has the POM gives the release time.
MAVEN_REPOS = (
    "https://repo1.maven.org/maven2",
    "https://dl.google.com/dl/android/maven2",
    "https://plugins.gradle.org/m2",
)
BATCH_SIZE = 500
MAX_PAGES = 100  # backstop: OSV pages hold up to 1000 advisories, no package has anywhere near that many
RETRY_ATTEMPTS = 3
RETRY_BACKOFF_SECS = 1.0
MAX_RETRY_AFTER_SECS = 60.0  # never let a registry park the scan for longer than this
REGISTRY_TRIP_AFTER = 3  # (not Maven: it spans several hosts, one down fallback must not hide Central) consecutive unreachable lookups after which an ecosystem is skipped for the rest of the run

PackageQuery = tuple[Ecosystem, str, str]  # ecosystem, name, version


class DataError(RuntimeError):
    """OSV, KEV or a registry could not be read completely."""


class RegistryUnreachableError(DataError):
    """Every retry against one URL failed (network error, 429 or 5xx)."""


class AdvisorySource(Protocol):
    """What `advisories.scan` needs; `OsvClient` is the real one, tests pass a fake."""

    def query_batch(self, packages: Sequence[PackageQuery]) -> dict[PackageQuery, list[str]]: ...
    def vuln(self, vuln_id: str) -> dict[str, Any]: ...
    def kev_cves(self) -> set[str]: ...
    def release_time(self, ecosystem: Ecosystem, name: str, version: str) -> datetime | None: ...


def _chunks(items: Sequence[Any], size: int) -> Iterator[Sequence[Any]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _parse_time(text: str) -> datetime:
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _retry_delay(response: requests.Response | None, attempt: int) -> float:
    """Linear backoff, or the server's `Retry-After` (seconds or HTTP date, capped) when it sent one."""
    delay = RETRY_BACKOFF_SECS * (attempt + 1)
    stamp = response.headers.get("Retry-After") if response is not None else None
    if stamp:
        try:
            wanted = float(stamp)
        except ValueError:
            try:
                wanted = (parsedate_to_datetime(stamp) - datetime.now(UTC)).total_seconds()
            except TypeError, ValueError, OverflowError:
                wanted = 0.0
        delay = max(delay, wanted)
    return min(delay, MAX_RETRY_AFTER_SECS)


class OsvClient:
    def __init__(self, session: requests.Session | None = None) -> None:
        self._session = session or requests.Session()
        self._vulns: dict[str, dict[str, Any]] = {}
        self._npm_times: dict[str, dict[str, str]] = {}
        # One entry per (ecosystem, name, version): the registries are asked once per run, however many lockfiles lock
        # it. A lookup that failed is remembered too, so a failing registry is not retried for every finding.
        self._release_times: dict[PackageQuery, datetime | str | None] = {}  # a str is the message of a failed lookup
        self._unreachable: dict[str, int] = {}  # consecutive lookups per ecosystem that exhausted their retries

    def _request(self, method: str, url: str, *, allow_404: bool = False, **kwargs: Any) -> Any:
        last: Exception | None = None
        for attempt in range(RETRY_ATTEMPTS):
            response: requests.Response | None = None
            try:
                response = self._session.request(method, url, timeout=HTTP_TIMEOUT_SECS, **kwargs)
            except requests.RequestException as exc:
                last = exc
            else:
                if response.status_code == 404 and allow_404:
                    return None
                if response.status_code in (429, 500, 502, 503, 504):
                    last = DataError(f"HTTP {response.status_code} from {url}")
                elif not response.ok:
                    raise DataError(f"HTTP {response.status_code} from {url}")
                else:
                    try:
                        return response.json()
                    except ValueError as exc:
                        raise DataError(f"{url} returned invalid JSON") from exc
            if attempt + 1 < RETRY_ATTEMPTS:
                time.sleep(_retry_delay(response, attempt))
        raise RegistryUnreachableError(f"{url} unreachable: {last}")

    def query_batch(self, packages: Sequence[PackageQuery]) -> dict[PackageQuery, list[str]]:
        """Advisory ids per (ecosystem, name, version); follows every `next_page_token`."""
        unique = list(dict.fromkeys(packages))
        base = {
            i: {"package": {"ecosystem": eco, "name": name}, "version": version}
            for i, (eco, name, version) in enumerate(unique)
        }
        found: dict[int, list[str]] = {i: [] for i in base}
        seen_tokens: dict[int, set[str]] = {i: set() for i in base}
        pending = dict(base)
        while pending:
            next_pending: dict[int, dict[str, Any]] = {}
            for chunk in _chunks(list(pending), BATCH_SIZE):
                body = {"queries": [pending[i] for i in chunk]}
                payload: dict[str, Any] = self._request("POST", f"{OSV_URL}/v1/querybatch", json=body) or {}
                results = cast("list[dict[str, Any]]", payload.get("results"))
                if not isinstance(results, list) or len(results) != len(chunk):
                    raise DataError("OSV querybatch returned a different number of results than queries")
                for i, result in zip(chunk, results, strict=True):
                    found[i].extend(v["id"] for v in result.get("vulns", []))
                    token = result.get("next_page_token")
                    if token:
                        if token in seen_tokens[i] or len(seen_tokens[i]) >= MAX_PAGES:
                            raise DataError(f"OSV pagination for {unique[i][1]} {unique[i][2]} does not terminate")
                        seen_tokens[i].add(token)
                        next_pending[i] = {**base[i], "page_token": token}
            pending = next_pending
        return {unique[i]: sorted(dict.fromkeys(ids)) for i, ids in found.items()}

    def vuln(self, vuln_id: str) -> dict[str, Any]:
        if vuln_id not in self._vulns:
            record = self._request("GET", f"{OSV_URL}/v1/vulns/{quote(vuln_id, safe='')}")
            if not isinstance(record, dict) or record.get("id") != vuln_id:
                raise DataError(f"OSV returned a malformed record for {vuln_id}")
            self._vulns[vuln_id] = record
        return self._vulns[vuln_id]

    def kev_cves(self) -> set[str]:
        feed = self._request("GET", KEV_URL)
        try:
            return {entry["cveID"].upper() for entry in feed["vulnerabilities"]}
        except (KeyError, TypeError) as exc:
            raise DataError("CISA KEV feed has an unexpected shape") from exc

    def _maven_release_time(self, name: str, version: str) -> datetime | None:
        """`Last-Modified` of the POM in the first Maven repository that has it (the upload time of the release)."""
        group, _, artifact = name.partition(":")
        path = f"{group.replace('.', '/')}/{artifact}/{version}/{artifact}-{version}.pom"
        for repo in MAVEN_REPOS:
            url = f"{repo}/{path}"
            last: Exception | None = None
            for attempt in range(RETRY_ATTEMPTS):
                response: requests.Response | None = None
                try:
                    response = self._session.head(url, timeout=HTTP_TIMEOUT_SECS, allow_redirects=True)
                except requests.RequestException as exc:
                    last = exc
                else:
                    if response.status_code == 404:
                        break  # not in this repository: try the next one
                    if response.status_code in (429, 500, 502, 503, 504):
                        last = DataError(f"HTTP {response.status_code} from {url}")
                    elif not response.ok:
                        raise DataError(f"HTTP {response.status_code} from {url}")
                    else:
                        stamp = response.headers.get("Last-Modified")
                        if not stamp:  # the POM exists, so its age is unreadable data, not "unknown"
                            raise DataError(f"{url} has no Last-Modified header")
                        try:
                            return parsedate_to_datetime(stamp).astimezone(UTC)
                        except (TypeError, ValueError) as exc:
                            raise DataError(f"{url} has an unreadable Last-Modified header {stamp!r}") from exc
                if attempt + 1 < RETRY_ATTEMPTS:
                    time.sleep(_retry_delay(response, attempt))
            else:
                raise RegistryUnreachableError(f"{url} unreachable: {last}")
        return None

    def _crates_release_time(self, name: str, version: str) -> datetime | None:
        """`created_at` of the version on crates.io."""
        url = f"{CRATES_URL}/{quote(name)}/{quote(version)}"
        data = self._request("GET", url, allow_404=True, headers={"User-Agent": CRATES_USER_AGENT})
        if data is None:
            return None
        try:
            return _parse_time(data["version"]["created_at"])
        except (KeyError, TypeError, ValueError) as exc:
            raise DataError(f"{url} has no readable created_at") from exc

    def _nuget_release_time(self, name: str, version: str) -> datetime | None:
        """`published` of the version's registration leaf on nuget.org (ids and versions are lower-cased there)."""
        url = f"{NUGET_URL}/{quote(name.lower())}/{quote(version.lower())}.json"
        data = self._request("GET", url, allow_404=True)
        if data is None:
            return None
        try:
            published = _parse_time(data["published"])
        except (KeyError, TypeError, ValueError) as exc:
            raise DataError(f"{url} has no readable published date") from exc
        # nuget.org reports 1900-01-01 for an unlisted package: its real date is unknown, not 125 years old
        return None if published.year < 2000 else published

    def release_time(self, ecosystem: Ecosystem, name: str, version: str) -> datetime | None:
        """Memoised `_fetch_release_time`: one registry lookup per (ecosystem, name, version) per run, negative results
        and failures included. After `REGISTRY_TRIP_AFTER` consecutive unreachable lookups an ecosystem is skipped."""
        key: PackageQuery = (ecosystem, name, version)
        if key not in self._release_times:
            npm_known = ecosystem == "npm" and name in self._npm_times  # answered from memory, no request needed
            tripped = ecosystem != "Maven" and self._unreachable.get(ecosystem, 0) >= REGISTRY_TRIP_AFTER
            if tripped and not npm_known:
                self._release_times[key] = f"{ecosystem} registry skipped: unreachable earlier in this run"
            else:
                try:
                    self._release_times[key] = self._fetch_release_time(ecosystem, name, version)
                    if not npm_known:
                        self._unreachable[ecosystem] = 0
                except RegistryUnreachableError as exc:
                    self._release_times[key] = str(exc)
                    self._unreachable[ecosystem] = self._unreachable.get(ecosystem, 0) + 1
                except DataError as exc:
                    self._release_times[key] = str(exc)
                    self._unreachable[ecosystem] = 0  # the registry answered, so it is not down
        cached = self._release_times[key]
        if isinstance(cached, str):
            raise DataError(cached)
        return cached

    def _fetch_release_time(self, ecosystem: Ecosystem, name: str, version: str) -> datetime | None:
        """When the version was published: the youngest file for PyPI (uv gates per file), `time[version]` for npm
        (bun's source), `created_at` for crates.io, `published` for NuGet, the POM's `Last-Modified` for Maven. None when the registry doesn't know it (private package)."""
        if ecosystem == "Maven":
            return self._maven_release_time(name, version)
        if ecosystem == "PyPI":
            data = self._request("GET", f"{PYPI_URL}/{quote(name)}/{quote(version)}/json", allow_404=True)
            files = (data or {}).get("urls") or []
            times = [f["upload_time_iso_8601"] for f in files if f.get("upload_time_iso_8601")]
            return max(_parse_time(t) for t in times) if times else None
        if ecosystem == "crates.io":
            return self._crates_release_time(name, version)
        if ecosystem == "NuGet":
            return self._nuget_release_time(name, version)
        if name not in self._npm_times:
            data = self._request("GET", f"{NPM_URL}/{quote(name, safe='@')}", allow_404=True)
            self._npm_times[name] = (data or {}).get("time") or {}
        stamp = self._npm_times[name].get(version)
        return _parse_time(stamp) if stamp else None
