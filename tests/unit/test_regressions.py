"""Regressions for bugs that shipped once and must not return.

Each test names the failure it prevents rather than the function it calls —
these exist because something was silently wrong, not because a signature
needed covering.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.orm import Session

from app.models.company import Company
from app.models.enums import (
    ATSType,
    EmploymentType,
    ExtractionTier,
    RemoteType,
    SalaryPeriod,
    SeniorityLevel,
)
from app.models.job import Job
from app.normalization.fields import parse_years_required
from app.normalization.salary import parse_salary
from app.scrapers.adapters.greenhouse import extract_board_token
from app.utils.text import strip_html


class TestEnumsSurviveTheDatabase:
    """Enum columns were plain ``String``, so anything *loaded* came back a str.

    Nothing caught it, because tests mostly assert against objects they just
    built in memory. In a worker — which always loads — ``profile.seniority``
    would be ``'mid'``, and ``.rank`` would raise ``AttributeError`` mid-scan.
    """

    def test_job_enums_load_as_enum_members(
        self, db_session: Session, company: Company
    ) -> None:
        db_session.add(
            Job(
                company_id=company.id,
                title="Backend Engineer",
                url="https://x.com/j1",
                content_hash=uuid.uuid4().hex,
                remote_type=RemoteType.HYBRID,
                employment_type=EmploymentType.FULL_TIME,
                seniority=SeniorityLevel.SENIOR,
                salary_period=SalaryPeriod.YEAR,
                extraction_tier=ExtractionTier.API,
            )
        )
        db_session.commit()
        # Drop the identity map so the row is genuinely re-read.
        db_session.expunge_all()

        job = db_session.query(Job).one()
        assert isinstance(job.remote_type, RemoteType)
        assert isinstance(job.employment_type, EmploymentType)
        assert isinstance(job.seniority, SeniorityLevel)
        assert isinstance(job.salary_period, SalaryPeriod)
        assert isinstance(job.extraction_tier, ExtractionTier)

    def test_seniority_rank_works_on_a_loaded_row(
        self, db_session: Session, profile: object
    ) -> None:
        """``.rank`` on a plain string is an AttributeError inside a worker."""
        from app.models.user import UserProfile

        db_session.commit()
        db_session.expunge_all()

        loaded = db_session.query(UserProfile).one()
        assert loaded.seniority.rank == SeniorityLevel.MID.rank

    def test_identity_comparison_holds_after_a_reload(
        self, db_session: Session
    ) -> None:
        """``company.ats_type is ATSType.GREENHOUSE`` must stay true."""
        db_session.add(
            Company(
                name="X",
                career_url="https://boards.greenhouse.io/x",
                website="greenhouse.io",
                ats_type=ATSType.GREENHOUSE,
            )
        )
        db_session.commit()
        db_session.expunge_all()

        loaded = db_session.query(Company).one()
        assert loaded.ats_type is ATSType.GREENHOUSE


class TestTasksBindToTheConfiguredBroker:
    """``.delay()`` from the API process published to nowhere.

    ``@shared_task`` binds to the *current* Celery app. Workers get ours from
    `-A`; the API process did not, so it fell back to Celery's default app
    (broker ``None`` → ``amqp://localhost``) and every enqueue was refused.
    Invisible in a worker-only test, and invisible in production too, because
    enqueue failures are non-fatal by design.
    """

    def test_tasks_use_the_application_broker(self) -> None:
        from app.core.config import get_settings
        from app.scheduler.tasks import detect_company, scan_company

        expected = get_settings().celery_broker_url
        for task in (detect_company, scan_company):
            assert task.app.conf.broker_url == expected, (
                f"{task.name} is bound to {task.app.main!r}, not the configured app"
            )


class TestDoublyEscapedHtml:
    """Greenhouse returns HTML that has itself been HTML-escaped.

    Stripping tags before decoding entities saw no tags at all, and the later
    unescape resurrected them as literal text — so every Greenhouse
    description reached the user with ``<strong>`` in it.
    """

    def test_escaped_markup_is_fully_stripped(self) -> None:
        raw = "&lt;p&gt;We use &lt;strong&gt;Python&lt;/strong&gt; and AWS.&lt;/p&gt;"
        result = strip_html(raw)
        assert "<strong>" not in result
        assert "&lt;" not in result
        assert result == "We use Python and AWS."

    def test_plain_markup_still_works(self) -> None:
        assert strip_html("<p>Hello <b>world</b></p>") == "Hello world"

    def test_block_boundaries_become_line_breaks(self) -> None:
        result = strip_html("<li>First</li><li>Second</li>")
        assert result.splitlines() == ["First", "Second"]

    def test_entities_that_are_not_markup_survive(self) -> None:
        assert strip_html("Ben &amp; Jerry&rsquo;s") == "Ben & Jerry’s"


class TestUnseparatedSalaries:
    """``150000`` parsed as ``150``.

    The separated branch of the number pattern used ``*`` rather than ``+``, so
    it matched the first three digits and won the alternation before the plain
    ``\\d+`` branch was ever tried. Silent, and invisible to any salary filter.
    """

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("USD 150000", 150_000),
            ("150000 - 200000 per year", 150_000),
            ("$95000/year", 95_000),
            ("120,000", 120_000),
            ("1250000", 1_250_000),
        ],
    )
    def test_unseparated_numbers_keep_their_magnitude(
        self, text: str, expected: int
    ) -> None:
        assert parse_salary(text).minimum == expected


class TestGreenhouseEmbedToken:
    """``embed`` was extracted as the board slug.

    The bare-board pattern was tried first and happily matched the literal
    ``embed`` path segment, so embedded boards resolved to a board token that
    does not exist — and every scrape 404'd.
    """

    @pytest.mark.parametrize(
        "source",
        [
            "https://boards.greenhouse.io/embed/job_board?for=acme",
            "https://boards.greenhouse.io/embed/job_board/js?for=acme",
            '<script src="https://boards.greenhouse.io/embed/job_board/js?for=acme"></script>',
        ],
    )
    def test_embed_forms_yield_the_real_token(self, source: str) -> None:
        assert extract_board_token(source) == "acme"

    def test_bare_board_url_still_works(self) -> None:
        assert extract_board_token("https://boards.greenhouse.io/acme") == "acme"


class TestBareYearsRequirements:
    """Requiring the literal word "experience" matched almost nothing.

    Real bullets say "3+ years of Python", not "3+ years of experience", so the
    parser returned ``None`` for most postings and seniority inference silently
    stopped working.
    """

    def test_bare_years_are_found(self) -> None:
        assert parse_years_required("3+ years of Python") == 3

    def test_lowest_requirement_wins(self) -> None:
        text = "5+ years overall, 3+ years of Python, 8 years preferred"
        assert parse_years_required(text) == 3

    def test_explicit_experience_phrasing_beats_incidental_numbers(self) -> None:
        """A company's age must not become its experience requirement."""
        text = "Founded 12 years ago. You have 4+ years of experience."
        assert parse_years_required(text) == 4

    def test_ago_is_ignored_when_nothing_else_is_stated(self) -> None:
        assert parse_years_required("We were founded 12 years ago.") is None


class TestSkillsAreReportedNotScored:
    """Skills must never move the score — only title, experience, location do.

    They used to carry 40% of the weight, which meant the ranking largely
    reflected how verbosely each board writes its ads: a company publishing a
    full spec beat one publishing a 300-character teaser for the same role.
    Skills are still surfaced so the overlap is visible at a glance.
    """

    def _job(self, company_id, title: str, description: str):
        import uuid as _uuid

        from app.models.job import Job

        return Job(
            company_id=company_id,
            title=title,
            url=f"https://x.com/{_uuid.uuid4().hex[:8]}",
            location_raw="Bangalore, India",
            location_city="Bangalore",
            description=description,
            content_hash=_uuid.uuid4().hex,
        )

    def test_identical_roles_score_the_same_whatever_the_skill_overlap(
        self, company, profile
    ) -> None:
        from app.matcher.rule_matcher import RuleMatcher

        matcher = RuleMatcher()
        rich = self._job(
            company.id, "Backend Engineer", "Python, Java, AWS, Docker, SQL, React."
        )
        bare = self._job(company.id, "Backend Engineer", "Cobol and Fortran only.")

        assert matcher.score(rich, profile).score == matcher.score(bare, profile).score

    def test_a_teaser_is_not_penalised_against_a_full_spec(
        self, company, profile
    ) -> None:
        from app.matcher.rule_matcher import RuleMatcher

        matcher = RuleMatcher()
        teaser = self._job(company.id, "Backend Engineer", "Join our team.")
        full = self._job(
            company.id, "Backend Engineer", "Python and AWS. " + ("Detail. " * 200)
        )
        assert matcher.score(teaser, profile).score == matcher.score(full, profile).score

    def test_skills_are_still_reported(self, company, profile) -> None:
        from app.matcher.rule_matcher import RuleMatcher

        job = self._job(company.id, "Backend Engineer", "We use Python and AWS daily.")
        result = RuleMatcher().score(job, profile)
        assert "Python" in result.matched_skills
        assert "AWS" in result.matched_skills
        assert result.missing_skills, "unmatched profile skills should be listed"


class TestSeniorityIsReadCorrectly:
    """Three ways an over-senior role slipped through as a match.

    Adobe's "Software Development Engineer 4 - Fullstack - Backend heavy"
    wants 8+ years and scored 0.85 for a two-year candidate.
    """

    def test_numeric_ladder_position_is_a_level(self) -> None:
        """"Engineer 4" carried no seniority word, so it parsed as unknown —
        which then scored as mid-level."""
        from app.normalization.fields import parse_seniority

        assert parse_seniority("Software Development Engineer 4 - Fullstack") is (
            SeniorityLevel.STAFF
        )
        assert parse_seniority("Software Development Engineer.5") is (
            SeniorityLevel.PRINCIPAL
        )

    def test_member_of_technical_staff_is_not_staff_level(self) -> None:
        """A job family, not a rung. Reading it as Staff inverted a whole ladder."""
        from app.normalization.fields import parse_seniority

        assert parse_seniority("Member of Technical Staff II") is SeniorityLevel.JUNIOR
        assert parse_seniority("Staff Backend Engineer") is SeniorityLevel.STAFF

    def test_seniority_stated_in_the_body_is_used(self) -> None:
        """The teaser said "Senior Software Development Engineer" and we
        ignored it, because only years-of-experience was consulted."""
        from app.normalization.fields import parse_seniority

        teaser = (
            "Join our team as a Senior Software Development Engineer, Fullstack, "
            "and lead the design of backend features. Mentor junior talent."
        )
        assert parse_seniority("Software Development Engineer", teaser) is (
            SeniorityLevel.SENIOR
        )

    def test_prose_about_the_team_is_not_the_role_level(self) -> None:
        from app.normalization.fields import seniority_from_prose

        assert seniority_from_prose("You will mentor junior talent daily.") is (
            SeniorityLevel.UNKNOWN
        )

    def test_over_senior_roles_are_vetoed_not_merely_ranked_down(
        self, company, profile
    ) -> None:
        from app.matcher.rule_matcher import RuleMatcher
        from app.models.job import Job

        profile.seniority = SeniorityLevel.JUNIOR
        profile.max_seniority_gap = 1
        job = Job(
            company_id=company.id,
            title="Software Development Engineer 4 - Fullstack",
            url="https://x.com/j",
            location_raw="Bangalore, India",
            location_city="Bangalore",
            seniority=SeniorityLevel.STAFF,
            content_hash=uuid.uuid4().hex,
        )
        result = RuleMatcher().score(job, profile)
        assert result.vetoed
        assert result.score == 0.0
        assert "levels above" in (result.veto_reason or "")

    def test_a_one_level_stretch_is_still_allowed(self, company, profile) -> None:
        from app.matcher.rule_matcher import RuleMatcher
        from app.models.job import Job

        profile.seniority = SeniorityLevel.JUNIOR
        profile.max_seniority_gap = 1
        job = Job(
            company_id=company.id,
            title="Backend Engineer",
            url="https://x.com/j2",
            location_raw="Bangalore, India",
            location_city="Bangalore",
            seniority=SeniorityLevel.MID,
            content_hash=uuid.uuid4().hex,
        )
        assert not RuleMatcher().score(job, profile).vetoed


class TestInsertedJobsStayEditable:
    """``insert_new`` returned transient objects on PostgreSQL.

    The bulk path uses a Core ``INSERT``, which attaches nothing to the
    session. Callers then mutated the returned objects — detail enrichment
    filling in a description, a corrected seniority — and every edit was
    discarded at commit. Matching used the in-memory values, so scores and
    stored rows disagreed and nothing raised.
    """

    def test_returned_jobs_are_attached_to_the_session(
        self, db_session: Session, company: Company
    ) -> None:
        from app.repositories.job import JobRepository

        repo = JobRepository(db_session)
        fresh = repo.insert_new(
            [
                Job(
                    company_id=company.id,
                    title="Backend Engineer",
                    url="https://x.com/j1",
                    content_hash=uuid.uuid4().hex,
                )
            ]
        )
        assert len(fresh) == 1
        assert fresh[0] in db_session, "returned job must be session-attached"

        fresh[0].description = "Requires 8+ years of experience."
        db_session.commit()
        db_session.expunge_all()

        reloaded = db_session.query(Job).one()
        assert reloaded.description == "Requires 8+ years of experience."


class TestRobotsLongestMatchWins:
    """``urllib.robotparser`` resolves conflicts by file order, not specificity.

    The blanket-disallow-plus-specific-allow pattern is everywhere — Microsoft's
    careers site publishes exactly it — and reading it in file order refuses a
    path we are explicitly invited to fetch. RFC 9309: longest pattern wins,
    Allow breaks ties.
    """

    MICROSOFT = """
    User-agent: *
    Disallow: /
    Allow: /$
    Allow: /careers
    Allow: /api/apply
    """

    def test_specific_allow_beats_blanket_disallow(self) -> None:
        from app.scrapers.robots import RobotsFile

        robots = RobotsFile(self.MICROSOFT)
        assert robots.can_fetch("/careers?start=0&location=Bengaluru")
        assert robots.can_fetch("/api/apply/v2/jobs")
        assert not robots.can_fetch("/candidate/profile")

    def test_root_anchor_is_honoured(self) -> None:
        from app.scrapers.robots import RobotsFile

        robots = RobotsFile(self.MICROSOFT)
        assert robots.can_fetch("/")
        assert not robots.can_fetch("/something-else")

    def test_empty_disallow_permits_everything(self) -> None:
        from app.scrapers.robots import RobotsFile

        assert RobotsFile("User-agent: *\nDisallow:").can_fetch("/anything")

    def test_wildcards_and_end_anchor(self) -> None:
        from app.scrapers.robots import RobotsFile

        robots = RobotsFile("User-agent: *\nDisallow: /*.pdf$\nAllow: /")
        assert not robots.can_fetch("/files/report.pdf")
        assert robots.can_fetch("/files/report.pdf?download=1")
        assert robots.can_fetch("/files/report.html")

    def test_named_agent_group_replaces_the_wildcard_group(self) -> None:
        from app.scrapers.robots import RobotsFile

        robots = RobotsFile(
            "User-agent: *\nDisallow: /\n\nUser-agent: examplebot\nAllow: /\n"
        )
        assert robots.can_fetch("/jobs", "examplebot/1.0")
        assert not robots.can_fetch("/jobs", "Mozilla/5.0")

    def test_a_plain_disallow_still_blocks(self) -> None:
        from app.scrapers.robots import RobotsFile

        robots = RobotsFile("User-agent: *\nDisallow: /private\nAllow: /")
        assert not robots.can_fetch("/private/data")
        assert robots.can_fetch("/public/data")


class TestTrailingSlashIsPreserved:
    """Canonicalisation stripped trailing slashes, which changes the resource.

    ``jobs.uber.com/en/jobs/`` returns 200; ``/en/jobs`` returns 403. The
    slash is part of the path, not tracking noise, and removing it made a
    working portal unfetchable.
    """

    def test_trailing_slash_survives(self) -> None:
        from app.utils.urls import canonicalize_url

        assert canonicalize_url("https://jobs.uber.com/en/jobs/?location=X") == (
            "https://jobs.uber.com/en/jobs/?location=X"
        )

    def test_absent_slash_is_not_added(self) -> None:
        from app.utils.urls import canonicalize_url

        assert canonicalize_url("https://x.com/jobs/5") == "https://x.com/jobs/5"

    def test_tracking_parameters_are_still_stripped(self) -> None:
        from app.utils.urls import canonicalize_url

        assert canonicalize_url("https://x.com/jobs/?utm_source=li&id=7") == (
            "https://x.com/jobs/?id=7"
        )


class TestRedislessFallbacks:
    """A cron runner has no Redis, and both Redis-backed helpers failed badly.

    The rate limiter failed *open*, letting every request through unthrottled
    from a datacentre address — the environment where boards are least
    forgiving. The budget tracker failed *closed*, reporting the breaker open
    and disabling the LLM tier permanently rather than for an outage.
    """

    @staticmethod
    def _offline_limiter(rpm: int):
        import redis

        from app.scrapers.rate_limit import RateLimiter

        class Unreachable:
            def register_script(self, _src):
                def _raise(*_a, **_k):
                    raise redis.ConnectionError("Connection refused")

                return _raise

        return RateLimiter(client=Unreachable(), requests_per_minute=rpm)  # type: ignore[arg-type]

    def test_limiter_still_throttles_without_redis(self) -> None:
        limiter = self._offline_limiter(rpm=2)

        assert limiter.try_acquire("example.com")[0] is True
        assert limiter.try_acquire("example.com")[0] is True
        allowed, wait = limiter.try_acquire("example.com")
        assert allowed is False
        assert wait > 0

    def test_limiter_buckets_are_per_domain(self) -> None:
        limiter = self._offline_limiter(rpm=1)

        assert limiter.try_acquire("a.com")[0] is True
        assert limiter.try_acquire("a.com")[0] is False
        # A different board must not inherit the first one's exhausted bucket.
        assert limiter.try_acquire("b.com")[0] is True

    def test_budget_does_not_report_the_breaker_open_without_redis(self) -> None:
        import redis

        from app.llm.budget import BudgetTracker

        class Unreachable:
            def get(self, *_a, **_k):
                raise redis.ConnectionError("Connection refused")

        tracker = BudgetTracker(client=Unreachable())  # type: ignore[arg-type]
        status = tracker.status()

        assert status.breaker_open is False
        assert status.exhausted is False

    def test_budget_still_counts_spend_in_process(self) -> None:
        import redis

        from app.llm.budget import BudgetTracker

        class Unreachable:
            def get(self, *_a, **_k):
                raise redis.ConnectionError("Connection refused")

            def pipeline(self):
                raise redis.ConnectionError("Connection refused")

        tracker = BudgetTracker(client=Unreachable())  # type: ignore[arg-type]
        tracker.record(0.25)
        tracker.record(0.25)

        assert tracker.status().spent_usd == 0.5


class TestWorkdayJobUrlKeepsTheSiteSegment:
    """Every Visa link we sent for weeks was a 404.

    ``externalPath`` is an absolute path ("/job/IN---Bengaluru-India/X_REF1"),
    and ``urljoin`` replaces the base's whole path with it — dropping the site
    segment the tenant requires. The result was a well-formed URL that 404s,
    which is worse than no URL: it reaches the person before anything notices.
    """

    @staticmethod
    def _jobs(career_url: str, entries: list[dict]) -> list:
        from app.models.company import Company
        from app.models.enums import ATSType, ScrapingStrategy
        from app.scrapers.adapters.workday import WorkdayScraper
        from app.scrapers.fetcher import FetchResult

        company = Company(
            name="Visa",
            career_url=career_url,
            website="visa.com",
            ats_type=ATSType.WORKDAY,
        )
        result = FetchResult(
            url=career_url,
            final_url=career_url,
            status_code=200,
            text="",
            content_type="application/json",
            strategy=ScrapingStrategy.API,
            fetch_ms=1,
            json_body={"jobPostings": entries},
        )
        return WorkdayScraper(company, None).extract_jobs(result)

    def test_site_segment_survives(self) -> None:
        jobs = self._jobs(
            "https://visa.wd5.myworkdayjobs.com/Visa?locationCountry=c4f78",
            [{
                "title": "Sr. SW Engineer",
                "externalPath": "/job/IN---Bengaluru-India/Sr-SW-Engineer_REF087773W",
                "bulletFields": ["REF087773W"],
            }],
        )

        assert jobs[0].url == (
            "https://visa.wd5.myworkdayjobs.com/Visa"
            "/job/IN---Bengaluru-India/Sr-SW-Engineer_REF087773W"
        )

    def test_locale_prefixed_career_url_resolves_to_the_same_site(self) -> None:
        jobs = self._jobs(
            "https://visa.wd5.myworkdayjobs.com/en-US/Visa",
            [{"title": "X", "externalPath": "/job/A/X_REF1", "bulletFields": ["REF1"]}],
        )

        assert jobs[0].url == "https://visa.wd5.myworkdayjobs.com/Visa/job/A/X_REF1"

    def test_remote_type_is_read_from_the_listing(self) -> None:
        jobs = self._jobs(
            "https://visa.wd5.myworkdayjobs.com/Visa",
            [{
                "title": "X",
                "externalPath": "/job/A/X_REF1",
                "bulletFields": ["REF1"],
                "remoteType": "Hybrid",
            }],
        )

        assert jobs[0].remote == "Hybrid"

    def test_a_posting_without_a_path_has_no_url_rather_than_a_wrong_one(self) -> None:
        jobs = self._jobs(
            "https://visa.wd5.myworkdayjobs.com/Visa",
            [{"title": "X", "bulletFields": ["REF1"]}],
        )

        assert jobs[0].url is None


class TestDashboardOnSqlite:
    """The dashboard crashed on the runner while passing locally.

    Postgres round-trips ``timestamptz`` as an aware datetime; SQLite has no
    timezone type and returns naive ones for the same column. Subtracting an
    aware ``utcnow()`` from a naive stored timestamp raises — so the page
    worked against the development database and failed on every hosted run.
    The tests use SQLite, which is the backend that has the problem.
    """

    def test_summary_handles_naive_timestamps(self, db_session) -> None:
        from app.dashboard import build_summary
        from app.models.company import Company
        from app.models.enums import ATSType, ScrapeStatus
        from app.repositories.scrape_run import ScrapeRunRepository

        company = Company(
            name="Visa",
            career_url="https://visa.wd5.myworkdayjobs.com/Visa",
            website="visa.com",
            ats_type=ATSType.WORKDAY,
        )
        db_session.add(company)
        db_session.flush()
        run = ScrapeRunRepository(db_session).open_run(company.id)
        run.status = ScrapeStatus.SUCCESS
        run.jobs_found = 789
        db_session.flush()

        summary = build_summary(db_session, match_threshold=0.6)

        assert summary["totals"]["portals"] == 1
        assert summary["portals"][0]["health"] == "ok"
        assert summary["portals"][0]["jobs_found"] == 789

    def test_as_aware_leaves_aware_timestamps_alone(self) -> None:
        from datetime import UTC, datetime

        from app.utils.time import as_aware

        aware = datetime(2026, 9, 23, 12, 0, tzinfo=UTC)
        assert as_aware(aware) is aware
        assert as_aware(datetime(2026, 9, 23, 12, 0)) == aware
        assert as_aware(None) is None


class TestDashboardFollowsTheConfiguredPortals:
    """The health page hid exactly the portals that were broken.

    A portal that fails often enough is deactivated by the failure backoff,
    and the page listed only active companies — so Uber and Salesforce
    disappeared from it at the moment they started failing. Meanwhile a
    portal removed from portals.txt lingered in the database and kept
    reporting itself as failing.
    """

    @staticmethod
    def _company(db_session, name: str, url: str, *, active: bool):
        from app.models.company import Company
        from app.models.enums import ATSType, ScrapeStatus
        from app.repositories.scrape_run import ScrapeRunRepository

        company = Company(
            name=name, career_url=url, website="x.com",
            ats_type=ATSType.GENERIC_HTML, is_active=active,
        )
        db_session.add(company)
        db_session.flush()
        run = ScrapeRunRepository(db_session).open_run(company.id)
        run.status = ScrapeStatus.SUCCESS
        db_session.flush()
        return company

    def test_a_deactivated_portal_still_appears(self, db_session) -> None:
        from app.dashboard import build_summary

        self._company(db_session, "Salesforce", "https://sf.example/jobs", active=False)

        summary = build_summary(
            db_session, match_threshold=0.6, portal_urls=["https://sf.example/jobs"]
        )

        assert [p["name"] for p in summary["portals"]] == ["Salesforce"]
        assert summary["portals"][0]["health"] == "paused"
        assert summary["totals"]["failing"] == 1

    def test_a_portal_removed_from_the_file_drops_off(self, db_session) -> None:
        from app.dashboard import build_summary

        self._company(db_session, "Northwind", "http://localhost:8080/c.html", active=True)
        self._company(db_session, "Groww", "https://groww.example/jobs", active=True)

        summary = build_summary(
            db_session, match_threshold=0.6, portal_urls=["https://groww.example/jobs"]
        )

        assert [p["name"] for p in summary["portals"]] == ["Groww"]


class TestSmartRecruitersLinksToAPageNotTheApi:
    """PhonePe alerts linked to the API record instead of the job page.

    Every posting carries a ``ref`` field that looks like the link you want.
    It is the API's self-link: it answers 200 with JSON, so the URL was
    well-formed, reachable, and showed the recipient raw JSON. A status check
    could never have caught it — only the content type can.

    The cause underneath was quieter: the company token was read from a
    top-level ``company`` key that the postings response does not have, so it
    resolved to None and sent every link down the ``ref`` branch.
    """

    @staticmethod
    def _jobs(entries: list[dict]) -> list:
        from app.models.company import Company
        from app.models.enums import ATSType, ScrapingStrategy
        from app.scrapers.adapters.smartrecruiters import SmartRecruitersScraper
        from app.scrapers.fetcher import FetchResult

        company = Company(
            name="PhonePe",
            career_url="https://jobs.smartrecruiters.com/PHONEPELIMITED",
            website="phonepe.com",
            ats_type=ATSType.SMARTRECRUITERS,
        )
        result = FetchResult(
            url="x", final_url="x", status_code=200, text="",
            content_type="application/json",
            strategy=ScrapingStrategy.API, fetch_ms=1,
            json_body={"content": entries},
        )
        return SmartRecruitersScraper(company, None).extract_jobs(result)

    def test_the_api_self_link_is_never_used(self) -> None:
        jobs = self._jobs([{
            "id": "1000000000004647",
            "name": "Software Engineer (3-5 years), Symphony",
            "ref": (
                "https://api.smartrecruiters.com/v1/companies"
                "/PHONEPELIMITED/postings/1000000000004647"
            ),
        }])

        assert "api.smartrecruiters.com" not in jobs[0].url
        assert jobs[0].url == (
            "https://jobs.smartrecruiters.com/PHONEPELIMITED/1000000000004647"
        )

    def test_an_explicit_posting_url_wins(self) -> None:
        jobs = self._jobs([{
            "id": "1",
            "name": "X",
            "postingUrl": "https://careers.phonepe.com/jobs/1",
            "ref": "https://api.smartrecruiters.com/v1/companies/X/postings/1",
        }])

        assert jobs[0].url == "https://careers.phonepe.com/jobs/1"

    def test_a_posting_published_under_another_identifier_uses_it(self) -> None:
        jobs = self._jobs([{
            "id": "7",
            "name": "X",
            "company": {"identifier": "OTHERCO"},
        }])

        assert jobs[0].url == "https://jobs.smartrecruiters.com/OTHERCO/7"


class TestEmbeddedJsonHarvestsWrappedRecords:
    """An in-house board rendered into __NEXT_DATA__ extracted nothing.

    Three separate reasons, all of which a custom careers site can hit:
    each record kept its URL inside a "data" envelope while its title sat
    outside, so the URL lookup failed and every record was discarded; the
    payload also carried a larger INTERNAL board, which "largest list wins"
    would have preferred over the public one; and the description was an
    object keyed by audience rather than a string.
    """

    BASE = "https://example.com/careers/work-with-us"

    def _payload(self, **extra):
        return {
            "props": {
                "pageProps": {
                    "regularJobs": [
                        {
                            "id": 6952,
                            "displayName": "Software Engineer (Windows Engineering)",
                            "office": [{"abbreviation": "HYD", "name": "Hyderabad"}],
                            "data": {
                                "jobUrl": "Software-Engineer-Windows-Engineering-6952",
                                "jobDescription": {
                                    "websiteDescription": "<p>Build things.</p>"
                                },
                            },
                        }
                    ],
                    **extra,
                }
            }
        }

    def _extract(self, payload):
        import json

        from app.extractors.embedded_json import extract_embedded_jobs

        html = (
            '<html><body><script id="__NEXT_DATA__" type="application/json">'
            f"{json.dumps(payload)}</script></body></html>"
        )
        return extract_embedded_jobs(html, self.BASE)

    def test_a_url_inside_an_envelope_is_found(self) -> None:
        jobs = self._extract(self._payload())

        assert len(jobs) == 1
        assert jobs[0].title == "Software Engineer (Windows Engineering)"
        assert jobs[0].url == (
            "https://example.com/careers/Software-Engineer-Windows-Engineering-6952"
        )
        assert jobs[0].location == "Hyderabad"
        assert "Build things." in (jobs[0].description or "")

    def test_the_internal_board_loses_to_the_public_one(self) -> None:
        internal = [
            {"id": i, "displayName": f"Internal role {i}", "data": {"jobUrl": f"i-{i}"}}
            for i in range(50)
        ]

        jobs = self._extract(self._payload(internalJobs=internal))

        assert len(jobs) == 1
        assert "Internal" not in jobs[0].title

    def test_a_named_job_list_beats_a_longer_anonymous_one(self) -> None:
        noise = {
            "unrelated": [
                {"displayName": f"Row {i}", "data": {"jobUrl": f"n-{i}"}}
                for i in range(30)
            ]
        }

        jobs = self._extract(self._payload(**noise))

        assert len(jobs) == 1
        assert jobs[0].title.startswith("Software Engineer")


class TestWorkdayPassesUrlFiltersAsFacets:
    """Workday boards were fetched whole, then filtered locally.

    The CXS endpoint takes filters as ``appliedFacets`` while the public URL
    carries them as query parameters, and the adapter sent an empty object.
    Any tenant with more postings than MAX_PAGES * PAGE_SIZE was silently
    truncated at the cap — Target has 2,000 worldwide and 67 in India — and
    Workday does not sort by location, so the postings lost were arbitrary.
    """

    @staticmethod
    def _facets(career_url: str) -> dict:
        from app.models.company import Company
        from app.models.enums import ATSType
        from app.scrapers.adapters.workday import WorkdayScraper

        company = Company(
            name="Target", career_url=career_url, website="target.com",
            ats_type=ATSType.WORKDAY,
        )
        return WorkdayScraper(company, None)._applied_facets()

    def test_a_location_facet_is_forwarded(self) -> None:
        facets = self._facets(
            "https://target.wd5.myworkdayjobs.com/targetcareers"
            "?Location_Country=c4f78be1a8f14da0ab49ce1162348a5e"
        )

        assert facets == {"Location_Country": ["c4f78be1a8f14da0ab49ce1162348a5e"]}

    def test_an_unfiltered_url_sends_no_facets(self) -> None:
        assert self._facets("https://target.wd5.myworkdayjobs.com/targetcareers") == {}

    def test_ui_state_is_not_sent_as_a_facet(self) -> None:
        """The endpoint rejects the whole request if handed a non-facet key."""
        facets = self._facets(
            "https://visa.wd5.myworkdayjobs.com/Visa?locationCountry=abc&q=engineer&sort=desc"
        )

        assert facets == {"locationCountry": ["abc"]}


class TestSuccessFactorsCareerSiteBuilder:
    """A SuccessFactors tenant extracted nothing at every selector tier.

    It was not a themed variant of the server-rendered site the adapter knew.
    Career Site Builder ships a search page with no postings in it and fetches
    them from /services/recruiting/v1/jobs, so no selector could ever match.

    The paging key was the trap. ``from``, ``offset`` and ``start`` are all
    accepted and silently ignored, so every page returned page one. The result
    order is also unstable between identical calls, which means "the ids
    changed" does not prove paging worked — only distinct coverage does:
    across ten pages, ``pageNumber`` yielded 73 distinct ids where the others
    yielded 16, against 16 for the same call repeated.
    """

    URL = (
        "https://jobs.standardchartered.com/search/?skillsSearch=false"
        "&facetFilters=%7B%22jobLocationCity%22%3A%5B%22Bangalore%22%5D%7D&pageNumber=0"
    )

    @staticmethod
    def _scraper(career_url: str):
        from app.models.company import Company
        from app.models.enums import ATSType
        from app.scrapers.adapters.successfactors import SuccessFactorsScraper

        company = Company(
            name="Standard Chartered", career_url=career_url,
            website="sc.com", ats_type=ATSType.SUCCESSFACTORS,
        )
        return SuccessFactorsScraper(company, None)

    def test_facet_filters_are_carried_from_the_url(self) -> None:
        """Dropping them fetches the global board: 1,039 against 100."""
        assert self._scraper(self.URL)._csb_filters() == {"jobLocationCity": ["Bangalore"]}

    def test_an_unfiltered_url_sends_no_filters(self) -> None:
        assert self._scraper("https://jobs.standardchartered.com/search/")._csb_filters() == {}

    def test_malformed_filters_do_not_raise(self) -> None:
        bad = "https://jobs.standardchartered.com/search/?facetFilters=not-json"
        assert self._scraper(bad)._csb_filters() == {}

    def test_json_rows_become_jobs_with_working_links(self) -> None:
        """The slug arrives percent-encoded but carrying HTML entities.

        Leaving the entity in puts a literal "&amp;" in the link. Verified in
        a browser that the unescaped form opens the posting.
        """
        payload = {
            "jobSearchResult": [
                {"response": {
                    "id": "52404",
                    "unifiedStandardTitle": "Senior Manager, Deal Advisory &amp; Research COE",
                    "urlTitle": "Senior-Manager%2C-Deal-Advisory-&amp;-Research-COE",
                    "jobLocationShort": ["Bangalore, IND "],
                    "mfield1": ["Corporate & Commercial Banking"],
                    "unifiedStandardStart": "11/09/2026",
                }}
            ],
            "totalJobs": 1,
        }
        jobs = self._scraper(self.URL)._jobs_from_csb(payload)

        assert jobs[0].title == "Senior Manager, Deal Advisory & Research COE"
        assert jobs[0].url == (
            "https://jobs.standardchartered.com/job/"
            "Senior-Manager%2C-Deal-Advisory-&-Research-COE/52404-en_GB"
        )
        assert "&amp;" not in jobs[0].url
        assert jobs[0].external_id == "52404"
        assert jobs[0].location == "Bangalore, IND"

    def test_a_row_without_an_id_gets_no_link(self) -> None:
        payload = {"jobSearchResult": [{"response": {"unifiedStandardTitle": "X"}}]}

        assert self._scraper(self.URL)._jobs_from_csb(payload)[0].url is None

    def test_the_paging_key_is_pageNumber(self) -> None:
        """Pinned because the alternatives fail silently rather than erroring."""
        import inspect

        from app.scrapers.adapters.successfactors import SuccessFactorsScraper

        source = inspect.getsource(SuccessFactorsScraper._csb_page)
        assert '"pageNumber": page' in source


class TestBootstrapCardJobLayout:
    """Titles and URLs extracted; every location came back empty.

    Two conventions the card selector set missed. The container class is often
    "card-job" rather than "job-card", and the location sits in a plain <li>
    inside a meta list with no "location" class on it — only its position in
    the list identifies it.

    The failure mode is the dangerous kind: extraction *succeeds*, the portal
    reports jobs, and every posting silently scores zero on location. It reads
    as "nothing matches you" rather than as a broken selector.
    """

    CARD = """
    <div class="grid job-listing">
      <div class="card card-job"><div class="card-body">
        <h2 class="card-title"><a class="stretched-link"
           href="/en/jobs/r-571628/senior-software-engineer/">Senior Software Engineer</a></h2>
        <ul class="list-inline job-meta">
          <li class="list-inline-item">BENGALURU, Karnātaka</li>
          <li class="list-inline-item">Technology</li>
        </ul>
      </div></div>
    </div>
    """

    def _extract(self, html: str):
        from app.extractors.selector_extractor import extract_with_selectors
        from app.scrapers.adapters.generic_html import GenericHtmlScraper

        for selectors in GenericHtmlScraper.builtin_selectors:
            jobs = extract_with_selectors(
                html, "https://www.wellsfargojobs.com/en/jobs/", selectors
            )
            if jobs and jobs[0].location:
                return jobs
        return []

    def test_location_is_read_from_the_meta_list(self) -> None:
        jobs = self._extract(self.CARD)

        assert jobs, "no selector set produced a located posting"
        assert jobs[0].title == "Senior Software Engineer"
        assert "BENGALURU" in (jobs[0].location or "")
        assert jobs[0].url == (
            "https://www.wellsfargojobs.com/en/jobs/r-571628/senior-software-engineer/"
        )

    def test_the_reversed_class_name_still_matches(self) -> None:
        """"job-card" was already handled; "card-job" was not."""
        jobs = self._extract(self.CARD.replace("card card-job", "job-card"))

        assert jobs and jobs[0].title == "Senior Software Engineer"


class TestBodyMarkersAreCaseInsensitive:
    """A marker written in the platform's own casing used to be unmatchable.

    ``matches_body`` lowered the page and compared the markers verbatim, so a
    marker containing a capital letter could never match anything. All three
    of Oracle's were written as the platform spells them --
    ``CandidateExperience``, ``hcmRestApi``, ``recruitingCEJobRequisitions``
    -- which meant Oracle was never once detected from a page body.

    The visible cost was a tenant behind a vanity domain:
    careers.americanexpress.com has no oraclecloud.com host to match on, so
    with its body markers dead it fell through to generic HTML, extracted
    nothing from an Oracle shell, and was eventually paused by the failure
    backoff. The adapter had worked the whole time.
    """

    def test_a_mixed_case_marker_matches_a_lowercase_page(self) -> None:
        from app.scrapers.adapters.oracle import OracleScraper

        assert OracleScraper.matches_body("...candidateexperience...") is True

    def test_a_mixed_case_marker_matches_its_own_casing(self) -> None:
        from app.scrapers.adapters.oracle import OracleScraper

        assert OracleScraper.matches_body("...CandidateExperience...") is True

    def test_no_adapter_carries_an_unmatchable_marker(self) -> None:
        """The class of bug, not just the instance of it."""
        from app.scrapers.registry import ADAPTERS

        for adapter in ADAPTERS:
            for marker in adapter.body_markers:
                assert adapter.matches_body(f"x{marker}x"), (
                    f"{adapter.__name__} cannot match its own marker {marker!r}"
                )

    def test_a_vanity_domain_oracle_board_is_detected_from_its_body(self) -> None:
        from app.scrapers.detection import detect_from_body

        body = (
            '<html><head><script src="/fscmUI/CandidateExperience/x.js">'
            "</script></head><body></body></html>"
        )
        result = detect_from_body(body, "https://careers.example.com/en/sites/CX_1/jobs")
        assert result is not None
        assert result.ats_type is ATSType.ORACLE


class TestInlineScriptIsNotReadingMatter:
    """A shell that inlines its bundle used to look content-rich.

    ``_text_volume`` estimated visible characters as ``len(text) - tags * 12``,
    which counts an inlined JavaScript bundle as prose. Salesforce's careers
    page is 120 KB of mostly inline script around the words "Skip to content":
    it scored 118,687 visible characters against 44 real ones, so
    ``looks_like_spa`` stayed false, the page was never rendered, and a board
    of 70 postings was read as empty on every scan until the backoff paused
    it.

    ``looks_blocked`` reads the same number, so a challenge page padded with
    script was mis-measured the same way.
    """

    @staticmethod
    def _result(html: str):
        from app.models.enums import ScrapingStrategy
        from app.scrapers.fetcher import FetchResult

        return FetchResult(
            url="https://x.test/jobs",
            final_url="https://x.test/jobs",
            status_code=200,
            text=html,
            content_type="text/html",
            strategy=ScrapingStrategy.HTTP,
            fetch_ms=0,
        )

    def test_inline_script_does_not_count_as_visible_text(self) -> None:
        html = "<html><body><script>" + ("var x=1;" * 5000) + "</script>hi</body></html>"
        assert self._result(html)._text_volume < 100

    def test_inline_style_does_not_count_as_visible_text(self) -> None:
        html = (
            "<html><head><style>"
            + (".a{color:red}" * 4000)
            + "</style></head><body>hi</body></html>"
        )
        assert self._result(html)._text_volume < 100

    def test_real_prose_still_counts(self) -> None:
        html = "<html><body><p>" + ("a job posting about engineering " * 200) + "</p></body></html>"
        assert self._result(html)._text_volume > 5000

    def test_a_shell_is_flagged_even_without_a_framework_marker(self) -> None:
        """Salesforce's shell matches none of the framework markers, so a
        marker-only rule leaves it unrendered. Waiting for the marker list to
        grow is how a working board stays silently empty."""
        html = (
            "<html><head><script>"
            + ("window.config={a:1};" * 2000)
            + "</script></head><body><a href='#main'>Skip to content</a></body></html>"
        )
        result = self._result(html)
        assert len(result.text) > 20_000
        assert result.looks_like_spa is True

    def test_a_content_rich_page_is_not_flagged_as_a_shell(self) -> None:
        html = (
            "<html><head><script>"
            + ("var x=1;" * 2000)
            + "</script></head><body>"
            + ("<p>Senior Backend Engineer, Bengaluru</p>" * 200)
            + "</body></html>"
        )
        result = self._result(html)
        assert result.looks_like_spa is False
