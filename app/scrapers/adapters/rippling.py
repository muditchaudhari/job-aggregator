"""Rippling's own careers site.

An in-house page, not a shared platform — hence the hardcoded selectors. The
shared thing *behind* it is Rippling Recruiting, whose hosted boards live at
``ats.rippling.com/<tenant>/jobs``; a tenant can point that path at whatever
careers page it likes, and Rippling points its own at ``www.rippling.com``:

    GET https://ats.rippling.com/rippling/jobs
      -> 302 https://www.rippling.com/<locale>/careers/open-roles

So the board URL is a redirector here, and the listing has to be read from the
marketing page. (A future generic ``ats.rippling.com`` adapter would serve
*other* Rippling Recruiting customers, whose boards are not redirected. It
would not help this company, which is why this adapter exists.)

Why a render rather than an API: the served HTML carries no postings at all.
The page ships an Algolia index name in ``__NEXT_DATA__`` and fetches the rows
client side, so the search API is reachable in principle — but its application
id and search key are build-time constants inlined in a JS chunk, and the
record schema is this one site's. Pinning the adapter to three values scraped
out of a minified bundle buys an API call and a standing breakage; the rendered
DOM is stable by comparison, and the render is paid once per scan.

What the DOM gives us is the whole listing: title, department, location, and a
link straight to the posting. Each posting is a single ``<a>`` carrying two
sibling blocks of the same content, one for desktop and one for mobile. The
desktop block is the one with the fields split apart:

    <a href="https://ats.rippling.com/rippling/jobs/<uuid>">
      <div class="hidden ... md:flex">        <- read this one
        <span>Senior Software Engineer</span>
        <span>Engineering</span>
        <div><svg/><span>Bangalore, India</span></div>
      </div>
      <div class="... md:hidden">             <- "Engineering • Bangalore, India"
        ...
      </div>
    </a>

Only the structure is selected on, never the class names: they are generated
Tailwind utility strings that change with any styling tweak.

**NOT CURRENTLY ENABLED — see config/portals.txt.** The extraction below is
verified (50 of 50 rows with title, department, location and link), but the
board cannot be narrowed from a cold page load, and a cold load is the only
kind a scraper performs. Measured 2026-12-08: a fresh browser context asking
for ``?location[0]=Bangalore,%20India`` is served "734 roles across all
departments in all locations", 9 trials of 9, every encoding tried, with an
8-second settle. The identical URL filters to 81 roles in a context that has
navigated once already — so the query string seeds a client-side route
change and is ignored on first paint. Finishing this board needs the filter
UI driven by clicks, which the fetcher cannot do yet. Everything below is
kept because it is correct and tested; only the portal line is withheld.

**Pagination does not exist here, and that drives the rest of this adapter.**
The listing caps at 50 rows with an ``01 02`` pager made of ``<button>``
elements — no links, no reachable second page. ``?page=2`` looks like the
answer and is not: the site's URL canonicaliser silently drops the parameter
(``?page=2&location=X`` comes back as ``?location=X``), so every page renders
as page one. Measured rather than assumed — ``page`` 1, 2 and 3 returned
byte-identical sets of the same 50 postings, with ``01`` still flagged
``aria-current``, against a header reading 93 roles.

What *is* honoured is ``department``, repeated:

    ?department=Engineering&department=Sales   -> 62 roles (45 + 17)

Departments partition the board exactly, so fanning out over them reaches the
rows the pager hides. That is what :meth:`fetch` does, and only when a board
is actually truncated — a location whose postings fit in one page costs one
render, as before. Note ``department=Engineering,Sales`` is *not* equivalent:
a comma-joined value matches nothing and the site falls back to showing
everything, which would look like a working filter.

The residual limit is a single department exceeding 50 postings, which no
parameter can page through. Engineering in Bangalore sits at 45, so this will
eventually bite; :meth:`fetch` compares its own total against the page's
stated count and logs ``rippling.board_truncated`` rather than quietly
reporting a short board.

One last caveat: ``ats.rippling.com`` sits behind a Cloudflare challenge, so
per-posting detail fetches are expected to fail from a datacentre IP even
though the links work fine in a user's browser. Everything the matcher needs
except the description is already in the listing.
"""

