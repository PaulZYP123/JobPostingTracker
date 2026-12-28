"""Verification tests for V5 Task 12: Shared normalization of company names, locations, and URLs."""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest
from dotenv import load_dotenv
from fastapi.testclient import TestClient

from databases.db import DatabaseConfig
from databases.jobs.repository import JobRepository
from databases.normalization import (
    clean_company_display_name,
    clean_location_display,
    clean_url_for_storage,
    company_names_match,
    locations_match,
    normalize_company_name_key,
    normalize_location_key,
    normalize_url_key,
    urls_match,
)
from databases.subscriptions.repository import DuplicateCompanyError, SubscriptionRepository
from databases.users.repository import UserRepository
from services.agent.app import create_app as create_agent_app
from services.agent.service import AgentService
from services.crawler.extractors import DiscoveryResult, RawJobCandidate
from services.crawler.models import CrawlRequest
from services.crawler.service import CrawlerService, _match_scheduled_urls
from services.crawler.utils import compute_content_hash
from services.notification.providers import OutboundEmail, SendResult
from services.notification.service import NotificationService


REPO_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(REPO_ROOT / ".env")


class _RecordingProvider:
    name = "recording"

    def __init__(self) -> None:
        self.sent: list[OutboundEmail] = []

    def send(self, message: OutboundEmail) -> SendResult:
        self.sent.append(message)
        return SendResult(provider_name=self.name, provider_message_id=f"msg-{len(self.sent)}")


@pytest.fixture()
def repos():
    jobs = JobRepository(
        config=DatabaseConfig.from_env(database_override=os.getenv("MYSQL_TEST_DATABASE", "jobalerts_jobs_test"))
    )
    users = UserRepository(
        config=DatabaseConfig.from_env(database_override=os.getenv("MYSQL_USERS_TEST_DATABASE", "jobalerts_users_test"))
    )
    subs = SubscriptionRepository(
        config=DatabaseConfig.from_env(
            database_override=os.getenv("MYSQL_SUBSCRIPTIONS_TEST_DATABASE", "jobalerts_subscriptions_test")
        )
    )
    for r in (jobs, users, subs):
        r.reset_tables()
    yield jobs, users, subs
    for r in (jobs, users, subs):
        r.reset_tables()


