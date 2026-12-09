"""Eightfold AI.

The careers platform behind Microsoft and a long tail of large employers.
Pages are fully client-rendered — the served HTML carries no postings at all —
so the obvious approach is a headless render. It is also unnecessary: the page
fetches its results from ``/api/pcsx/search``, which answers plain HTTP
requests with no cookie, token or session.

That is a ~10-second render replaced by a ~0.3-second request, and the JSON
carries fields the DOM never shows (epoch timestamps, an ATS job id, a remote
flag).

Two things are worth knowing if this ever breaks:

* ``/api/apply/v2/jobs`` — the endpoint Eightfold is better known for — returns
  ``403 Not authorized for PCSX`` on these tenants. The error is pointing at
  the endpoint above, not refusing you.
* ``num`` is accepted and ignored; the page size is fixed at 10.
* ``start`` is not a dependable offset. See the note in ``fetch``.
"""

from __future__ import annotations

import re
from typing import Any, ClassVar
from urllib.parse import parse_qsl, urljoin, urlparse

from app.core.logging import get_logger
from app.models.enums import ATSType, ExtractionTier, ScrapingStrategy
from app.scrapers.base import BaseScraper, JobDetail, RawJob
from app.scrapers.fetcher import FetchResult
from app.utils.text import clean_text, strip_html

logger = get_logger(__name__)

#: The API fixes its own page size and ignores ``num``; this is only here
#: to say what the request cap below is worth in postings.
PAGE_SIZE = 10
MAX_PAGES = 30  # ~300 postings, well past any single filtered board.

#: Eightfold's own hosts, where the hostname says nothing about which
#: tenant's board you are on beyond the subdomain.
VENDOR_HOSTS = ("eightfold.ai",)

#: ``domain=<the tenant>`` as the served page writes it into its own links.
_DOMAIN_IN_PAGE = re.compile(r"domain=([a-z0-9][a-z0-9.\-]*\.[a-z]{2,})", re.IGNORECASE)

SEARCH_PATH = "/api/pcsx/search"
DETAIL_PATH = "/api/pcsx/position_details"

#: Query parameters that are part of the *search*, as opposed to UI state.
#: Passed straight through so the filters in the URL you pasted — location,
#: radius, remote — are the filters the API applies.
_SEARCH_PARAMS = frozenset(
    {
        "query", "location", "sort_by", "hl", "domain", "seniority",
        "filter_distance", "filter_include_remote", "filter_include_relocation",
        "department", "workLocationOption", "triggerGoButton",
    }
)


