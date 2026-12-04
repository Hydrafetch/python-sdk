from __future__ import annotations

import os
import random
import time
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, Callable, Literal, TypeVar

import httpx

from ._schema import to_json_schema
from .errors import HydrafetchError, HydrafetchTimeout

DEFAULT_BASE_URL = "https://api.hydrafetch.com"
DEFAULT_TIMEOUT = 120.0
DEFAULT_MAX_RETRIES = 2
MAX_RETRY_WAIT = 30
BACKOFF_CAP = 8.0
TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
ACCEPTED = 202
CALL_JOB_TIMEOUT = 330.0
CALL_JOB_POLL = 2.0
_RUNNING = object()

Format = Literal["markdown", "html", "rawHtml", "links", "structured", "summary", "json", "brand"]

__all__ = ["AsyncHydrafetch", "Hydrafetch"]

_Sync = TypeVar("_Sync", bound="Hydrafetch")
_Async = TypeVar("_Async", bound="AsyncHydrafetch")


def _drop_none(d: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def _resolve_key(api_key: str | None) -> str:
    key = api_key or os.environ.get("HYDRAFETCH_API_KEY")
    if not key:
        raise HydrafetchError(
            "No API key. Pass api_key= or set HYDRAFETCH_API_KEY. "
            "Create a key at https://app.hydrafetch.com.",
            code="MISSING_API_KEY",
            status=401,
        )
    return key


def _headers(api_key: str) -> dict[str, str]:
    return {
        "X-API-Key": api_key,
        "content-type": "application/json",
        "accept": "application/json",
        "user-agent": "hydrafetch-python",
    }


def _unwrap(response: httpx.Response) -> Any:
    try:
        payload = response.json()
    except ValueError:
        payload = None

    if response.is_error or (isinstance(payload, dict) and payload.get("success") is False):
        err = payload.get("error") if isinstance(payload, dict) else None
        meta = payload.get("meta") if isinstance(payload, dict) else None
        raise HydrafetchError(
            (err or {}).get("message") or response.text[:300] or response.reason_phrase,
            code=(err or {}).get("code") or f"HTTP_{response.status_code}",
            status=response.status_code,
            request_id=(meta or {}).get("requestId"),
            details=(err or {}).get("details"),
            retry_after=_retry_after(response, (err or {}).get("details")),
        )

    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


def _monitor_changes(changes: Mapping[str, Any]) -> dict[str, Any]:
    body = _drop_none(dict(changes))
    every = body.pop("every", None)
    if every is not None:
        body["schedule"] = {"every": every}
    return body


def _accepted_poll(response: httpx.Response, result: Any) -> str | None:
    if response.status_code == ACCEPTED and isinstance(result, dict) and result.get("poll"):
        return str(result["poll"])
    return None


def _call_job_result(job: Any) -> Any:
    status = job.get("status") if isinstance(job, dict) else None
    if status == "completed":
        result = job.get("result")
        return result["data"] if isinstance(result, dict) and "data" in result else result
    if status == "failed":
        err = job.get("error") or {}
        raise HydrafetchError(
            err.get("message") or "The job failed.",
            code=err.get("code") or "JOB_FAILED",
            status=err.get("status") or 500,
            request_id=job.get("jobId"),
            details=err.get("details"),
        )
    return _RUNNING


def _call_job_timeout(poll: str) -> HydrafetchTimeout:
    return HydrafetchTimeout(
        f"The job did not finish within {CALL_JOB_TIMEOUT:.0f}s; poll {poll} for its result."
    )


def _retry_after(response: httpx.Response, details: Any) -> int | None:
    header = response.headers.get("retry-after", "").strip()
    if header.isdigit():
        return int(header)
    if isinstance(details, dict):
        for key in ("retryAfterSeconds", "retryAfter"):
            value = details.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
    return None


def _idempotency_headers(method: str) -> dict[str, str] | None:
    return {"Idempotency-Key": uuid.uuid4().hex} if method.upper() == "POST" else None


def _backoff(attempt: int) -> float:
    return random.uniform(0, min(BACKOFF_CAP, 0.5 * 2**attempt))


def _retry_wait(err: HydrafetchError, attempt: int) -> float | None:
    if err.retry_after is None:
        return _backoff(attempt)
    return None if err.retry_after > MAX_RETRY_WAIT else float(err.retry_after)


class _Base:
    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        self._api_key = _resolve_key(api_key)
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max_retries
        self.last_request_id: str | None = None

    def _rate_body(
        self,
        rating: str,
        request_id: str | None,
        url: str | None,
        reasons: Iterable[str] | None,
        note: str | None,
    ) -> dict[str, Any]:
        if request_id is None and url is None:
            raise HydrafetchError(
                "Pass request_id or url to say which result you are rating.",
                code="VALIDATION_ERROR",
                status=400,
            )
        return _drop_none(
            {
                "requestId": request_id,
                "url": url,
                "rating": rating,
                "reasons": list(reasons) if reasons is not None else None,
                "note": note,
            }
        )

    def _scrape_body(self, url: str, options: Mapping[str, Any]) -> dict[str, Any]:
        return {"url": url, **_drop_none(options)}

    def _styleguide_params(self, target: str, options: Mapping[str, Any]) -> dict[str, Any]:
        key = "url" if target.lower().startswith(("http://", "https://")) else "domain"
        return {key: target, **_drop_none(options)}

    def _extract_body(
        self, urls: str | Iterable[str], options: Mapping[str, Any]
    ) -> dict[str, Any]:
        url_list = [urls] if isinstance(urls, str) else list(urls)
        body = _drop_none(options)
        if "schema" in body:
            body["schema"] = to_json_schema(body["schema"])
        return {"urls": url_list, **body}

    def _changes_body(
        self, domains: str | Iterable[str], since: str | datetime, options: Mapping[str, Any]
    ) -> dict[str, Any]:
        domain_list = [domains] if isinstance(domains, str) else list(domains)
        when = since.isoformat() if isinstance(since, datetime) else since
        return {"domains": domain_list, "since": when, **_drop_none(options)}

    def _job_id(self, payload: Any, *keys: str) -> str:
        if isinstance(payload, dict):
            for key in (*keys, "id"):
                value = payload.get(key)
                if isinstance(value, str) and value:
                    return value
        raise HydrafetchError("Job accepted but returned no id.", code="NO_JOB_ID", status=502)


class Hydrafetch(_Base):
    def __init__(self, api_key: str | None = None, **kwargs: Any) -> None:
        super().__init__(api_key, **kwargs)
        self._http = httpx.Client(
            base_url=self._base_url, headers=_headers(self._api_key), timeout=self._timeout
        )

    def __enter__(self: _Sync) -> _Sync:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: Mapping[str, Any] | None = None,
    ) -> Any:
        last: HydrafetchError | None = None
        headers = _idempotency_headers(method)
        for attempt in range(self._max_retries + 1):
            try:
                response = self._http.request(
                    method,
                    path,
                    json=json,
                    params=_drop_none(params or {}) or None,
                    headers=headers,
                )
            except httpx.TimeoutException as exc:
                raise HydrafetchTimeout(
                    f"Request to {path} exceeded {self._timeout}s. Raise timeout=, "
                    "or use the crawl and batch job endpoints for long work."
                ) from exc
            except httpx.TransportError:
                if attempt == self._max_retries:
                    raise
                time.sleep(_backoff(attempt))
                continue

            self.last_request_id = response.headers.get("x-request-id") or self.last_request_id
            try:
                result = _unwrap(response)
            except HydrafetchError as err:
                wait = _retry_wait(err, attempt)
                if not err.is_retryable or attempt == self._max_retries or wait is None:
                    raise
                last = err
                time.sleep(wait)
                continue
            poll = _accepted_poll(response, result)
            return self._follow_call_job(poll) if poll else result
        raise last or HydrafetchError("Request failed")

    def _follow_call_job(self, poll: str) -> Any:
        deadline = time.monotonic() + CALL_JOB_TIMEOUT
        while True:
            time.sleep(CALL_JOB_POLL)
            result = _call_job_result(self._request("GET", poll))
            if result is not _RUNNING:
                return result
            if time.monotonic() + CALL_JOB_POLL > deadline:
                raise _call_job_timeout(poll)

    def scrape(self, url: str, **options: Any) -> dict[str, Any]:
        return self._request("POST", "/v1/web/scrape", json=self._scrape_body(url, options))

    def rate_result(
        self,
        rating: str,
        *,
        request_id: str | None = None,
        url: str | None = None,
        reasons: Iterable[str] | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        body = self._rate_body(rating, request_id, url, reasons, note)
        return self._request("POST", "/v1/web/feedback", json=body)

    def map(self, url: str, **options: Any) -> dict[str, Any]:
        return self._request("POST", "/v1/web/map", json=self._scrape_body(url, options))

    def search(self, query: str, **options: Any) -> dict[str, Any]:
        return self._request("POST", "/v1/web/search", json={"query": query, **_drop_none(options)})

    def news(self, query: str, **options: Any) -> dict[str, Any]:
        return self._request("POST", "/v1/web/news", json={"query": query, **_drop_none(options)})

    def search_jobs(self, query: str, **options: Any) -> list[dict[str, Any]]:
        return self._request(
            "POST", "/v1/web/index/jobs/search", json={"query": query, **_drop_none(options)}
        )

    def hiring_changes(
        self, domains: str | Iterable[str], since: str | datetime, **options: Any
    ) -> list[dict[str, Any]]:
        return self._request(
            "POST", "/v1/web/index/jobs/changes", json=self._changes_body(domains, since, options)
        )

    def enrich_company(
        self, domain: str | None = None, *, linkedin: str | None = None
    ) -> dict[str, Any] | None:
        return self._request(
            "GET", "/v1/web/companies/enrich", params={"domain": domain, "linkedin": linkedin}
        )

    def search_companies(self, **filters: Any) -> dict[str, Any]:
        return self._request("POST", "/v1/web/companies/search", json=_drop_none(filters))

    def resolve_company(self, name: str, **hints: Any) -> list[dict[str, Any]]:
        data = self._request(
            "POST", "/v1/web/companies/resolve", json={"name": name, **_drop_none(hints)}
        )
        return data["candidates"]

    def search_investors(self, **filters: Any) -> dict[str, Any]:
        return self._request("POST", "/v1/web/investors/search", json=_drop_none(filters))

    def get_investor(self, investor_id: str) -> dict[str, Any] | None:
        return self._request("GET", f"/v1/web/investors/{investor_id}")

    def investor_portfolio(
        self, investor_id: str, *, cursor: str | None = None, limit: int | None = None
    ) -> dict[str, Any] | None:
        return self._request(
            "GET",
            f"/v1/web/investors/{investor_id}/portfolio",
            params={"cursor": cursor, "limit": limit},
        )

    def extract(self, urls: str | Iterable[str], **options: Any) -> Any:
        return self._request("POST", "/v1/web/extract", json=self._extract_body(urls, options))

    def brand(self, domain: str) -> dict[str, Any]:
        return self._request("GET", "/v1/web/brand", params={"domain": domain})

    def logo(self, domain: str, **options: Any) -> dict[str, Any]:
        return self._request("GET", "/v1/web/brand/logo", params={"domain": domain, **options})

    def styleguide(self, domain_or_url: str, **options: Any) -> dict[str, Any]:
        return self._request(
            "GET", "/v1/web/styleguide", params=self._styleguide_params(domain_or_url, options)
        )

    def screenshot(self, url: str, **options: Any) -> dict[str, Any]:
        return self._request("POST", "/v1/web/screenshot", json=self._scrape_body(url, options))

    def images(self, url: str, **options: Any) -> dict[str, Any]:
        return self._request("POST", "/v1/web/images", json=self._scrape_body(url, options))

    def links(self, url: str, **options: Any) -> dict[str, Any]:
        return self._request("POST", "/v1/web/links", json=self._scrape_body(url, options))

    def start_crawl(self, url: str, **options: Any) -> str:
        payload = self._request("POST", "/v1/web/crawl", json=self._scrape_body(url, options))
        return self._job_id(payload, "crawlId")

    def crawl_status(
        self, crawl_id: str, *, offset: int | None = None, limit: int | None = None
    ) -> dict[str, Any]:
        return self._request(
            "GET", f"/v1/web/crawl/{crawl_id}", params={"offset": offset, "limit": limit}
        )

    def start_batch(self, urls: Iterable[str], **options: Any) -> str:
        return self.submit_batch(urls, **options)["batchId"]

    def submit_batch(self, urls: Iterable[str], **options: Any) -> dict[str, Any]:
        payload = self._request(
            "POST", "/v1/web/batch", json={"urls": list(urls), **_drop_none(options)}
        )
        return {**payload, "batchId": self._job_id(payload, "batchId")}

    def batch_status(
        self, batch_id: str, *, offset: int | None = None, limit: int | None = None
    ) -> dict[str, Any]:
        return self._request(
            "GET", f"/v1/web/batch/{batch_id}", params={"offset": offset, "limit": limit}
        )

    def cancel_crawl(self, crawl_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/v1/web/crawl/{crawl_id}")

    def cancel_batch(self, batch_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/v1/web/batch/{batch_id}")

    def create_monitor(
        self, name: str, targets: Iterable[Mapping[str, Any]], *, every: str, **options: Any
    ) -> dict[str, Any]:
        body = {"name": name, "schedule": {"every": every}, "targets": list(targets)}
        return self._request("POST", "/v1/web/monitors", json={**body, **_drop_none(options)})

    def list_monitors(self, *, limit: int | None = None, offset: int | None = None) -> list[Any]:
        return self._request("GET", "/v1/web/monitors", params={"limit": limit, "offset": offset})

    def get_monitor(self, monitor_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/web/monitors/{monitor_id}")

    def update_monitor(self, monitor_id: str, **changes: Any) -> dict[str, Any]:
        return self._request(
            "PATCH", f"/v1/web/monitors/{monitor_id}", json=_monitor_changes(changes)
        )

    def delete_monitor(self, monitor_id: str) -> None:
        self._request("DELETE", f"/v1/web/monitors/{monitor_id}")

    def run_monitor(self, monitor_id: str) -> dict[str, Any]:
        return self._request("POST", f"/v1/web/monitors/{monitor_id}/run")

    def list_monitor_checks(
        self, monitor_id: str, *, limit: int | None = None, offset: int | None = None
    ) -> list[Any]:
        return self._request(
            "GET",
            f"/v1/web/monitors/{monitor_id}/checks",
            params={"limit": limit, "offset": offset},
        )

    def get_monitor_check(self, monitor_id: str, check_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/web/monitors/{monitor_id}/checks/{check_id}")

    def crawl(
        self,
        url: str,
        *,
        poll_interval: float = 2.0,
        job_timeout: float = 300.0,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        **options: Any,
    ) -> dict[str, Any]:
        crawl_id = self.start_crawl(url, **options)
        return self._wait(
            lambda **page: self.crawl_status(crawl_id, **page),
            poll_interval,
            job_timeout,
            on_progress,
        )

    def batch(
        self,
        urls: Iterable[str],
        *,
        poll_interval: float = 2.0,
        job_timeout: float = 300.0,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        **options: Any,
    ) -> dict[str, Any]:
        batch_id = self.start_batch(urls, **options)
        return self._wait(
            lambda **page: self.batch_status(batch_id, **page),
            poll_interval,
            job_timeout,
            on_progress,
        )

    def _wait(
        self,
        status: Callable[..., dict[str, Any]],
        interval: float,
        job_timeout: float,
        on_progress: Callable[[dict[str, Any]], None] | None,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + job_timeout
        while True:
            job = status(limit=0)
            if on_progress:
                on_progress(job)
            if str(job.get("status")) in TERMINAL_STATUSES:
                return self._every_page(status)
            if time.monotonic() + interval > deadline:
                raise HydrafetchTimeout(
                    f"Job did not finish within {job_timeout}s. It is still running "
                    "server-side; poll its status directly, or pass a webhook."
                )
            time.sleep(interval)

    def _every_page(self, status: Callable[..., dict[str, Any]]) -> dict[str, Any]:
        pages: list[Any] = []
        offset = 0
        while True:
            job = status(offset=offset)
            pages.extend(job.get("pages") or [])
            following = job.get("nextOffset")
            if not isinstance(following, int) or following <= offset:
                return {**job, "pages": pages, "offset": 0, "nextOffset": None}
            offset = following


class AsyncHydrafetch(_Base):
    def __init__(self, api_key: str | None = None, **kwargs: Any) -> None:
        super().__init__(api_key, **kwargs)
        self._http = httpx.AsyncClient(
            base_url=self._base_url, headers=_headers(self._api_key), timeout=self._timeout
        )

    async def __aenter__(self: _Async) -> _Async:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: Mapping[str, Any] | None = None,
    ) -> Any:
        import asyncio

        last: HydrafetchError | None = None
        headers = _idempotency_headers(method)
        for attempt in range(self._max_retries + 1):
            try:
                response = await self._http.request(
                    method,
                    path,
                    json=json,
                    params=_drop_none(params or {}) or None,
                    headers=headers,
                )
            except httpx.TimeoutException as exc:
                raise HydrafetchTimeout(
                    f"Request to {path} exceeded {self._timeout}s. Raise timeout=, "
                    "or use the crawl and batch job endpoints for long work."
                ) from exc
            except httpx.TransportError:
                if attempt == self._max_retries:
                    raise
                await asyncio.sleep(_backoff(attempt))
                continue

            self.last_request_id = response.headers.get("x-request-id") or self.last_request_id
            try:
                result = _unwrap(response)
            except HydrafetchError as err:
                wait = _retry_wait(err, attempt)
                if not err.is_retryable or attempt == self._max_retries or wait is None:
                    raise
                last = err
                await asyncio.sleep(wait)
                continue
            poll = _accepted_poll(response, result)
            return await self._follow_call_job(poll) if poll else result
        raise last or HydrafetchError("Request failed")

    async def _follow_call_job(self, poll: str) -> Any:
        import asyncio

        deadline = time.monotonic() + CALL_JOB_TIMEOUT
        while True:
            await asyncio.sleep(CALL_JOB_POLL)
            result = _call_job_result(await self._request("GET", poll))
            if result is not _RUNNING:
                return result
            if time.monotonic() + CALL_JOB_POLL > deadline:
                raise _call_job_timeout(poll)

    async def scrape(self, url: str, **options: Any) -> dict[str, Any]:
        return await self._request("POST", "/v1/web/scrape", json=self._scrape_body(url, options))

    async def rate_result(
        self,
        rating: str,
        *,
        request_id: str | None = None,
        url: str | None = None,
        reasons: Iterable[str] | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        body = self._rate_body(rating, request_id, url, reasons, note)
        return await self._request("POST", "/v1/web/feedback", json=body)

    async def map(self, url: str, **options: Any) -> dict[str, Any]:
        return await self._request("POST", "/v1/web/map", json=self._scrape_body(url, options))

    async def search(self, query: str, **options: Any) -> dict[str, Any]:
        return await self._request(
            "POST", "/v1/web/search", json={"query": query, **_drop_none(options)}
        )

    async def news(self, query: str, **options: Any) -> dict[str, Any]:
        return await self._request(
            "POST", "/v1/web/news", json={"query": query, **_drop_none(options)}
        )

    async def search_jobs(self, query: str, **options: Any) -> list[dict[str, Any]]:
        return await self._request(
            "POST", "/v1/web/index/jobs/search", json={"query": query, **_drop_none(options)}
        )

    async def hiring_changes(
        self, domains: str | Iterable[str], since: str | datetime, **options: Any
    ) -> list[dict[str, Any]]:
        return await self._request(
            "POST", "/v1/web/index/jobs/changes", json=self._changes_body(domains, since, options)
        )

    async def enrich_company(
        self, domain: str | None = None, *, linkedin: str | None = None
    ) -> dict[str, Any] | None:
        return await self._request(
            "GET", "/v1/web/companies/enrich", params={"domain": domain, "linkedin": linkedin}
        )

    async def search_companies(self, **filters: Any) -> dict[str, Any]:
        return await self._request("POST", "/v1/web/companies/search", json=_drop_none(filters))

    async def resolve_company(self, name: str, **hints: Any) -> list[dict[str, Any]]:
        data = await self._request(
            "POST", "/v1/web/companies/resolve", json={"name": name, **_drop_none(hints)}
        )
        return data["candidates"]

    async def search_investors(self, **filters: Any) -> dict[str, Any]:
        return await self._request("POST", "/v1/web/investors/search", json=_drop_none(filters))

    async def get_investor(self, investor_id: str) -> dict[str, Any] | None:
        return await self._request("GET", f"/v1/web/investors/{investor_id}")

    async def investor_portfolio(
        self, investor_id: str, *, cursor: str | None = None, limit: int | None = None
    ) -> dict[str, Any] | None:
        return await self._request(
            "GET",
            f"/v1/web/investors/{investor_id}/portfolio",
            params={"cursor": cursor, "limit": limit},
        )

    async def extract(self, urls: str | Iterable[str], **options: Any) -> Any:
        return await self._request(
            "POST", "/v1/web/extract", json=self._extract_body(urls, options)
        )

    async def brand(self, domain: str) -> dict[str, Any]:
        return await self._request("GET", "/v1/web/brand", params={"domain": domain})

    async def logo(self, domain: str, **options: Any) -> dict[str, Any]:
        return await self._request(
            "GET", "/v1/web/brand/logo", params={"domain": domain, **options}
        )

    async def styleguide(self, domain_or_url: str, **options: Any) -> dict[str, Any]:
        return await self._request(
            "GET", "/v1/web/styleguide", params=self._styleguide_params(domain_or_url, options)
        )

    async def screenshot(self, url: str, **options: Any) -> dict[str, Any]:
        return await self._request(
            "POST", "/v1/web/screenshot", json=self._scrape_body(url, options)
        )

    async def images(self, url: str, **options: Any) -> dict[str, Any]:
        return await self._request("POST", "/v1/web/images", json=self._scrape_body(url, options))

    async def links(self, url: str, **options: Any) -> dict[str, Any]:
        return await self._request("POST", "/v1/web/links", json=self._scrape_body(url, options))

    async def start_crawl(self, url: str, **options: Any) -> str:
        payload = await self._request("POST", "/v1/web/crawl", json=self._scrape_body(url, options))
        return self._job_id(payload, "crawlId")

    async def crawl_status(
        self, crawl_id: str, *, offset: int | None = None, limit: int | None = None
    ) -> dict[str, Any]:
        return await self._request(
            "GET", f"/v1/web/crawl/{crawl_id}", params={"offset": offset, "limit": limit}
        )

    async def start_batch(self, urls: Iterable[str], **options: Any) -> str:
        return (await self.submit_batch(urls, **options))["batchId"]

    async def submit_batch(self, urls: Iterable[str], **options: Any) -> dict[str, Any]:
        payload = await self._request(
            "POST", "/v1/web/batch", json={"urls": list(urls), **_drop_none(options)}
        )
        return {**payload, "batchId": self._job_id(payload, "batchId")}

    async def batch_status(
        self, batch_id: str, *, offset: int | None = None, limit: int | None = None
    ) -> dict[str, Any]:
        return await self._request(
            "GET", f"/v1/web/batch/{batch_id}", params={"offset": offset, "limit": limit}
        )

    async def cancel_crawl(self, crawl_id: str) -> dict[str, Any]:
        return await self._request("DELETE", f"/v1/web/crawl/{crawl_id}")

    async def cancel_batch(self, batch_id: str) -> dict[str, Any]:
        return await self._request("DELETE", f"/v1/web/batch/{batch_id}")

    async def create_monitor(
        self, name: str, targets: Iterable[Mapping[str, Any]], *, every: str, **options: Any
    ) -> dict[str, Any]:
        body = {"name": name, "schedule": {"every": every}, "targets": list(targets)}
        return await self._request("POST", "/v1/web/monitors", json={**body, **_drop_none(options)})

    async def list_monitors(
        self, *, limit: int | None = None, offset: int | None = None
    ) -> list[Any]:
        return await self._request(
            "GET", "/v1/web/monitors", params={"limit": limit, "offset": offset}
        )

    async def get_monitor(self, monitor_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/v1/web/monitors/{monitor_id}")

    async def update_monitor(self, monitor_id: str, **changes: Any) -> dict[str, Any]:
        return await self._request(
            "PATCH", f"/v1/web/monitors/{monitor_id}", json=_monitor_changes(changes)
        )

    async def delete_monitor(self, monitor_id: str) -> None:
        await self._request("DELETE", f"/v1/web/monitors/{monitor_id}")

    async def run_monitor(self, monitor_id: str) -> dict[str, Any]:
        return await self._request("POST", f"/v1/web/monitors/{monitor_id}/run")

    async def list_monitor_checks(
        self, monitor_id: str, *, limit: int | None = None, offset: int | None = None
    ) -> list[Any]:
        return await self._request(
            "GET",
            f"/v1/web/monitors/{monitor_id}/checks",
            params={"limit": limit, "offset": offset},
        )

    async def get_monitor_check(self, monitor_id: str, check_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/v1/web/monitors/{monitor_id}/checks/{check_id}")