def test_company_name_normalization_search_consistency_and_distinct_similar_names(repos) -> None:
    _, _, subs = repos

    # Insert a legacy pre-normalization record directly via SQL (extra spaces, mixed case, diacritics)
    with subs._connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO companies (id, name, career_url, human_review_needed, is_active, created_at, updated_at)
            VALUES (%s, %s, %s, FALSE, TRUE, 100, 100)
            """,
            ("acme_legacy", "  Acme   Labs  ", "HTTP://WWW.AcmeLabs.com/Careers/?utm_source=legacy"),
        )
        cur.execute(
            """
            INSERT INTO companies (id, name, career_url, human_review_needed, is_active, created_at, updated_at)
            VALUES (%s, %s, %s, FALSE, TRUE, 100, 100)
            """,
            ("loreal_legacy", "L’Oréal", "https://careers.loreal.com/jobs"),
        )

    # Similar distinct names MUST remain separate records!
    acme = subs.create_company(company_id="acme", name="  Acme  ", career_url="https://acme.com/careers")
    acme_health = subs.create_company(
        company_id="acme-health", name="Acme   Health", career_url="https://acmehealth.com/careers"
    )
    # Readable display values preserved (whitespace cleaned, capitalization kept)
    assert acme["name"] == "Acme"
    assert acme_health["name"] == "Acme Health"

    # Creating a duplicate matching the legacy unnormalized record is rejected
    with pytest.raises(DuplicateCompanyError):
        subs.create_company(company_id="acme-labs-dup", name="acme labs", career_url="https://other.org/jobs")
    with pytest.raises(DuplicateCompanyError):
        subs.create_company(company_id="loreal-dup", name="L'Oreal", career_url="https://other.org/jobs")

    # Casing, spacing, and diacritics produce consistent search results across normalized & legacy rows
    r1 = [c["id"] for c in subs.search_companies("acme labs")]
    r2 = [c["id"] for c in subs.search_companies("  ACME   LABS  ")]
    r3 = [c["id"] for c in subs.search_companies("AcMe\tLaBs")]
    assert r1 == r2 == r3 == ["acme_legacy"]

    assert [c["id"] for c in subs.search_companies("l'oreal")] == ["loreal_legacy"]
    assert [c["id"] for c in subs.search_companies("L’Oréal")] == ["loreal_legacy"]

    # Broad "acme" search finds all 3 distinct Acme companies cleanly
    assert [c["id"] for c in subs.search_companies("acme")] == ["acme", "acme-health", "acme_legacy"]


def test_location_normalization_equivalents_and_distinct_regions(repos) -> None:
    jobs, users, subs = repos

    # Direct unit assertions on shared normalization
    assert locations_match("San Francisco, California, USA", ["SF, CA"])
    assert locations_match("  San   Francisco,  CA ", ["San Francisco, California"])
    assert locations_match("New York City, NY", ["NYC"])
    assert locations_match("New York, New York, United States", ["New York, NY"])
    assert locations_match("London, England", ["London, UK"])
    assert locations_match("London, United Kingdom", ["London, UK"])
    assert locations_match("Toronto, Ontario, Canada", ["Toronto, ON"])
    assert locations_match("United States (Remote)", ["Remote - US"])
    assert locations_match("Work From Home", ["Remote"])
    assert locations_match("San Francisco, CA | Austin, TX", ["Austin, Texas"])

    # Same city name in DIFFERENT regions MUST stay distinct!
    assert not locations_match("London, ON, Canada", ["London, UK"])
    assert not locations_match("London, UK", ["London, ON, Canada"])
    assert not locations_match("Portland, ME", ["Portland, OR"])
    assert not locations_match("Portland, OR", ["Portland, ME"])
    assert not locations_match("Paris, TX", ["Paris, France"])
    assert not locations_match("Paris, France", ["Paris, TX"])
    assert not locations_match("Cambridge, UK", ["Cambridge, MA"])
    assert not locations_match("Cambridge, MA", ["Cambridge, UK"])
    assert not locations_match("San Jose, Costa Rica", ["San Jose, CA"])
    assert not locations_match("Remote - UK", ["Remote - US"])
    assert normalize_location_key("London, UK") != normalize_location_key("London, ON, Canada")
    assert normalize_location_key("Portland, OR") != normalize_location_key("Portland, ME")

    # End-to-end digest test including pre-normalization messy records in jobs table
    users.upsert_user(user_id="usr_uk", email="uk@example.org")
    users.upsert_user(user_id="usr_sf", email="sf@example.org")
    subs.upsert_company(company_id="globex", name="Globex Corp", career_url="https://globex.example.org/jobs")
    subs.subscribe(user_id="usr_uk", company_id="globex", target_jobs=["Engineer"], target_locations=["London, UK"])
    subs.subscribe(user_id="usr_sf", company_id="globex", target_jobs=["Engineer"], target_locations=["SF, CA"])

    with jobs.session() as conn, conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO jobs (
                company_id, unique_key, title, location, is_active, company_name,
                target_job, canonical_url, department, details_json, content_hash,
                extraction_method, first_seen_at, last_seen_at, content_updated_at
            ) VALUES (%s, %s, %s, %s, TRUE, '["  GLOBEX   CORP  "]', '[]', %s,
                'Engineering', '{}', 'hash', 'legacy', 100, 100, 100)
            """,
            [
                ("globex", "lon-uk", "Backend Engineer", "London, United Kingdom", "https://globex.example.org/jobs/1"),
                ("globex", "lon-eng", "Backend Engineer", "  London,  England ", "https://globex.example.org/jobs/2"),
                ("globex", "lon-on", "Backend Engineer", "London, ON, Canada", "https://globex.example.org/jobs/3"),
                ("globex", "sf-cal", "Backend Engineer", "San Francisco, California, USA", "https://globex.example.org/jobs/4"),
                ("globex", "ptl-me", "Backend Engineer", "Portland, ME", "https://globex.example.org/jobs/5"),
            ],
        )

    provider = _RecordingProvider()
    notif = NotificationService(legacy_matching=True, job_repo=jobs, user_repo=users, sub_repo=subs, email_provider=provider)

    uk_res = notif.send_digest_for_user(user_id="usr_uk", digest_key="2026-12-14-01")
    assert {j.unique_key for j in uk_res.jobs} == {"lon-uk", "lon-eng"}

    sf_res = notif.send_digest_for_user(user_id="usr_sf", digest_key="2026-12-14-01")
    assert {j.unique_key for j in sf_res.jobs} == {"sf-cal"}


