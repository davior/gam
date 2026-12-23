"""Papers the assistant finds on the web: proposed, then downloaded only on Apply.

The suite is faked as in test_assistant.py, and the websites at the transport, so the
address checks, redirects and content checks are the real ones.
"""

import httpx
import pytest
from sqlmodel import select

from app.enrichment import import_document
from app.ingest import web
from app.jobs import enrichment as enrichment_jobs
from app.models.asset import Asset
from app.models.job import EnrichmentJob

from tests.test_assistant import fake_suite_fixture, new_session, reply, run  # noqa: F401

PDF = b"%PDF-1.4\n1 0 obj << >> endobj\ntrailer << >>\n%%EOF\n"
LANDING = (
    '<html><head><meta name="citation_title" content="On Testing">'
    '<meta name="citation_author" content="Doe, Jane">'
    '<meta name="citation_author" content="Roe, Sam">'
    '<meta name="citation_publication_date" content="2021/03/04">'
    '<meta name="citation_pdf_url" content="/pdf/1"></head></html>'
)


@pytest.fixture(name="sites")
def sites_fixture(monkeypatch):
    pages = {
        "/pdf/1": (PDF, "application/pdf"),
        "/abs/1": (LANDING.encode(), "text/html"),
        "/blog": (b"<html>No paper here</html>", "text/html"),
        "/wall.pdf": (b"<html>Sign in</html>", "application/pdf"),
    }

    def handler(request):
        body, kind = pages[request.url.path]
        return httpx.Response(200, content=body, headers={"content-type": kind})

    monkeypatch.setattr(web, "_client", lambda _encoding: httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=False))
    monkeypatch.setattr(web, "require_safe", lambda url: None)
    monkeypatch.setattr(enrichment_jobs, "enqueue", lambda *a: None)


def propose(client, fake_suite, *papers):
    fake_suite.script = [reply("", ("propose_import", {"papers": list(papers)})),
                         reply("Here they are.")]
    return run(client, new_session(client), "Find me that paper")


def paper(path, title="On Testing", **more):
    return {"url": f"https://example.org{path}", "title": title, **more}


def queued(session):
    return session.exec(select(EnrichmentJob).where(
        EnrichmentJob.kind == "import_document")).all()


def fetch(session, job):
    return import_document.run(session, job, lambda *a: None)


def test_nothing_is_downloaded_until_apply(library, session, fake_suite, sites):
    turn = propose(library, fake_suite, paper("/abs/1", tags=["testing"]))
    [entry] = turn["proposal"]["imports"]
    assert entry["url"] == "https://example.org/abs/1" and turn["outcome"] == "pending"
    assert queued(session) == [] and session.exec(select(Asset)).all() == []


def test_apply_queues_a_download_that_follows_a_paper_page(library, session, fake_suite, sites):
    turn = propose(library, fake_suite, paper("/abs/1", tags=["testing"]))
    res = library.post(f"/api/assistant/turns/{turn['id']}/apply", json={})
    assert res.json()["data"][0]["applied"] == ["download queued"]

    [job] = queued(session)
    result = fetch(session, job)

    asset = session.get(Asset, result.created_asset_id)
    assert (asset.asset_type, asset.name, asset.source) == ("document", "On Testing", "url")
    assert asset.creator == "Doe, Jane; Roe, Sam"
    assert asset.published_date == "2021-03-04"
    assert asset.source_url == "https://example.org/abs/1"
    # The same link again is recognised without downloading.
    assert fetch(session, job).created_asset_id == asset.id


def test_only_the_chosen_papers_are_queued(library, session, fake_suite, sites):
    turn = propose(library, fake_suite, paper("/pdf/1"), paper("/blog", title="Other"))
    first = turn["proposal"]["imports"][0]["import_ref"]
    library.post(f"/api/assistant/turns/{turn['id']}/apply", json={"import_refs": [first]})
    assert [j.asset_name for j in queued(session)] == ["On Testing"]


@pytest.mark.parametrize("path", ["/blog", "/wall.pdf"])
def test_what_is_not_a_pdf_never_reaches_the_library(library, session, fake_suite, sites, path):
    turn = propose(library, fake_suite, paper(path))
    library.post(f"/api/assistant/turns/{turn['id']}/apply", json={})
    with pytest.raises(import_document.DocumentImportError):
        fetch(session, queued(session)[0])
    assert session.exec(select(Asset)).all() == []


def test_a_private_or_plain_http_address_is_not_proposed(library, fake_suite):
    turn = propose(library, fake_suite,
                   {"url": "https://127.0.0.1/a.pdf", "title": "Inside"},
                   {"url": "http://example.org/a.pdf", "title": "Plain"})
    assert turn["proposal"] is None
