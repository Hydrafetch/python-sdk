from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

import httpx
import pytest
from pydantic import BaseModel

from hydrafetch import AsyncHydrafetch, Hydrafetch, HydrafetchError, HydrafetchTimeout


def make_client(handler, **kwargs: Any) -> Hydrafetch:
    kwargs.setdefault("max_retries", 0)
    client = Hydrafetch(api_key="hf_test", **kwargs)
    client._http = httpx.Client(
        base_url="https://api.hydrafetch.com",
        headers=client._http.headers,
        transport=httpx.MockTransport(handler),
    )
    return client


def _recording_client() -> tuple[Hydrafetch, list[dict[str, Any]]]:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"success": True, "data": {"results": []}})

    return make_client(handler), seen


def ok(body: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=body)


class Recorder:
    def __init__(self, body: Any, status: int = 200) -> None:
        self.body = body
        self.status = status
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return ok(self.body, self.status)

    @property
    def last(self) -> httpx.Request:
        return self.requests[-1]

    def json_body(self) -> dict[str, Any]:
        return json.loads(self.last.content or b"{}")


class TestAuth:
    def test_sends_x_api_key_and_never_a_bearer_token(self) -> None:
        rec = Recorder({"success": True, "data": {}})
        make_client(rec).scrape("https://example.com")
        assert rec.last.headers["x-api-key"] == "hf_test"
        assert "authorization" not in rec.last.headers

    def test_raises_at_construction_when_no_key_is_available(self, monkeypatch) -> None:
        monkeypatch.delenv("HYDRAFETCH_API_KEY", raising=False)
        with pytest.raises(HydrafetchError) as exc:
            Hydrafetch()
        assert exc.value.code == "MISSING_API_KEY"

    def test_reads_the_key_from_the_environment(self, monkeypatch) -> None:
        monkeypatch.setenv("HYDRAFETCH_API_KEY", "hf_from_env")
        assert Hydrafetch()._api_key == "hf_from_env"


class TestRequestShaping:
    def test_unwraps_the_data_envelope(self) -> None:
        rec = Recorder({"success": True, "data": {"markdown": "# hi"}})
        assert make_client(rec).scrape("https://example.com")["markdown"] == "# hi"

    def test_options_ride_alongside_the_url(self) -> None:
        rec = Recorder({"success": True, "data": {}})
        make_client(rec).scrape("https://example.com", formats=["markdown"], preferStructure=True)
        assert rec.json_body() == {
            "url": "https://example.com",
            "formats": ["markdown"],
            "preferStructure": True,
        }

    def test_a_single_extract_url_becomes_a_list(self) -> None:
        rec = Recorder({"success": True, "data": {}})
        make_client(rec).extract("https://example.com", prompt="price")
        assert rec.json_body()["urls"] == ["https://example.com"]

    def test_none_valued_options_are_dropped_rather_than_sent_as_null(self) -> None:
        rec = Recorder({"success": True, "data": {}})
        make_client(rec).scrape("https://example.com", timeout=None, blockAds=True)
        assert rec.json_body() == {"url": "https://example.com", "blockAds": True}

    def test_brand_lookups_use_query_parameters_not_a_body(self) -> None:
        rec = Recorder({"success": True, "data": {}})
        make_client(rec).logo("stripe.com", theme="dark")
        assert rec.last.url.params["domain"] == "stripe.com"
        assert rec.last.url.params["theme"] == "dark"
        assert not rec.last.content

    def test_styleguide_reads_a_domain_or_one_page(self) -> None:
        rec = Recorder({"success": True, "data": {}})
        hf = make_client(rec)
        hf.styleguide("stripe.com")
        assert rec.last.url.params["domain"] == "stripe.com"
        hf.styleguide("https://stripe.com/pricing", maxAge=0)
        assert rec.last.url.params["url"] == "https://stripe.com/pricing"
        assert rec.last.url.params["maxAge"] == "0"
        assert "domain" not in rec.last.url.params