from __future__ import annotations

import re
from typing import ClassVar
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from app.extractors.selector_extractor import SELF, SelectorSet
from app.models.enums import ATSType, ScrapingStrategy
from app.scrapers.adapters.html_base import HtmlListingScraper
from app.scrapers.fetcher import FetchResult

#: Postings always link out to the hosted ATS, whatever the surrounding page
#: looks like. This is the one durable marker on the listing.
JOB_LINK = "a[href*='ats.rippling.com/']"

#: The listing's own summary line, e.g. "93 roles across all departments in
#: Bangalore, India". The only place the page states how many postings exist
#: behind the pager, which makes it the only way to know a board was cut off.
_TOTAL_RE = re.compile(r"([\d,]+)\s+roles?\s+across", re.IGNORECASE)

#: Rows the site renders per page. Not configurable from the URL; used only to
#: decide whether a fan-out is worth attempting.
PAGE_SIZE = 50

#: Ceiling on department slices, so a reorganised filter cannot turn one board
#: into an unbounded number of renders.
MAX_DEPARTMENT_SLICES = 20


class RipplingScraper(HtmlListingScraper):
    ats_type: ClassVar[ATSType] = ATSType.RIPPLING
    default_strategy: ClassVar[ScrapingStrategy] = ScrapingStrategy.PLAYWRIGHT
    host_markers: ClassVar[tuple[str, ...]] = ("rippling.com",)
    #: ``algoliaindexname`` appears in the *served* HTML, which matters because
    #: detection runs before any render: without it the only evidence of a
    #: careers page would be the job links, and those do not exist yet.
    body_markers: ClassVar[tuple[str, ...]] = (
        "ats.rippling.com",
        "careers_en-",
        "algoliaindexname",
    )

    builtin_selectors: ClassVar[tuple[SelectorSet, ...]] = (
        # Desktop block: each field in its own node.
        SelectorSet(
            container=JOB_LINK,
            title="div:first-child > span:first-child",
            url=SELF,
            department="div:first-child > span:nth-of-type(2)",
            location="div:first-child > div > span:last-child",
        ),
        # Mobile block, in case the responsive split is reorganised. Location
        # is deliberately left out here: it arrives glued to the department
        # ("Engineering • Bangalore, India"), and a location that reads as a
        # department is worse for matching than no location at all.
        SelectorSet(
            container=JOB_LINK,
            title="div > span:first-child",
            url=SELF,
        ),
        # Last resort: the anchor's own text. Keeps a styling rewrite from
        # taking the board to zero, which reads as "this company stopped
        # hiring" rather than as a parser that needs attention.
        SelectorSet(container=JOB_LINK, title=SELF, url=SELF),
    )

    #: ``?page=`` is dropped by the site, so the base class's page-following
    #: would spend a render per attempt re-reading page one. Departments are
    #: the working axis; see :meth:`fetch`.
    paginates: ClassVar[bool] = False

    # -- Fan-out over departments ------------------------------------------

    @staticmethod
    def _stated_total(html: str) -> int | None:
        """How many postings the page says match, or ``None`` if unstated.

        Matched against the page's *text*, not its markup: the summary line is
        assembled from one span per interpolated value, so in the HTML the
        count and the word "roles" are separated by tags and a regex over the
        source finds nothing at all. Hence the ``\\s+`` — stripped out, the
        line reads ``93 roles  across`` with the gaps the tags left behind.
        """
        from bs4 import BeautifulSoup

        found = _TOTAL_RE.search(BeautifulSoup(html, "lxml").get_text(" "))
        if not found:
            return None
        try:
            return int(found.group(1).replace(",", ""))
        except ValueError:
            return None

    def _read(self, result: FetchResult) -> tuple[set[str], list[str]]:
        """Posting URLs and department names from one rendered page.

        Both come out of a single extraction pass. These documents are getting
        on for a megabyte and the fan-out looks at each one several times
        over, so parsing once and returning both answers is worth the slightly
        awkward tuple.

        Departments are read off the rows the page did render, because the
        filter's own options live in a dropdown that is built on click and so
        are absent from the DOM. That covers every department holding a
        posting in the first page — enough to reach the rest, and a department
        missed here surfaces as a logged shortfall rather than as silently
        absent postings.
        """
        urls: set[str] = set()
        departments: list[str] = []
        for job in self.extract_jobs(result):
            if job.url:
                urls.add(job.url)
            name = (job.department or "").strip()
            if name and name not in departments:
                departments.append(name)
        return urls, departments[:MAX_DEPARTMENT_SLICES]

    def _slice_url(self, department: str) -> str:
        """The career URL filtered to one department, other filters intact."""
        parsed = urlparse(self.company.career_url)
        # Drop any department the configured URL already carries, including
        # the site's own canonical "department[0]" spelling.
        params = [
            (key, value)
            for key, value in parse_qsl(parsed.query)
            if not key.startswith("department")
        ]
        params.append(("department", department))
        return urlunparse(parsed._replace(query=urlencode(params)))

    def fetch(self) -> FetchResult:
        """Render the board, then fill in what the pager hides.

        Pages are concatenated into the first result rather than returned
        separately, matching what the other HTML adapters do: selectors are
        container-scoped and results collapse by URL, so one combined document
        extracts exactly as the parts would.
        """
        first = super().fetch()
        total = self._stated_total(first.text)
        seen, departments = self._read(first)

        # Nothing hidden: either the page stated a total we already have, or it
        # stated nothing and returned less than a full page.
        if total is None:
            if len(seen) >= PAGE_SIZE:
                self.log.warning("rippling.total_unknown", fetched=len(seen))
            return first
        if len(seen) >= total:
            return first

        self.log.debug(
            "rippling.fanning_out",
            stated=total,
            fetched=len(seen),
            slices=len(departments),
        )

        combined = [first.text]
        for department in departments:
            try:
                sliced = self.fetcher.fetch(
                    self._slice_url(department),
                    strategy=first.strategy,
                    wait_for_selector=self.wait_for_selector(),
                    wait_until=self.wait_until(),
                    settle_ms=self.settle_ms(),
                )
            except Exception as exc:
                self.log.debug(
                    "rippling.slice_failed", department=department, error=str(exc)
                )
                continue

            found, _ = self._read(sliced)
            if not found - seen:
                continue
            seen |= found
            combined.append(sliced.text)

            # A slice that fills a whole page is itself truncated, and there is
            # no parameter left to narrow it with.
            stated = self._stated_total(sliced.text)
            if stated is not None and stated > PAGE_SIZE:
                self.log.warning(
                    "rippling.department_over_page_size",
                    department=department,
                    stated=stated,
                    page_size=PAGE_SIZE,
                )

        if len(seen) < total:
            # Reported rather than swallowed: a short board otherwise reads as
            # a company that stopped hiring.
            self.log.warning(
                "rippling.board_truncated", stated=total, fetched=len(seen)
            )

        self.log.debug("rippling.fanned_out", pages=len(combined), jobs=len(seen))
        first.text = "\n".join(combined)
        return first

    def wait_until(self) -> str | None:
        """Do not wait for network idle: this page never reaches it.

        Measured — ``page.goto(..., wait_until="networkidle")`` times out at
        45s here every time, so the shared default reported this board as a
        render failure rather than scraping it. The page keeps connections
        open after the listing is on screen, so idle is simply the wrong
        signal; ``wait_for_selector`` below is the right one.
        """
        return "domcontentloaded"

    def settle_ms(self) -> int | None:
        """Let the filtered listing land before snapshotting the DOM.

        Necessary, not belt-and-braces. The first job link appears while the
        page is still showing an unfiltered, partial board: an unsettled
        snapshot of the Bangalore URL reported 734 roles (the global board)
        and yielded 18 rows. With this wait it reports 93 and yields 50 --
        the page's own maximum.
        """
        return 4000

    def wait_for_selector(self) -> str | None:
        """Wait for the listing, not for the page.

        With ``domcontentloaded`` above, this is what actually establishes
        that the rows have arrived: the shell is on screen long before Algolia
        answers, so without it the board extracts empty.
        """
        return JOB_LINK
