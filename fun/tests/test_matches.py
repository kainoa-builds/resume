"""Tests for the Matches feature: alert parsing, company-site lookup, saving.

Run from fun/:  python -m pytest -q
No network or Gmail needed: job boards and email are faked.
"""

from __future__ import annotations

import asyncio
import json
from email.message import EmailMessage

import httpx
import pytest

from app import alerts, jobsites, matches
from app.config import Settings

PLAIN_ALERT = """\
Your job alert for software engineer in United States
30+ new jobs match your preferences.

Software Engineer, Backend
Acme Robotics
San Francisco, CA (Hybrid)
Actively recruiting
View job: https://www.linkedin.com/comm/jobs/view/4012345678/?trackingId=abc%3D&refId=x

---------------------------------------------------------

Senior Data Analyst
Globex · New York, NY (Remote)
$120K - $150K / year
View job: https://www.linkedin.com/comm/jobs/view/4099999999/?trackingId=def

---------------------------------------------------------

See all jobs: https://www.linkedin.com/comm/jobs/search?keywords=software
Unsubscribe: https://www.linkedin.com/comm/psettings/email-unsubscribe
"""

HTML_ALERT = """\
<html><head><style>.x{color:red}</style></head><body>
<table><tr><td>Your job alert for product designer</td></tr>
<tr><td>
  <a href="https://www.linkedin.com/comm/jobs/view/4111111111/?trk=logo"><img alt="Initech logo"></a>
  <a href="https://www.linkedin.com/comm/jobs/view/4111111111/?trk=title">Product Designer</a>
  <p>Initech · Austin, TX</p>
  <p>Be an early applicant</p>
</td></tr>
<tr><td>
  <a href="https://www.linkedin.com/comm/jobs/view/4222222222/">Staff UX Researcher</a>
  <p>Hooli</p><p>Mountain View, CA</p>
</td></tr>
<tr><td><a href="https://www.linkedin.com/comm/jobs/search">See all jobs</a></td></tr>
</table></body></html>
"""


