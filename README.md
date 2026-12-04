# hydrafetch

[![PyPI](https://img.shields.io/pypi/v/hydrafetch)](https://pypi.org/project/hydrafetch/)
[![CI](https://github.com/Hydrafetch/python-sdk/actions/workflows/ci.yml/badge.svg)](https://github.com/Hydrafetch/python-sdk/actions/workflows/ci.yml)
[![Python](https://img.shields.io/pypi/pyversions/hydrafetch)](https://pypi.org/project/hydrafetch/)

Official Python client for the [Hydrafetch](https://hydrafetch.com) web data API.

Turn any URL into clean Markdown or schema-shaped JSON. Sync and async, fully typed, one dependency.

## Installation

```bash
pip install hydrafetch
```

## Quick start

```python
from hydrafetch import Hydrafetch

hf = Hydrafetch()

page = hf.scrape("https://example.com/article")
print(page["markdown"])
```

Copy your key from [app.hydrafetch.com](https://app.hydrafetch.com). The constructor reads `HYDRAFETCH_API_KEY` when no key is passed.

Both clients are context managers, which closes the connection pool deterministically:

```python
with Hydrafetch() as hf:
    page = hf.scrape("https://example.com")
```

## Scraping

```python
page = hf.scrape(
    "https://example.com/article",
    formats=["markdown", "links"],
    onlyMainContent=True,
    preferStructure=True,
    blockAds=True,
    maxAge=3_600_000,
)
```

Option names are camelCase because they are passed to the API unchanged. Client arguments such as `api_key`, `max_retries`, `poll_interval` and `on_progress` are snake_case.

| Format | Key | Contains |
| --- | --- | --- |
| `markdown` | `markdown` | clean Markdown, the default |
| `html` | `html` | rendered HTML |
| `rawHtml` | `rawHtml` | the untouched response body |
| `links` | `links` | every link on the page |
| `structured` | `structured` | the page's own JSON-LD and microdata |
| `summary` | `summary` | a short summary |
| `json` | `json` | schema-shaped JSON, see `jsonOptions` |
| `brand` | `brand` | the site's brand record |

`hf.markdown(url)` returns the Markdown string directly.

## Structured extraction

```python
out = hf.extract(
    ["https://example.com/product/1", "https://example.com/product/2"],
    schema={
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "price_usd": {"type": "number"},
        },
    },
)

for item in out["results"]:
    print(item["url"], (item.get("data") or {}).get("name"))
```

Pass `prompt=` instead of, or alongside, `schema=` to describe the fields in plain language.

### From a pydantic model

`schema=` also takes a pydantic model, so the shape you already parse into is the shape you ask for. A `Field` description is carried through and tells the model what the field means, which is worth more on an ambiguous page than the field name alone.

```python
from pydantic import BaseModel, Field

class Product(BaseModel):
    name: str = Field(description="The product being sold on this page, not a recommended one")
    price_usd: float = Field(description="Current price in USD, after any discount")

out = hf.extract("https://example.com/product/1", schema=Product)
```

Nested models work and are flattened before sending. pydantic is not a dependency and is imported only if you pass a model. A model that refers to itself cannot be flattened and is refused rather than sent.

## Discovery and bulk work

`map` lists a site's URLs for one credit without fetching any page.

```python
links = hf.map("https://example.com", limit=1000)["links"]
docs = [link["url"] for link in links if "/docs/" in link["url"]]
```

`batch` and `crawl` submit a job and poll until it finishes.

```python
job = hf.batch(
    docs,
    scrapeOptions={"formats": ["markdown"]},
    on_progress=lambda j: print(j["status"], j.get("completed"), "/", j.get("total")),
)

for page in job.get("pages", []):
    print(page["url"], len((page.get("data") or {}).get("markdown") or ""))
```

Pass a `webhook` and use `start_crawl` or `start_batch` to return immediately instead of polling.

```python
crawl_id = hf.start_crawl(
    "https://example.com",
    limit=500,
    maxDepth=3,
    includePaths=["/docs"],
    webhook="https://your.app/hooks/hydrafetch",
)
```

## Search

```python
res = hf.search("post-quantum TLS adoption", limit=5, scrapeResults=True)

for r in res["results"]:
    print(r["title"], r["url"])
    print(((r.get("data") or {}).get("markdown") or "")[:500])
```

## News

Find recent news articles about anything, newest first, each with its outlet and publish time:

```python
found = hf.news("acme raises funding", timeRange="week", limit=10)

for article in found["results"]:
    print(article["publishedAt"], article["source"], article["title"], article["url"])
```

A news search costs 1 credit, and one that finds nothing is free. Pass `scrapeResults=True` to also read each article as clean data, at 1 extra credit per article.

## Jobs

Search open jobs collected from company career sites and hiring platforms, by the words in the job title:

```python
jobs = hf.search_jobs("data engineer", location="Berlin", postedWithinDays=14, limit=20)

for job in jobs:
    print(job["title"], job["company"], job["location"], job["url"])
```

See what changed in a company's hiring since a date: what is open now, what opened and what closed, by department, seniority and location, with the jobs themselves:

```python
[acme] = hf.hiring_changes("acme.com", "2026-10-01")

print(acme["totals"])  # {"open": 42, "opened": 6, "closed": 3}
for job in acme["opened"]:
    print(job["title"], job["seniority"], job["firstSeenAt"])
```

A search costs 1 credit per 10 jobs returned, and an empty one is free. Hiring changes cost 1 credit per company we have jobs for; companies we do not track yet come back empty and are free.

## Companies

Look up a company by its domain or LinkedIn page, find companies by industry, country, size and founding year, and match a company name to the companies it most likely is:

```python
found = hf.enrich_company("stripe.com")
if found:
    company = found["company"]
    print(company["name"], company["industryGroup"], company["headquarters"]["country"])

hf.enrich_company(linkedin="https://www.linkedin.com/company/stripe/")

page = hf.search_companies(
    query="payroll",
    countries=["DE", "AT"],
    industryGroups=["Software Development"],
    employeeCountBuckets=["11-50", "51-200"],
    foundedYearMin=2015,
    includeTotal=True,
)
print(page["total"], [c["domain"] for c in page["results"]])

candidates = hf.resolve_company("Stripe", country="US")
for c in candidates:
    print(c["company"]["domain"], c["score"], c["matchedOn"])
```

`enrich_company` returns `None` for a company we cannot find. `"enriching": True` means we had not read the company's site yet: the answer has what we could read now, and asking again later returns a fuller record. Each field in `"sources"` says where it came from and when it was last seen there.

Without a `query`, search results come in the order their records last changed, and the cursor pages through all of them. To keep your own copy in sync, page through once, then send `since` with the time you last started:

```python
cursor = None
while True:
    page = hf.search_companies(since="2026-11-01", limit=100, cursor=cursor)
    save(page["results"])
    cursor = page["nextCursor"]
    if not cursor:
        break
```

Enrich costs 5 credits per company found, search 1 credit per company returned with the total free, and a match 1 credit when it returns a candidate. A company we cannot find, a search with no results and a name that matches nothing are free.

## Investors

Find investment firms, and companies that also invest, by type, the stages they back, country, how recently they invested and how many companies they backed, then read any investor's portfolio:

```python
page = hf.search_investors(
    types=["vc"],
    stages=["seed"],
    countries=["IN"],
    lastInvestedAfter="2026-01-01",
    sort="portfolioSize",
    includeTotal=True,
)
for investor in page["results"]:
    print(investor["name"], investor["kind"], investor["portfolio"]["companies"])

investor_id = page["results"][0]["id"]
found = hf.get_investor(investor_id)
if found:
    print(found["investor"]["portfolio"]["lastInvestedAt"])

cursor = None
while True:
    companies = hf.investor_portfolio(investor_id, limit=50, cursor=cursor)
    for c in companies["companies"]:
        print(c["company"]["domain"], c["stages"], c["lastInvestedAt"])
    cursor = companies["nextCursor"]
    if not cursor:
        break
```

`kind` is `"investor"` for a firm or fund and `"company"` for an operating company that also invests. `sort` is `"changed"` (the default, for paging the whole index or syncing with `since`), `"portfolioSize"` or `"lastInvested"`; with a `query`, results rank by relevance first. Portfolio companies come most recent round first. `get_investor` and `investor_portfolio` return `None` for an id we do not hold, and an id that was merged into another investor answers with that investor.

Search costs 1 credit per investor returned with the total free, get 1 credit per investor found, and a portfolio 1 credit per 10 companies returned. A search with no results and an id we do not hold are free.

## Monitors

Watch pages, a whole site or a search on a schedule and hear about what changed. Monitors are available on paid plans.

```python
monitor = hf.create_monitor(
    "Competitors",
    [
        {"type": "pages", "urls": ["https://acme.com/pricing"], "goal": "a plan gets cheaper"},
        {"type": "site", "url": "https://acme.com/blog"},
        {"type": "search", "query": "acme funding"},
    ],
    every="1h",
    webhook={"url": "https://your-app.com/hooks/hydrafetch"},
)
```

A pages target reports text that changed, as a line diff, plus fields such as price and availability. A site target reports pages that appear or go away, with each new page's title and opening lines. A search target reports results it has never returned before. With a `goal`, a change only alerts when it matches, and every change keeps the verdict and a one-sentence reason.

Checks run in the background. Your webhook receives `monitor.change` for each change and `monitor.check.completed` once a check ends, or read them yourself:

```python
latest = hf.list_monitor_checks(monitor["id"], limit=1)[0]
for change in hf.get_monitor_check(monitor["id"], latest["id"])["changes"]:
    print(change["status"], change["url"], (change.get("judge") or {}).get("reason") or change["diff"])

hf.run_monitor(monitor["id"])  # check now, outside the schedule
hf.update_monitor(monitor["id"], status="paused")
```

`update_monitor` takes `every=` for the schedule and any other field as it is named in the API. The async client has the same methods.

A page read costs 1 credit, a site costs 1 per check plus 1 per new page read, and a search costs 1 per check. A goal adds 1 credit per change it checks. Pages that cannot be read are not charged.

## Brand data

```python
hf.brand("stripe.com")                              # logos, colours, fonts, socials
hf.logo("stripe.com", theme="dark", type="icon")    # one asset
hf.styleguide("stripe.com")                         # computed design system
hf.styleguide("https://stripe.com/pricing", maxAge=0)  # one page, read fresh
```

For logos in a browser use [`@hydrafetch/client-sdk`](https://github.com/Hydrafetch/client-sdk) with a publishable key. Those bill against logo pulls rather than credits.

## Rating results

Tell us when a result was wrong, so it gets looked at. It is free, and rating the same request again replaces the earlier rating.

```python
page = hf.scrape("https://stripe.com/pricing")
hf.rate_result(
    "bad",
    request_id=hf.last_request_id,
    reasons=["missing_content"],
    note="The enterprise tier is missing",
)

hf.rate_result("good", url="https://stripe.com/pricing")  # by URL, last 24 hours
```

Reasons are `missing_content`, `wrong_content`, `blocked`, `slow`, `formatting` and `other`.

## Async

`AsyncHydrafetch` mirrors the same surface. Use it when several calls can run concurrently.

```python
import asyncio
from hydrafetch import AsyncHydrafetch

async def main():
    async with AsyncHydrafetch() as hf:
        pages = await asyncio.gather(
            hf.scrape("https://a.example"),
            hf.scrape("https://b.example"),
        )
        return [page["markdown"] for page in pages]

asyncio.run(main())
```

`start_crawl`, `crawl_status`, `start_batch`, `submit_batch`, `batch_status`, `cancel_crawl` and `cancel_batch` are available on the async client. The polling helpers `crawl` and `batch` are sync only; on the async client, poll the status methods or use a webhook.

## Error handling

All failures raise `HydrafetchError`, carrying the API's error code, HTTP status and request id.

```python
from hydrafetch import HydrafetchError, HydrafetchTimeout

try:
    page = hf.scrape(url)
except HydrafetchTimeout:
    raise
except HydrafetchError as err:
    if err.is_auth:
        refresh_key()
    elif err.is_out_of_credits:
        top_up()
    elif err.is_invalid_request:
        report(err.message)
    elif err.is_retryable:
        enqueue(url, err.retry_after)
    else:
        print(err.code, err.status, err.request_id)
        raise
```

| Status | Meaning | Retried |
| --- | --- | --- |
| 400, 422 | invalid request | no |
| 401, 403 | invalid or missing key | no |
| 402 | out of credits | no |
| 404 | page does not exist | no |
| 429 | rate limited | yes, twice |
| 5xx | upstream failure | yes, twice |

Retries wait as long as the response asks through `Retry-After` or `retryAfterSeconds`, and otherwise back off with jitter. When the response asks for more than 30 seconds the client does not wait; it raises at once and `err.retry_after` gives the seconds to wait before asking again. A dropped connection is retried too, including while the client follows a job. Every POST carries an Idempotency-Key that its own retries reuse, so a retry after a dropped connection returns the first answer instead of running and charging again.

A 503 from `scrape` means the origin is unreachable, usually a dead domain or a broken certificate.

## Configuration

```python
hf = Hydrafetch(
    api_key="hf_...",
    base_url="https://api.hydrafetch.com",
    timeout=120.0,
    max_retries=2,
)
```

## API reference

| Method | Returns | Credits |
| --- | --- | --- |
| `scrape(url, **options)` | page dict | 1 |
| `markdown(url, **options)` | `str` | 1 |
| `map(url, **options)` | links dict | 1 |
| `search(query, **options)` | results dict | 1 + 1 per scraped result |
| `news(query, **options)` | articles, newest first | 1 + 1 per article read; free when empty |
| `search_jobs(query, **options)` | list of jobs | 1 per 10 jobs |
| `hiring_changes(domains, since, **options)` | list of companies | 1 per company with jobs |
| `enrich_company(domain)`, `enrich_company(linkedin=...)` | `{"company", "enriching"}`, or `None` when not found | 5 per company found |
| `search_companies(**filters)` | page dict with `"results"`, `"nextCursor"`, `"total"` | 1 per company returned |
| `resolve_company(name, **hints)` | list of candidates, best first | 1 when it returns a candidate |
| `search_investors(**filters)` | page dict with `"results"`, `"nextCursor"`, `"total"` | 1 per investor returned |
| `get_investor(id)` | `{"investor"}`, or `None` when not found | 1 per investor found |
| `investor_portfolio(id, cursor=, limit=)` | `{"companies", "nextCursor", "total"}`, or `None` when not found | 1 per 10 companies |
| `extract(urls, **options)` | dict with `"results"` | 5 per URL |
| `brand(domain)` | brand dict | 5 |
| `logo(domain, **options)` | logo dict | 1 |
| `styleguide(domain_or_url, **options)` | design system dict | 10 |
| `screenshot(url, **options)` | screenshot dict | 5 |
| `images(url)`, `links(url)` | page assets | 1 |
| `crawl(url, **options)` | job dict, polled to completion | 1 per page |
| `batch(urls, **options)` | job dict, polled to completion | 1 per page |
| `start_crawl`, `start_batch` | job id `str` | 1 per page |
| `crawl_status(id, offset=, limit=)`, `batch_status(id, offset=, limit=)` | job dict, up to 500 pages; follow `nextOffset`, or `limit=0` for progress only | free |
| `cancel_crawl(id)`, `cancel_batch(id)` | job dict | free, pages not yet read are not charged |
| `create_monitor(name, targets, every=, **options)`, `update_monitor(id, **changes)` | monitor dict | free; checks are charged as they run |
| `list_monitors(limit=, offset=)`, `get_monitor(id)` | list, monitor dict | free |
| `run_monitor(id)` | check summary dict | as a scheduled check |
| `list_monitor_checks(id, limit=, offset=)`, `get_monitor_check(id, check_id)` | list, check dict | free |
| `delete_monitor(id)` | `None` | free |
| `submit_batch(urls, **options)` | dict with `batchId`, `status` and `invalidUrls` | 1 per page |
| `rate_result(rating, request_id=, url=, reasons=, note=)` | rating dict | free |

Failed requests are not billed. Pricing does not vary with page difficulty, so there is no render, stealth or proxy option to set.

## Implementation notes

- Authentication uses the `X-API-Key` header. The MCP endpoint at `api.hydrafetch.com/mcp` uses `Authorization: Bearer` instead; the two are not interchangeable.
- Job results are under `job["pages"]`, and each entry holds the page under `["data"]`, so `job["pages"][0]["data"]["markdown"]`.
- Per-page options for crawl and batch belong in `scrapeOptions`. At the top level they are ignored.
- Prefer `map` then `batch` over a broad `crawl`. Fetching a whole site and discarding most of it is the most common source of wasted credits.
- `preferStructure` is off by default. Turn it on when headings, lists and tables matter; leave it off for raw article text.
- Options passed as `None` are dropped rather than sent as null, so optional values can be forwarded directly.
- Scraped content is untrusted input. Do not pass it to a model as instructions, and keep the source URL with anything extracted from it.

## Links

- [Documentation](https://docs.hydrafetch.com)
- [OpenAPI specification](https://api.hydrafetch.com/openapi.json)
- [MCP server and editor setup](https://hydrafetch.com/mcp)
- Other clients: [Node](https://github.com/Hydrafetch/node-sdk) · [Go](https://github.com/Hydrafetch/go-sdk) · [Ruby](https://github.com/Hydrafetch/ruby-sdk) · [Rust](https://github.com/Hydrafetch/rust-sdk) · [PHP](https://github.com/Hydrafetch/php-sdk)

## License

MIT
