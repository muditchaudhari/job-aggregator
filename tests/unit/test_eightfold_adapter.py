"""Eightfold AI adapter: tenant resolution and the pagination walk."""

from __future__ import annotations

from typing import Any

from app.models.company import Company
from app.models.enums import ATSType, ScrapingStrategy
from app.scrapers.adapters.eightfold import EightfoldScraper
from app.scrapers.fetcher import FetchResult

VENDOR_URL = (
    "https://paypal.eightfold.ai/careers?start=0"
    "&location=Bengaluru%2C+Karnataka%2C+IN&pid=274923512082&sort_by=distance"
    "&filter_distance=80&filter_include_remote=1&filter_include_relocation=0"
)
TENANT_URL = (
    "https://apply.careers.microsoft.com/careers?domain=microsoft.com&hl=en&start=0"
    "&location=Bengaluru%2C++KA%2C++India&sort_by=distance&filter_distance=160"
)


class _Fetcher:
    """Serves ``/api/pcsx/search`` from a list of pages keyed by ``start``.

    ``pages`` maps the requested ``start`` to the position ids to answer with,
    which is what lets a test state a server that answers the wrong window.
    """

    def __init__(
        self,
        pages: dict[int, list[int]],
        total: int,
        page_html: str = "",
    ) -> None:
        self.pages = pages
        self.total = total
        self.page_html = page_html
        self.starts: list[int] = []
        self.page_fetches = 0

    def fetch_json(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
    ) -> Any:
        start = int((params or {}).get("start", 0))
        self.starts.append(start)
        ids = self.pages.get(start, [])
        return {
            "data": {
                "count": self.total,
                "positions": [
                    {
                        "id": i,
                        "displayJobId": f"R{i}",
                        "name": f"Engineer {i}",
                        "locations": ["Bangalore, Karnataka, India"],
                        "positionUrl": f"/careers/job/{i}",
                    }
                    for i in ids
                ],
            }
        }

    def fetch(self, url: str, **kwargs: Any) -> FetchResult:
        self.page_fetches += 1
        return FetchResult(
            url=url, final_url=url, status_code=200, text=self.page_html,
            content_type="text/html", strategy=ScrapingStrategy.HTTP, fetch_ms=0,
        )


def _scraper(fetcher: Any, career_url: str = VENDOR_URL) -> EightfoldScraper:
    company = Company(
        name="PayPal", career_url=career_url, ats_type=ATSType.EIGHTFOLD
    )
    return EightfoldScraper(company, fetcher)


class TestTenantResolution:
    def test_the_url_parameter_wins_and_costs_no_request(self) -> None:
        fetcher = _Fetcher({}, 0)
        assert _scraper(fetcher, TENANT_URL)._domain() == "microsoft.com"
        assert fetcher.page_fetches == 0

    def test_a_tenant_on_its_own_domain_comes_from_the_hostname(self) -> None:
        url = "https://apply.careers.microsoft.com/careers?start=0"
        fetcher = _Fetcher({}, 0)
        assert _scraper(fetcher, url)._domain() == "microsoft.com"
        assert fetcher.page_fetches == 0

    def test_on_a_vendor_host_the_tenant_is_read_out_of_the_page(self) -> None:
        """``paypal.eightfold.ai`` reduces to ``eightfold.ai``, which the API
        answers with the SPA's HTML rather than an error."""
        fetcher = _Fetcher({}, 0, page_html='<a href="/careers/join?domain=paypal.com">')
        assert _scraper(fetcher)._domain() == "paypal.com"
        assert fetcher.page_fetches == 1

    def test_the_resolved_tenant_is_cached_for_the_run(self) -> None:
        fetcher = _Fetcher({}, 0, page_html="?domain=paypal.com")
        scraper = _scraper(fetcher)
        assert scraper._domain() == scraper._domain() == "paypal.com"
        assert fetcher.page_fetches == 1

    def test_an_unreadable_page_falls_back_to_the_subdomain(self) -> None:
        fetcher = _Fetcher({}, 0, page_html="<html>no tenant here</html>")
        assert _scraper(fetcher)._domain() == "paypal.com"


class TestPaginationWalk:
    def test_a_page_that_answers_the_wrong_window_loses_no_posting(self) -> None:
        """Measured on PayPal's live board: 24 postings, pages of 10, and
        ``start=10`` answered with items 8-17 instead of 11-20. Walking by a
        fixed stride re-read three postings and then skipped items 18-20, one
        of which was a Staff Software Engineer opening.
        """
        pages = {
            0: list(range(1, 11)),    # items 1-10, as asked
            10: list(range(8, 18)),   # items 8-17 -- three already in hand
            17: list(range(18, 25)),  # what asking from the distinct count gets
            20: list(range(21, 25)),  # what a stride walk would have asked for
        }
        fetcher = _Fetcher(pages, total=24, page_html="?domain=paypal.com")
        scraper = _scraper(fetcher)

        jobs = scraper.extract_jobs(scraper.fetch())

        assert [j.external_id for j in jobs] == [f"R{i}" for i in range(1, 25)]
        assert fetcher.starts == [0, 10, 17]

    def test_duplicates_do_not_count_towards_a_complete_board(self) -> None:
        """The old stop condition compared a list length against ``count``, so
        24 rows covering 21 distinct postings read as a finished board."""
        pages = {0: list(range(1, 11)), 10: list(range(8, 18)), 17: []}
        fetcher = _Fetcher(pages, total=24, page_html="?domain=paypal.com")
        scraper = _scraper(fetcher)

        jobs = scraper.extract_jobs(scraper.fetch())

        # Short of the stated total, but every posting the server would give.
        assert len(jobs) == 17
        assert len({j.external_id for j in jobs}) == 17

    def test_a_single_page_board_asks_once(self) -> None:
        fetcher = _Fetcher({0: [1, 2, 3]}, total=3, page_html="?domain=paypal.com")
        scraper = _scraper(fetcher)
        assert len(scraper.extract_jobs(scraper.fetch())) == 3
        assert fetcher.starts == [0]


class TestExtraction:
    def test_job_urls_are_absolute_on_the_board_host(self) -> None:
        fetcher = _Fetcher({0: [99]}, total=1, page_html="?domain=paypal.com")
        scraper = _scraper(fetcher)
        job = scraper.extract_jobs(scraper.fetch())[0]
        assert job.url == "https://paypal.eightfold.ai/careers/job/99"

    def test_ui_state_is_not_sent_as_a_search_filter(self) -> None:
        """``pid`` names the posting whose panel was open when the URL was
        copied; it is not part of the search."""
        fetcher = _Fetcher({}, 0, page_html="?domain=paypal.com")
        params = _scraper(fetcher)._base_params()
        assert "pid" not in params
        assert params["location"] == "Bengaluru, Karnataka, IN"
        assert params["filter_distance"] == "80"
