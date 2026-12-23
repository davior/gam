"""The import_document job: a link to a paper in, a catalogued PDF out.

Queued when a person applies the assistant's proposal (`assistant/apply.py`). The link is
often the page about the paper rather than the file, since that is what a web search
returns, so a page that names its PDF in `citation_pdf_url` is followed to it. One hop
only: a page that names none is reported, not crawled.

Once the bytes are in, `ingest_file` does what it does for an upload: thumbnail, text
extraction, search index, embeddings.
"""

from __future__ import annotations

import json
import logging
import re
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urljoin

from sqlmodel import Session, col, select

from app.clock import utcnow
from app.enrichment.page_import import same_file
from app.ingest import web
from app.ingest.filetypes import SOURCE_URL, TYPE_DOCUMENT
from app.models.asset import Asset
from app.models.job import EnrichmentJob
from app.services import assets as asset_service
from app.services import tags as tag_service
from app.storage import build_storage, capacity

logger = logging.getLogger(__name__)

Progress = Callable[[str, int, str], None]

MAX_NAME = 255


class DocumentImportError(Exception):
    """The paper could not be imported. Worded for the person."""


@dataclass
class DocumentImport:
    """What one job was asked to fetch. Carried in `EnrichmentJob.payload`."""

    url: str
    title: str
    creator: Optional[str] = None
    publisher: Optional[str] = None
    published_date: Optional[str] = None
    tags: list[str] = field(default_factory=list)

    def encode(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)

    @classmethod
    def decode(cls, payload: Optional[str]) -> "DocumentImport":
        try:
            data = json.loads(payload or "{}")
            return cls(**{k: data[k] for k in cls.__dataclass_fields__ if k in data})
        except (ValueError, TypeError) as exc:
            raise DocumentImportError("This import job has no link to fetch") from exc


@dataclass
class ImportResult:
    detail: str
    created_asset_id: Optional[str] = None


def already_imported(session: Session, user_id: str, urls: list[str]) -> Optional[Asset]:
    """A document this person already holds from one of these addresses."""
    wanted = [u for u in urls if u]
    return session.exec(
        select(Asset).where(
            Asset.user_id == user_id,
            Asset.asset_type == TYPE_DOCUMENT,
            col(Asset.source_url).in_(wanted),
        )
    ).first()


def run(session: Session, job: EnrichmentJob, progress: Progress) -> ImportResult:
    request = DocumentImport.decode(job.payload)

    found = already_imported(session, job.user_id, [request.url])
    if found is not None:
        return ImportResult("Already in your library", found.id)
    if not capacity.has_room():
        raise DocumentImportError(capacity.DISK_FULL_MESSAGE)

    def received(done: int, total: Optional[int]) -> None:
        # Also the cancellation checkpoint.
        share = done * 80 // total if total else 40
        progress("Downloading", 5 + min(share, 80), "")

    with tempfile.TemporaryDirectory(prefix="gam-paper-") as workdir:
        progress("Downloading", 5, "")
        try:
            path, meta = _fetch(request.url, Path(workdir), received)
        except web.WebFetchError as exc:
            raise DocumentImportError(str(exc)) from exc

        duplicate = same_file(session, job.user_id, path)
        if duplicate is not None:
            return ImportResult("Already in your library", duplicate.id)

        progress("Saving", 90, "")
        name = " ".join(request.title.split())[:MAX_NAME] or "Paper"
        stem = re.sub(r"[\\/]+", "-", name)[:200]
        asset = asset_service.ingest_file(
            session,
            build_storage(),
            user_id=job.user_id,
            source_path=path,
            filename=f"{stem}.pdf",
            name=name,
            source=SOURCE_URL,
        )

    _record_source(session, asset, request, meta)
    return ImportResult("Imported", asset.id)


def _fetch(url: str, workdir: Path, on_progress) -> tuple[Path, dict[str, list[str]]]:
    try:
        return web.download_pdf(url, workdir, "paper", on_progress=on_progress), {}
    except web.NotAPdf:
        final, page = web.fetch_text(url)
        meta = web.citation_meta(page)
        named = meta.get("citation_pdf_url")
        if not named:
            raise web.WebFetchError(
                "That link is a web page, not a PDF, and the page does not say where its PDF is"
            )
        target = urljoin(final, named[0])
        return web.download_pdf(target, workdir, "paper", on_progress=on_progress), meta


def _record_source(session: Session, asset: Asset, request: DocumentImport,
                   meta: dict[str, list[str]]) -> None:
    """Who wrote it and where it came from, stamped `embedded`: what was said about it,
    unchecked. What the paper's own page says beats what the assistant read in a search
    result, which is a passage about the paper and often about its neighbours too."""
    first = lambda *names: next((meta[n][0] for n in names if meta.get(n)), None)  # noqa: E731
    published = (first("citation_publication_date", "citation_date", "citation_online_date")
                 or "").replace("/", "-")
    if not re.fullmatch(r"\d{4}(-\d{2}){0,2}", published):
        published = request.published_date
    changes = {
        "creator": "; ".join(meta.get("citation_author", []))[:500] or request.creator,
        "source_title": (first("citation_title") or request.title)[:500],
        "publisher": (first("citation_journal_title", "citation_publisher")
                      or request.publisher or "")[:500],
        "published_date": published,
        # The address asked for, not the file's: it is what a citation should point at,
        # and what `already_imported` matches the next time the same link turns up.
        "source_url": request.url,
        "retrieved_at": utcnow(),
    }
    try:
        asset_service.apply_embedded_metadata(
            session, asset, {k: v for k, v in changes.items() if v})
        attached = 0
        for name in request.tags:
            tag = tag_service.get_or_create(session, asset.user_id, name)
            if tag is not None and tag_service.attach(session, asset.id, tag.id):
                attached += 1
        if attached:
            asset_service.reindex_ids(session, [asset.id])
    except Exception:  # noqa: BLE001 - the paper is in; losing its details must not undo that
        logger.warning("Could not record where %s came from", asset.id, exc_info=True)