def test_url_normalization_discovery_existing_site_and_crawler_comparisons(repos, monkeypatch) -> None:
    jobs, _, subs = repos

    # Equivalent URLs match; distinct paths & meaningful query params stay distinct!
    assert urls_match(
        "HTTP://WWW.Example.com/Careers/?utm_source=google&gh_jid=101#top",
        "https://example.com/Careers?gh_jid=101",
    )
    assert urls_match(
        "https://acme.wd5.myworkdayjobs.com/en-US/External/job/NYC/SWE_1",
        "https://acme.wd5.myworkdayjobs.com/External/job/NYC/SWE_1/",
    )
    assert not urls_match(
        "https://example.com/Careers?gh_jid=101",
        "https://example.com/Careers?gh_jid=102",
    )
    assert not urls_match(
        "https://example.com/Careers/engineering",
        "https://example.com/Careers/sales",
    )
    assert clean_url_for_storage("https://example.com/jobs/?b=2&utm_source=x&a=1#frag") == "https://example.com/jobs?a=1&b=2"

    # Seed a legacy pre-normalization Career Site record
    with subs._connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO companies (id, name, career_url, human_review_needed, is_active, created_at, updated_at)
            VALUES (%s, %s, %s, FALSE, TRUE, 100, 100)
            """,
            ("legacyco", "  Legacy   Co  ", "http://WWW.LegacyCo.com/Careers/?utm_campaign=old&dept=eng"),
        )

    # Company Discovery existing-site check matches equivalent URL & normalized name, rejects distinct paths/params
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setenv("GEMINI_MODEL", "test-model")

    def fake_gemini(request):
        # Model retrieved canonical HTTPS URL without tracking params
        candidate = {
            "content": {"parts": [{"text": json.dumps({"verified": True})}]},
            "finishReason": "STOP",
            "urlContextMetadata": {"urlMetadata": [{
                "retrievedUrl": "https://legacyco.com/Careers?dept=eng",
                "urlRetrievalStatus": "URL_RETRIEVAL_STATUS_SUCCESS",
            }]},
        }
        return httpx.Response(200, json={"candidates": [candidate]})

    agent_client = TestClient(create_agent_app(AgentService(httpx.MockTransport(fake_gemini)), sub_repo=subs))

    # Agent B verify succeeds when retrievedUrl differs only by benign normalization (www/http/utm)
    ver = agent_client.post(
        "/agents/verify",
        json={"company_name": "  Legacy   Co ", "candidate_url": "http://www.legacyco.com/Careers/?dept=eng&utm_source=ad"},
    )
    assert ver.status_code == 200 and ver.json()["verified"] is True

    # Existing-site check matches legacy record by equivalent URL
    chk_match = agent_client.post(
        "/agents/check-existing",
        json={"candidate_url": "https://legacyco.com/Careers?dept=eng"},
    )
    assert chk_match.status_code == 200
    assert chk_match.json()["exists"] is True
    assert chk_match.json()["matched_by"] == "career_url"
    assert chk_match.json()["company"]["id"] == "legacyco"

    # Meaningful query parameter difference (?dept=sales != ?dept=eng) stays distinct!
    chk_diff_param = agent_client.post(
        "/agents/check-existing",
        json={"candidate_url": "https://legacyco.com/Careers?dept=sales"},
    )
    assert chk_diff_param.status_code == 200 and chk_diff_param.json()["exists"] is False

    # Distinct path (/Careers/interns) stays distinct!
    chk_diff_path = agent_client.post(
        "/agents/check-existing",
        json={"candidate_url": "https://legacyco.com/Careers/interns"},
    )
    assert chk_diff_path.status_code == 200 and chk_diff_path.json()["exists"] is False

    # Existing-site check matches legacy record by normalized name
    chk_name = agent_client.post(
        "/agents/check-existing",
        json={"company_name": "legacy co"},
    )
    assert chk_name.status_code == 200 and chk_name.json()["exists"] is True
    assert chk_name.json()["company"]["id"] == "legacyco"

    # Crawler scheduled URL comparison matches pre-normalization legacy stored URLs while keeping distinct URLs separate
    stored = {
        "old-key-1": "HTTP://WWW.Example.com/jobs/101/?utm_source=legacy&gh_jid=101",
    }
    raw_a = json.dumps({"id": "new-101", "title": "SWE", "absolute_url": "https://example.com/jobs/101?gh_jid=101"})
    raw_b = json.dumps({"id": "new-102", "title": "SRE", "absolute_url": "https://example.com/jobs/101?gh_jid=102"})
    cand_same = RawJobCandidate(
        unique_key="greenhouse:new-101",
        canonical_url="https://example.com/jobs/101?gh_jid=101",
        content_type="json",
        raw_content=raw_a,
        content_hash=compute_content_hash(raw_a),
        source_job_id="new-101",
        parser_hint="greenhouse",
    )
    cand_diff_param = RawJobCandidate(
        unique_key="greenhouse:new-102",
        canonical_url="https://example.com/jobs/101?gh_jid=102",
        content_type="json",
        raw_content=raw_b,
        content_hash=compute_content_hash(raw_b),
        source_job_id="new-102",
        parser_hint="greenhouse",
    )
    matched_cands, known_keys = _match_scheduled_urls([cand_same, cand_diff_param], stored)
    assert known_keys == {"old-key-1"}
    by_src = {c.source_job_id: c.unique_key for c in matched_cands}
    assert by_src["new-101"] == "old-key-1"  # Reused legacy stored key!
    assert by_src["new-102"] == "greenhouse:new-102"  # Distinct query param stayed distinct!