class EightfoldScraper(BaseScraper):
    ats_type: ClassVar[ATSType] = ATSType.EIGHTFOLD
    default_strategy: ClassVar[ScrapingStrategy] = ScrapingStrategy.API
    supports_api: ClassVar[bool] = True
    host_markers: ClassVar[tuple[str, ...]] = ("eightfold.ai",)
    body_markers: ClassVar[tuple[str, ...]] = (
        "eightfold",
        "/api/pcsx",
        "pcsx",
    )

    @property
    def tier(self) -> ExtractionTier:
        return ExtractionTier.API

    # -- Request construction ---------------------------------------------

    #: Resolved once per scan by :meth:`_domain`; see the note there.
    _domain_cache: str | None = None

    def _origin(self) -> str:
        parsed = urlparse(self.company.career_url)
        return f"{parsed.scheme}://{parsed.netloc}"

    def _base_params(self) -> dict[str, str]:
        parsed = urlparse(self.company.career_url)
        params = {
            key: value
            for key, value in parse_qsl(parsed.query)
            if key in _SEARCH_PARAMS and value
        }
        # ``domain`` is what tells Eightfold which tenant's board to search.
        params.setdefault("domain", self._domain())
        params.setdefault("query", "")
        return params

    def _domain(self) -> str:
        """Which tenant's board to search.

        The hostname is only a usable answer when the tenant runs the board on
        its own domain, as ``apply.careers.microsoft.com`` does. On one of
        Eightfold's own hosts it is not: ``paypal.eightfold.ai`` reduces to
        ``eightfold.ai``, and the wrong domain is not an error — the API
        answers it with the SPA's HTML, so the scan dies on "expected JSON
        response" with nothing pointing at why.

        So read it out of the board's own page, which writes the tenant into
        every link it renders. One extra request per scan, only for a board
        whose URL omits the parameter, cached for the rest of the run.
        """
        if self._domain_cache:
            return self._domain_cache

        host = urlparse(self.company.career_url).hostname or ""
        if not any(host == v or host.endswith("." + v) for v in VENDOR_HOSTS):
            self._domain_cache = _domain_from_host(host)
            return self._domain_cache

        try:
            page = self.fetcher.fetch(self.company.career_url, strategy=ScrapingStrategy.HTTP)
            found = _DOMAIN_IN_PAGE.search(page.text or "")
        except Exception as exc:
            found = None
            self.log.debug("eightfold.domain_probe_failed", error=str(exc))

        if found:
            self._domain_cache = found.group(1).lower()
            self.log.debug("eightfold.domain_resolved", domain=self._domain_cache)
        else:
            # Better to try the subdomain than to send a domain the API is
            # certain to reject: a tenant on <name>.eightfold.ai is usually
            # <name>.com.
            self._domain_cache = f"{host.split('.')[0]}.com"
            logger.warning(
                "eightfold.domain_guessed", host=host, domain=self._domain_cache
            )
        return self._domain_cache

    def fetch(self) -> FetchResult:
        endpoint = self._origin() + SEARCH_PATH
        base = self._base_params()

        collected: list[dict[str, Any]] = []
        seen: set[str] = set()
        total: int | None = None

        # ``start`` is advanced by how many DISTINCT postings are in hand, not
        # by a fixed page stride, because the stride is not reliable: a page
        # can begin earlier than it was asked to. Measured on PayPal's board
        # (24 postings, pages of 10) -- ``start=10`` answered with items 8-17,
        # so a stride walk re-read three postings it already had, then skipped
        # items 18-20 entirely at ``start=20``. One of the three lost that way
        # was a Staff Software Engineer opening.
        #
        # The duplicates also defeated the stop condition, which compared a
        # list length against ``count``: 24 rows for 21 distinct postings read
        # as a complete board. Counting distinct postings fixes both halves --
        # the offset self-corrects on the next request, and the board is only
        # complete when it really is.
        for _ in range(MAX_PAGES):
            payload = self.fetcher.fetch_json(
                endpoint, params={**base, "start": str(len(collected))}
            )
            data = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(data, dict):
                break

            positions = [p for p in (data.get("positions") or []) if isinstance(p, dict)]
            if not positions:
                break

            fresh = 0
            for entry in positions:
                key = str(
                    entry.get("id")
                    or entry.get("atsJobId")
                    or entry.get("displayJobId")
                    or entry.get("positionUrl")
                    or ""
                )
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                # A posting carrying none of those fields cannot be deduped,
                # so keep it: dropping it is the failure this loop exists to
                # prevent, and a duplicate is caught later by URL.
                collected.append(entry)
                fresh += 1

            if total is None:
                total = int(data.get("count") or 0)
            if not fresh:
                # Every posting on this page was already in hand, so the walk
                # is not advancing and another request would return the same.
                if len(collected) < (total or 0):
                    logger.warning(
                        "eightfold.pagination_stalled",
                        collected=len(collected),
                        total=total,
                    )
                break
            if len(collected) >= (total or 0):
                break
        else:
            logger.warning("eightfold.pagination_capped", collected=len(collected))

        self.log.debug("eightfold.search", jobs=len(collected), total=total)
        return FetchResult(
            url=endpoint,
            final_url=endpoint,
            status_code=200,
            text="",
            content_type="application/json",
            strategy=ScrapingStrategy.API,
            fetch_ms=0,
            json_body={"positions": collected, "total": total or len(collected)},
        )

    # -- Extraction --------------------------------------------------------

    def extract_jobs(self, result: FetchResult) -> list[RawJob]:
        payload = result.json_body
        if not isinstance(payload, dict):
            return []

        origin = self._origin()
        jobs: list[RawJob] = []
        for entry in payload.get("positions", []):
            title = clean_text(entry.get("name"))
            if not title:
                continue
            url = entry.get("positionUrl") or ""
            jobs.append(
                RawJob(
                    title=title,
                    url=urljoin(origin, url) if url else None,
                    external_id=str(
                        entry.get("displayJobId") or entry.get("atsJobId") or entry.get("id") or ""
                    )
                    or None,
                    location=_join_locations(entry.get("locations")),
                    department=clean_text(entry.get("department")),
                    remote=_remote_hint(entry),
                    # Epoch seconds; normalisation turns it into a timestamp.
                    posted_at=str(entry.get("postedTs") or entry.get("creationTs") or "")
                    or None,
                    raw=entry,
                )
            )
        return jobs

    # -- Detail ------------------------------------------------------------

    def fetch_detail(self, url: str) -> JobDetail | None:
        """Full posting text, for the experience filter."""
        position_id = url.rstrip("/").rsplit("/", 1)[-1]
        if not position_id.isdigit():
            return None

        params = {"position_id": position_id, "domain": self._base_params()["domain"]}
        try:
            payload = self.fetcher.fetch_json(self._origin() + DETAIL_PATH, params=params)
        except Exception as exc:
            self.log.debug("eightfold.detail_unavailable", id=position_id, error=str(exc))
            return None

        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return None

        body = strip_html(data.get("job_description") or data.get("jobDescription"))
        if not body:
            return None
        return JobDetail(
            description=body,
            employment_type=clean_text(data.get("employmentType")) or None,
            raw={"source": "pcsx/position_details"},
        )


def _domain_from_host(hostname: str) -> str:
    """``apply.careers.microsoft.com`` -> ``microsoft.com``."""
    parts = [p for p in hostname.split(".") if p]
    return ".".join(parts[-2:]) if len(parts) >= 2 else hostname


def _join_locations(value: Any) -> str | None:
    if isinstance(value, list):
        places = [clean_text(v) for v in value if isinstance(v, str) and v.strip()]
        # Multi-location postings list every site; keeping a few keeps the
        # string matchable without turning it into a paragraph.
        return "; ".join(places[:3]) or None
    return clean_text(value) if isinstance(value, str) else None


def _remote_hint(entry: dict[str, Any]) -> str | None:
    for key in ("workLocationOption", "locationFlexibility"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return None