def _email(plain: str | None = None, html: str | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = "Software engineer: Acme Robotics and more"
    msg["From"] = "LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>"
    msg["Date"] = "Fri, 04 Dec 2026 14:00:00 +0000"
    if plain:
        msg.set_content(plain)
    if html:
        if plain:
            msg.add_alternative(html, subtype="html")
        else:
            msg.set_content(html, subtype="html")
    return msg


def test_parse_plain_alert():
    jobs = alerts.parse_alert_email(_email(plain=PLAIN_ALERT))
    assert [(j.title, j.company, j.location, j.linkedin_id) for j in jobs] == [
        ("Software Engineer, Backend", "Acme Robotics", "San Francisco, CA (Hybrid)", "4012345678"),
        ("Senior Data Analyst", "Globex", "New York, NY (Remote)", "4099999999"),
    ]
    assert jobs[0].linkedin_url == "https://www.linkedin.com/jobs/view/4012345678/"
    assert jobs[0].alert_date == "2026-12-04"


def test_parse_html_alert_when_no_plain_part():
    jobs = alerts.parse_alert_email(_email(html=HTML_ALERT))
    assert [(j.title, j.company, j.location) for j in jobs] == [
        ("Product Designer", "Initech", "Austin, TX"),
        ("Staff UX Researcher", "Hooli", "Mountain View, CA"),
    ]


def test_board_names_and_title_score():
    assert jobsites.board_names("Acme Robotics, Inc.") == ["acmerobotics", "acme-robotics", "acmeroboticsinc", "acme"]
    assert jobsites.title_score("Sr. Software Engineer", "Senior Software Engineer") == 1.0
    assert jobsites.title_score("Software Engineer, Backend", "Backend Software Engineer") == 1.0
    assert jobsites.title_score("Software Engineer", "Account Executive") == 0.0


def test_html_to_text_handles_greenhouse_escaped_html():
    raw = "&lt;p&gt;About us&lt;/p&gt;&lt;ul&gt;&lt;li&gt;Python&lt;/li&gt;&lt;li&gt;SQL&lt;/li&gt;&lt;/ul&gt;"
    assert jobsites.html_to_text(raw) == "About us\n\n- Python\n\n- SQL"


def _fake_boards(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if url.startswith("https://boards-api.greenhouse.io/v1/boards/acmerobotics/jobs"):
        return httpx.Response(200, json={"jobs": [
            {"title": "Account Executive", "absolute_url": "https://x/1", "content": "&lt;p&gt;Sell&lt;/p&gt;", "location": {"name": "NYC"}},
            {"title": "Backend Software Engineer", "absolute_url": "https://boards.greenhouse.io/acme/jobs/2",
             "content": "&lt;p&gt;Build APIs in Python.&lt;/p&gt;", "location": {"name": "San Francisco"}},
        ]})
    if url.startswith("https://api.lever.co/v0/postings/globex"):
        return httpx.Response(200, json=[{
            "text": "Senior Data Analyst", "hostedUrl": "https://jobs.lever.co/globex/9",
            "descriptionPlain": "Analyze data.", "lists": [{"text": "You have", "content": "<li>SQL</li>"}],
            "categories": {"location": "New York"},
        }])
    return httpx.Response(404, json={})


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(_fake_boards))


def test_find_job_on_greenhouse_and_lever():
    async def go():
        async with _client() as c:
            gh = await jobsites.find_job("Acme Robotics", "Software Engineer, Backend", c)
            lv = await jobsites.find_job("Globex", "Senior Data Analyst", c)
            none = await jobsites.find_job("Unknown Co", "Engineer", c)
        return gh, lv, none

    gh, lv, none = asyncio.run(go())
    assert gh.source == "greenhouse" and gh.url.endswith("/jobs/2")
    assert gh.description == "Build APIs in Python."
    assert lv.source == "lever" and "Analyze data." in lv.description and "- SQL" in lv.description
    assert none is None


@pytest.fixture
def settings(tmp_path, monkeypatch):
    s = Settings(data_dir=tmp_path, gmail_address="me@example.com", gmail_app_password="x", _env_file=None)
    real = httpx.AsyncClient

    def fake_client(*args, **kwargs):
        kwargs.pop("transport", None)
        return real(*args, transport=httpx.MockTransport(_fake_boards), **kwargs)

    monkeypatch.setattr(matches.httpx, "AsyncClient", fake_client)
    return s


def test_check_now_adds_new_jobs_once(settings, monkeypatch):
    parsed = alerts.parse_alert_email(_email(plain=PLAIN_ALERT))

    def fake_fetch(_settings, _days, seen):
        return [j for j in parsed if j.linkedin_id not in seen], 1

    monkeypatch.setattr(alerts, "fetch_alert_jobs", fake_fetch)
    first = asyncio.run(matches.check_now(settings))
    assert first["ok"] and first["added"] == 2 and first["found"] == 2
    second = asyncio.run(matches.check_now(settings))
    assert second["added"] == 0

    saved = json.loads(settings.matches_path.read_text())
    ids = [m["id"] for m in saved["matches"]]
    assert ids == ["li-4012345678", "li-4099999999"]
    acme = saved["matches"][0]
    assert acme["desc_status"] == "found" and acme["source"] == "greenhouse"
    assert acme["status"] == "new"


def test_gmail_error_is_saved_and_shown(settings, monkeypatch):
    def boom(*_a):
        raise alerts.AlertError("Gmail refused the sign-in.")

    monkeypatch.setattr(alerts, "fetch_alert_jobs", boom)
    result = asyncio.run(matches.check_now(settings))
    assert not result["ok"]
    assert matches.summary(settings)["last_result"]["message"] == "Gmail refused the sign-in."


def test_manual_add_paste_and_progress(settings):
    m = asyncio.run(matches.add_manual(settings, "Unknown Co", "Platform Engineer", "https://www.linkedin.com/jobs/view/123456789/"))
    assert m["desc_status"] == "missing" and m["id"] == "li-123456789"
    m = matches.edit(settings, m["id"], description="A long pasted job description for this role.")
    assert m["desc_status"] == "pasted"
    matches.mark_progress(settings, m["id"], "tailored")
    assert matches.get(settings, m["id"])["status"] == "tailored"
    matches.mark_progress(settings, m["id"], "applied", "20261205-120000-unknown-co")
    after = matches.get(settings, m["id"])
    assert after["status"] == "applied" and after["application_id"] == "20261205-120000-unknown-co"
    # Tailoring again later doesn't move it back.
    matches.mark_progress(settings, m["id"], "tailored")
    assert matches.get(settings, m["id"])["status"] == "applied"
    with pytest.raises(ValueError):
        matches.edit(settings, m["id"], status="bogus")