class TestErrors:
    def test_surfaces_code_status_and_request_id(self) -> None:
        rec = Recorder(
            {
                "success": False,
                "error": {"code": "UNAUTHORIZED", "message": "Invalid API key"},
                "meta": {"requestId": "abc"},
            },
            401,
        )
        with pytest.raises(HydrafetchError) as exc:
            make_client(rec).scrape("https://example.com")
        assert (exc.value.code, exc.value.status, exc.value.request_id) == (
            "UNAUTHORIZED",
            401,
            "abc",
        )

    @pytest.mark.parametrize(
        "status,flag",
        [
            (401, "is_auth"),
            (402, "is_out_of_credits"),
            (422, "is_invalid_request"),
            (429, "is_retryable"),
            (503, "is_retryable"),
        ],
    )
    def test_classifies_statuses_so_callers_need_not_memorise_them(self, status, flag) -> None:
        rec = Recorder({"success": False, "error": {"message": "x"}}, status)
        with pytest.raises(HydrafetchError) as exc:
            make_client(rec).scrape("https://example.com")
        assert getattr(exc.value, flag) is True

    def test_does_not_retry_a_validation_failure(self) -> None:
        rec = Recorder({"success": False, "error": {"message": "bad url"}}, 422)
        with pytest.raises(HydrafetchError):
            make_client(rec, max_retries=3).scrape("nope")
        assert len(rec.requests) == 1

    def test_retries_a_503_then_returns_the_success(self) -> None:
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] < 3:
                return ok({"success": False, "error": {"message": "upstream"}}, 503)
            return ok({"success": True, "data": {"markdown": "ok"}})

        out = make_client(handler, max_retries=3).scrape("https://example.com")
        assert out["markdown"] == "ok"
        assert calls["n"] == 3

    def test_waits_for_the_retry_after_header(self, monkeypatch: pytest.MonkeyPatch) -> None:
        slept: list[float] = []
        monkeypatch.setattr("hydrafetch._client.time.sleep", slept.append)
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(
                    429,
                    headers={"Retry-After": "7"},
                    json={"success": False, "error": {"message": "slow"}},
                )
            return ok({"success": True, "data": {"markdown": "ok"}})

        assert make_client(handler, max_retries=2).scrape("https://example.com")["markdown"] == "ok"
        assert slept == [7.0]

    def test_returns_at_once_when_asked_to_wait_too_long(self) -> None:
        rec = Recorder(
            {
                "success": False,
                "error": {"message": "later", "details": {"retryAfterSeconds": 900}},
            },
            503,
        )
        with pytest.raises(HydrafetchError) as caught:
            make_client(rec, max_retries=3).scrape("https://example.com")
        assert caught.value.retry_after == 900
        assert len(rec.requests) == 1

    def test_retries_a_dropped_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("hydrafetch._client.time.sleep", lambda _s: None)
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                raise httpx.ConnectError("reset", request=request)
            return ok({"success": True, "data": {"markdown": "ok"}})

        assert make_client(handler, max_retries=2).scrape("https://example.com")["markdown"] == "ok"

    def test_reuses_one_idempotency_key_across_retries(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("hydrafetch._client.time.sleep", lambda _s: None)
        keys: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            keys.append(request.headers["idempotency-key"])
            if len(keys) == 1:
                return ok({"success": False, "error": {"message": "busy"}}, 503)
            return ok({"success": True, "data": {"markdown": "ok"}})

        client = make_client(handler, max_retries=2)
        client.scrape("https://example.com")
        client.scrape("https://example.com")
        assert keys[0] == keys[1]
        assert keys[1] != keys[2]


class TestJobs:
    def test_submit_batch_says_which_urls_were_skipped(self) -> None:
        rec = Recorder({"batchId": "b_1", "status": "queued", "invalidUrls": ["htps//a"]}, 201)
        accepted = make_client(rec).submit_batch(["https://a.example", "htps//a"])
        assert (accepted["batchId"], accepted["invalidUrls"]) == ("b_1", ["htps//a"])

    def test_cancels_a_crawl_or_batch_with_a_delete_on_its_id(self) -> None:
        rec = Recorder({"success": True, "data": {"status": "cancelled"}})
        client = make_client(rec)
        results = [client.cancel_crawl("c_1"), client.cancel_batch("b_1")]
        assert [r["status"] for r in results] == ["cancelled", "cancelled"]
        assert [(r.method, r.url.path) for r in rec.requests] == [
            ("DELETE", "/v1/web/crawl/c_1"),
            ("DELETE", "/v1/web/batch/b_1"),
        ]

    def test_reads_batch_id_from_the_top_level_not_from_data(self) -> None:
        rec = Recorder({"batchId": "b_1", "status": "pending"}, 201)
        assert make_client(rec).start_batch(["https://a.example"]) == "b_1"

    def test_per_page_options_nest_under_scrape_options(self) -> None:
        rec = Recorder({"batchId": "b_1"}, 201)
        make_client(rec).start_batch(["https://a.example"], scrapeOptions={"formats": ["markdown"]})
        body = rec.json_body()
        assert body["scrapeOptions"] == {"formats": ["markdown"]}
        assert "formats" not in body

    def test_polls_progress_only_then_collects_every_page(self) -> None:
        statuses = iter(["pending", "running", "completed"])
        pages_at = {"0": (["a", "b"], 2), "2": (["c"], None)}
        reads: list[dict[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if "/batch/" not in request.url.path:
                return ok({"batchId": "b_1"}, 201)
            query = dict(request.url.params)
            reads.append(query)
            if query.get("limit") == "0":
                state = next(statuses, "completed")
                return ok({"success": True, "data": {"status": state, "pages": []}})
            pages, following = pages_at[query.get("offset", "0")]
            body = {"status": "completed", "pages": pages, "nextOffset": following}
            return ok({"success": True, "data": body})

        seen: list[str] = []
        job = make_client(handler).batch(
            ["https://a.example"],
            poll_interval=0.001,
            on_progress=lambda j: seen.append(j["status"]),
        )
        assert job["pages"] == ["a", "b", "c"]
        assert job["nextOffset"] is None
        assert seen == ["pending", "running", "completed"]
        assert [r.get("limit") for r in reads[:3]] == ["0", "0", "0"]
        assert [r.get("offset") for r in reads[3:]] == ["0", "2"]

    def test_status_passes_paging_through(self) -> None:
        rec = Recorder({"success": True, "data": {"status": "running", "pages": []}})
        make_client(rec).crawl_status("c_1", offset=500, limit=100)
        assert dict(rec.last.url.params) == {"offset": "500", "limit": "100"}

    def test_times_out_rather_than_polling_forever(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if "/batch/" in request.url.path:
                return ok({"success": True, "data": {"status": "running"}})
            return ok({"batchId": "b_1"}, 201)

        with pytest.raises(HydrafetchTimeout):
            make_client(handler).batch(
                ["https://a.example"], poll_interval=0.001, job_timeout=0.005
            )


class TestAsyncClient:
    async def test_mirrors_the_sync_surface(self) -> None:
        rec = Recorder({"success": True, "data": {"markdown": "# async"}})
        client = AsyncHydrafetch(api_key="hf_test", max_retries=0)
        client._http = httpx.AsyncClient(
            base_url="https://api.hydrafetch.com",
            headers=client._http.headers,
            transport=httpx.MockTransport(rec),
        )
        async with client:
            out = await client.scrape("https://example.com")
        assert out["markdown"] == "# async"
        assert rec.last.headers["x-api-key"] == "hf_test"


def test_extract_accepts_a_pydantic_model_and_inlines_nested_ones():
    class Address(BaseModel):
        city: str

    class Person(BaseModel):
        name: str
        home: Address

    client, seen = _recording_client()
    client.extract("https://example.com", schema=Person)

    schema = seen[0]["schema"]
    assert schema["properties"]["name"]["type"] == "string"
    assert schema["properties"]["home"]["properties"]["city"]["type"] == "string"
    assert "$defs" not in schema and "$ref" not in str(schema)


def test_extract_still_takes_plain_json_schema():
    client, seen = _recording_client()
    plain = {"type": "object", "properties": {"name": {"type": "string"}}}
    client.extract("https://example.com", schema=plain)
    assert seen[0]["schema"] == plain


class Node(BaseModel):
    child: Optional[Node] = None


def test_extract_rejects_a_recursive_model_rather_than_sending_a_ref():
    client, _ = _recording_client()
    with pytest.raises(HydrafetchError) as err:
        client.extract("https://example.com", schema=Node)
    assert err.value.code == "SCHEMA_CONVERSION_FAILED"


def test_rate_result_posts_the_rating_for_the_last_request() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/v1/web/feedback":
            return ok({"success": True, "data": {"id": "f1", "requestId": "r1", "rating": "bad"}})
        return httpx.Response(
            200, json={"success": True, "data": {}}, headers={"x-request-id": "r1"}
        )

    client = make_client(handler)
    client.scrape("https://a.com")
    assert client.last_request_id == "r1"

    out = client.rate_result(
        "bad", request_id=client.last_request_id, reasons=["missing_content"], note="no prices"
    )

    assert out == {"id": "f1", "requestId": "r1", "rating": "bad"}
    assert json.loads(seen[-1].content) == {
        "requestId": "r1",
        "rating": "bad",
        "reasons": ["missing_content"],
        "note": "no prices",
    }


def test_rate_result_can_rate_by_url_and_needs_a_target() -> None:
    rec = Recorder({"success": True, "data": {"id": "f2", "requestId": "r2", "rating": "good"}})
    client = make_client(rec)
    client.rate_result("good", url="https://a.com")
    assert json.loads(rec.last.content) == {"url": "https://a.com", "rating": "good"}
    with pytest.raises(HydrafetchError):
        client.rate_result("good")


def test_search_jobs_posts_the_query_and_returns_the_list() -> None:
    job = {"title": "Data Engineer", "domain": "acme.com", "board": "greenhouse"}
    rec = Recorder({"success": True, "data": [job]})
    client = make_client(rec)
    jobs = client.search_jobs("data engineer", location="Berlin", limit=20, remoteOnly=None)
    assert jobs == [job]
    assert rec.last.url.path == "/v1/web/index/jobs/search"
    assert json.loads(rec.last.content) == {
        "query": "data engineer",
        "location": "Berlin",
        "limit": 20,
    }


def test_hiring_changes_takes_one_domain_or_many_and_a_datetime() -> None:
    rec = Recorder({"success": True, "data": []})
    client = make_client(rec)
    client.hiring_changes("stripe.com", datetime(2026, 10, 1, tzinfo=timezone.utc))
    assert rec.last.url.path == "/v1/web/index/jobs/changes"
    assert json.loads(rec.last.content) == {
        "domains": ["stripe.com"],
        "since": "2026-10-01T00:00:00+00:00",
    }
    client.hiring_changes(["a.com", "b.com"], "2026-10-01", includeDescriptions=True)
    assert json.loads(rec.last.content) == {
        "domains": ["a.com", "b.com"],
        "since": "2026-10-01",
        "includeDescriptions": True,
    }


def test_news_posts_the_query_and_window() -> None:
    found = {"query": "acme raises", "status": "ok", "results": [{"title": "Acme raises $10M"}]}
    rec = Recorder({"success": True, "data": found})
    client = make_client(rec)
    out = client.news("acme raises", timeRange="day", limit=5, country=None)
    assert out == found
    assert rec.last.url.path == "/v1/web/news"
    assert json.loads(rec.last.content) == {"query": "acme raises", "timeRange": "day", "limit": 5}


ACCEPTED_BODY = {"jobId": "j-1", "status": "running", "poll": "/v1/web/jobs/j-1"}


def test_a_202_is_followed_until_the_job_completes(monkeypatch) -> None:
    monkeypatch.setattr("hydrafetch._client.CALL_JOB_POLL", 0)
    polls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/web/scrape":
            return ok(ACCEPTED_BODY, 202)
        polls.append(request.url.path)
        if len(polls) < 2:
            return ok({"jobId": "j-1", "status": "running"})
        return ok({"jobId": "j-1", "status": "completed", "result": {"data": {"markdown": "# Hi"}}})

    page = make_client(handler).scrape("https://example.com")

    assert page == {"markdown": "# Hi"}
    assert polls == ["/v1/web/jobs/j-1", "/v1/web/jobs/j-1"]


def test_a_failed_job_raises_the_error_the_call_would_have(monkeypatch) -> None:
    monkeypatch.setattr("hydrafetch._client.CALL_JOB_POLL", 0)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/web/search":
            return ok(ACCEPTED_BODY, 202)
        return ok(
            {
                "jobId": "j-1",
                "status": "failed",
                "error": {"code": "SERVICE_UNAVAILABLE", "message": "walled", "status": 503},
            }
        )

    with pytest.raises(HydrafetchError) as caught:
        make_client(handler).search("q")
    assert caught.value.code == "SERVICE_UNAVAILABLE"
    assert caught.value.status == 503


async def test_the_async_client_follows_a_202_too(monkeypatch) -> None:
    monkeypatch.setattr("hydrafetch._client.CALL_JOB_POLL", 0)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/web/map":
            return ok(ACCEPTED_BODY, 202)
        return ok({"jobId": "j-1", "status": "completed", "result": {"data": {"count": 3}}})

    client = AsyncHydrafetch(api_key="hf_test", max_retries=0)
    client._http = httpx.AsyncClient(
        base_url="https://api.hydrafetch.com", transport=httpx.MockTransport(handler)
    )
    assert await client.map("https://example.com") == {"count": 3}


class TestMonitors:
    def test_creates_a_monitor_with_its_schedule_targets_and_goal(self) -> None:
        rec = Recorder({"success": True, "data": {"id": "mon_1"}}, 201)
        out = make_client(rec).create_monitor(
            "Pricing",
            [{"type": "pages", "urls": ["https://acme.com/pricing"], "goal": "the price drops"}],
            every="1h",
            email="daily",
        )
        assert out == {"id": "mon_1"}
        assert (rec.last.method, rec.last.url.path) == ("POST", "/v1/web/monitors")
        assert rec.json_body() == {
            "name": "Pricing",
            "schedule": {"every": "1h"},
            "targets": [
                {"type": "pages", "urls": ["https://acme.com/pricing"], "goal": "the price drops"}
            ],
            "email": "daily",
        }

    def test_update_nests_every_under_schedule_and_leaves_the_rest(self) -> None:
        rec = Recorder({"success": True, "data": {"id": "mon_1"}})
        make_client(rec).update_monitor("mon_1", every="1d", status="paused")
        assert (rec.last.method, rec.last.url.path) == ("PATCH", "/v1/web/monitors/mon_1")
        assert rec.json_body() == {"schedule": {"every": "1d"}, "status": "paused"}

    def test_reaches_each_monitor_route(self) -> None:
        rec = Recorder({"success": True, "data": []})
        client = make_client(rec)
        client.list_monitors(limit=10, offset=20)
        client.get_monitor("mon_1")
        client.run_monitor("mon_1")
        client.list_monitor_checks("mon_1", limit=5)
        client.get_monitor_check("mon_1", "chk_1")
        assert [
            (r.method, str(r.url).removeprefix("https://api.hydrafetch.com")) for r in rec.requests
        ] == [
            ("GET", "/v1/web/monitors?limit=10&offset=20"),
            ("GET", "/v1/web/monitors/mon_1"),
            ("POST", "/v1/web/monitors/mon_1/run"),
            ("GET", "/v1/web/monitors/mon_1/checks?limit=5"),
            ("GET", "/v1/web/monitors/mon_1/checks/chk_1"),
        ]

    def test_delete_returns_nothing_on_an_empty_204(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(204)

        assert make_client(handler).delete_monitor("mon_1") is None

    async def test_the_async_client_has_the_same_monitor_methods(self) -> None:
        rec = Recorder({"success": True, "data": {"id": "mon_1"}})
        client = AsyncHydrafetch(api_key="hf_test", max_retries=0)
        client._http = httpx.AsyncClient(
            base_url="https://api.hydrafetch.com",
            headers=client._http.headers,
            transport=httpx.MockTransport(rec),
        )
        async with client:
            await client.update_monitor("mon_1", every="1h")
            await client.delete_monitor("mon_1")
        assert [(r.method, r.url.path) for r in rec.requests] == [
            ("PATCH", "/v1/web/monitors/mon_1"),
            ("DELETE", "/v1/web/monitors/mon_1"),
        ]


COMPANY = {"id": "org_1", "domain": "stripe.com", "name": "Stripe"}


class TestCompanies:
    def test_enriches_by_domain_or_by_linkedin_page(self) -> None:
        rec = Recorder({"success": True, "data": {"company": COMPANY, "enriching": False}})
        client = make_client(rec)
        assert client.enrich_company("stripe.com") == {"company": COMPANY, "enriching": False}
        client.enrich_company(linkedin="https://www.linkedin.com/company/stripe/")
        assert [(r.method, r.url.path, dict(r.url.params)) for r in rec.requests] == [
            ("GET", "/v1/web/companies/enrich", {"domain": "stripe.com"}),
            (
                "GET",
                "/v1/web/companies/enrich",
                {"linkedin": "https://www.linkedin.com/company/stripe/"},
            ),
        ]

    def test_a_company_that_cannot_be_found_is_none(self) -> None:
        rec = Recorder({"success": True, "data": None, "meta": {"requestId": "req_1"}})
        assert make_client(rec).enrich_company("nobody.example") is None

    def test_search_posts_the_filters_and_returns_the_page(self) -> None:
        page = {"results": [COMPANY], "nextCursor": "eyJvIjoxfQ", "total": 184}
        rec = Recorder({"success": True, "data": page})
        out = make_client(rec).search_companies(
            query="payroll", countries=["DE"], includeTotal=True, cursor=None
        )
        assert out == page
        assert (rec.last.method, rec.last.url.path) == ("POST", "/v1/web/companies/search")
        assert rec.json_body() == {"query": "payroll", "countries": ["DE"], "includeTotal": True}

    def test_resolve_posts_the_name_and_hints_and_returns_the_candidates(self) -> None:
        candidates = [{"company": COMPANY, "score": 1, "matchedOn": ["domain"]}]
        rec = Recorder({"success": True, "data": {"candidates": candidates}})
        out = make_client(rec).resolve_company("Stripe", country="US", domain=None)
        assert out == candidates
        assert rec.last.url.path == "/v1/web/companies/resolve"
        assert rec.json_body() == {"name": "Stripe", "country": "US"}

    async def test_the_async_client_has_the_same_company_methods(self) -> None:
        rec = Recorder({"success": True, "data": {"candidates": []}})
        client = AsyncHydrafetch(api_key="hf_test", max_retries=0)
        client._http = httpx.AsyncClient(
            base_url="https://api.hydrafetch.com",
            headers=client._http.headers,
            transport=httpx.MockTransport(rec),
        )
        async with client:
            await client.enrich_company("stripe.com")
            await client.search_companies(countries=["DE"])
            assert await client.resolve_company("Stripe") == []
        assert [(r.method, r.url.path) for r in rec.requests] == [
            ("GET", "/v1/web/companies/enrich"),
            ("POST", "/v1/web/companies/search"),
            ("POST", "/v1/web/companies/resolve"),
        ]


INVESTOR_ID = "019a5b21-4c8e-7d30-a1f2-6e9b0c3d7a14"
INVESTOR = {"id": INVESTOR_ID, "kind": "investor", "name": "Acme Ventures"}


class TestInvestors:
    def test_search_posts_the_filters_and_sort_and_returns_the_page(self) -> None:
        page = {"results": [INVESTOR], "nextCursor": None, "total": 96}
        rec = Recorder({"success": True, "data": page})
        out = make_client(rec).search_investors(
            types=["vc"], stages=["seed"], sort="portfolioSize", cursor=None
        )
        assert out == page
        assert (rec.last.method, rec.last.url.path) == ("POST", "/v1/web/investors/search")
        assert rec.json_body() == {"types": ["vc"], "stages": ["seed"], "sort": "portfolioSize"}

    def test_gets_one_investor_and_none_for_an_id_it_does_not_hold(self) -> None:
        rec = Recorder({"success": True, "data": None})
        assert make_client(rec).get_investor(INVESTOR_ID) is None
        assert (rec.last.method, rec.last.url.path) == ("GET", f"/v1/web/investors/{INVESTOR_ID}")

    def test_pages_a_portfolio_with_the_cursor_and_limit_in_the_query(self) -> None:
        page = {"companies": [], "nextCursor": None, "total": 214}
        rec = Recorder({"success": True, "data": page})
        assert (
            make_client(rec).investor_portfolio(INVESTOR_ID, cursor="eyJvIjoxMH0", limit=10) == page
        )
        assert rec.last.url.path == f"/v1/web/investors/{INVESTOR_ID}/portfolio"
        assert dict(rec.last.url.params) == {"cursor": "eyJvIjoxMH0", "limit": "10"}

    async def test_the_async_client_has_the_same_investor_methods(self) -> None:
        rec = Recorder({"success": True, "data": {"results": [], "nextCursor": None}})
        client = AsyncHydrafetch(api_key="hf_test", max_retries=0)
        client._http = httpx.AsyncClient(
            base_url="https://api.hydrafetch.com",
            headers=client._http.headers,
            transport=httpx.MockTransport(rec),
        )
        async with client:
            await client.search_investors(countries=["IN"])
            await client.get_investor(INVESTOR_ID)
            await client.investor_portfolio(INVESTOR_ID)
        assert [(r.method, r.url.path) for r in rec.requests] == [
            ("POST", "/v1/web/investors/search"),
            ("GET", f"/v1/web/investors/{INVESTOR_ID}"),
            ("GET", f"/v1/web/investors/{INVESTOR_ID}/portfolio"),
        ]
