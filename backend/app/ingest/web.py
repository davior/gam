"""Fetching a web page, or one audio file, picture or PDF, on the user's behalf.

For importing tracks from a page (`ingest/page_tracks.py`), pictures found by an image
search (`services/image_import.py`) and papers the assistant found
(`enrichment/import_document.py`). The same rules as
`generation/download.py`, which is fal-specific (its errors, its retry policy, image and
video only), restated here for a page and a track rather than shared through a flag:

- **SSRF, on every hop.** The URL is the user's, and the track URLs are the page's. A
  public address that redirects inward is the classic way past a check made only on the
  first, so redirects are followed by hand and each target is checked.
- **Capped while it arrives,** against `Content-Length` first when there is one, then
  counted, because a check made after the write has already filled the disk.
- **Uncompressed bodies only.** httpx decodes gzip and brotli with no output limit, so a
  small compressed body could become gigabytes in memory before the cap saw a byte. A
  page is the exception, being small and almost always sent compressed: it is decoded,
  but read through a cap on the decoded size.
"""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Iterator, Optional
from urllib.parse import urljoin, urlsplit

import httpx
from fastapi import HTTPException

from app.ingest.filetypes import AUDIO_EXTENSIONS, extension_of
from app.jobs.runner import readable_error
from app.safe_url import require_safe_external_url

logger = logging.getLogger(__name__)

MAX_REDIRECTS = 5
TIMEOUT = httpx.Timeout(30.0, connect=10.0)
# A listing page with a hundred tracks and their markup is a few hundred kilobytes, and
# incompetech's whole catalogue as JSON about one megabyte.
MAX_PAGE_BYTES = 8 * 1024 * 1024
# A long, high-bitrate track. Anything bigger is not a soundtrack.
MAX_TRACK_BYTES = 200 * 1024 * 1024
MAX_TRACK_SECONDS = 15 * 60
# A large photograph. A picture for a video frame needs no more than a few megapixels.
MAX_IMAGE_BYTES = 40 * 1024 * 1024
# A scanned book runs to tens of megabytes; a paper is usually one or two.
MAX_DOCUMENT_BYTES = 100 * 1024 * 1024

# Says what is asking, so a site that wants to can tell this apart from a browser and
# from a crawler. It is one person's library fetching the tracks they picked.
USER_AGENT = "GeckoAssetManager/1.0 (+personal media library; one request per chosen file)"

monotonic = time.monotonic

# Bytes received, and the total when the server said.
Progress = Callable[[int, Optional[int]], None]

_AUDIO_TYPES = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
    "audio/aac": ".aac",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
}


_IMAGE_TYPES = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/pjpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/avif": ".avif",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
}
# What a picture from the web may be stored as. Narrower than an upload's list: no SVG,
# which is a document that can carry script and is served back from this origin, and
# none of the camera formats (HEIC) or icons a person might upload but a site sends a
# browser as something else anyway.
WEB_IMAGE_EXTENSIONS = frozenset(_IMAGE_TYPES.values()) | {".jpeg", ".tif"}


class WebFetchError(Exception):
    """A page or a track could not be fetched. The message is worded for the user."""


class NotAPdf(WebFetchError):
    """The address answered with something else, usually the page about the paper."""


def require_safe(url: str) -> None:
    try:
        require_safe_external_url(url)
    except HTTPException as exc:
        raise WebFetchError(f"That address is not one this app will fetch: {readable_error(exc)}") from exc


def _client(accept_encoding: str) -> httpx.Client:
    return httpx.Client(
        timeout=TIMEOUT,
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT, "Accept-Encoding": accept_encoding},
    )


@contextmanager
def _get(client: httpx.Client, url: str) -> Iterator[tuple[str, httpx.Response]]:
    """Follow redirects by hand, checking each hop. Yields (final url, open response)."""
    target = url
    for _hop in range(MAX_REDIRECTS + 1):
        require_safe(target)
        with client.stream("GET", target) as response:
            if response.is_redirect:
                target = urljoin(target, response.headers["location"])
                continue
            yield target, response
            return
    raise WebFetchError("The address redirected too many times")


def _status_error(what: str, response: httpx.Response) -> WebFetchError:
    if response.status_code in (401, 403):
        return WebFetchError(f"The site refused to send the {what} (HTTP {response.status_code})")
    if response.status_code == 404:
        return WebFetchError(f"The site has no such {what} (HTTP 404)")
    return WebFetchError(f"Could not fetch the {what} (HTTP {response.status_code})")


def _content_length(response: httpx.Response) -> Optional[int]:
    raw = response.headers.get("content-length")
    try:
        return int(raw) if raw is not None else None
    except ValueError:
        return None


def fetch_text(url: str, *, max_bytes: int = MAX_PAGE_BYTES) -> tuple[str, str]:
    """A page (or a JSON file) as text. Returns (the final URL after redirects, text).

    The final URL matters: relative links on the page resolve against it, not against
    what was typed.
    """
    try:
        with _client("gzip, deflate") as client, _get(client, url) as (final, response):
            if response.status_code >= 400:
                raise _status_error("page", response)
            chunks: list[bytes] = []
            received = 0
            # iter_bytes decodes as it goes, so this counts what the page becomes, not
            # what was sent: the cap holds against a compression bomb too.
            for chunk in response.iter_bytes():
                received += len(chunk)
                if received > max_bytes:
                    raise WebFetchError("The page is too large to read")
                chunks.append(chunk)
            encoding = response.encoding or "utf-8"
    except httpx.TimeoutException as exc:
        raise WebFetchError("The site took too long to answer") from exc
    except httpx.RequestError as exc:
        # The type, not the text: a RequestError's message carries the full URL.
        raise WebFetchError(f"Could not reach the site ({type(exc).__name__})") from exc

    return final, b"".join(chunks).decode(encoding, errors="replace")


def download_audio(
    url: str,
    workdir: Path,
    stem: str,
    *,
    max_bytes: int = MAX_TRACK_BYTES,
    on_progress: Optional[Progress] = None,
) -> Path:
    """Fetch one track into `workdir/<stem><ext>` and return the path.

    The extension comes from the URL path when it names an audio type, else from the
    response's `Content-Type`. Anything that is neither is refused: a link that answers
    with an HTML page (a login wall, a "download starting" interstitial) must not land in
    the library as a broken track.
    """
    return _download(url, workdir, stem, what="track", extension=_audio_extension,
                     refused="That link is not an audio file", max_bytes=max_bytes,
                     on_progress=on_progress)


def download_image(url: str, workdir: Path, stem: str, *, max_bytes: int = MAX_IMAGE_BYTES) -> Path:
    """Fetch one picture into `workdir/<stem><ext>` and return the path.

    The same refusal as a track's: a URL that answers with a page is not a picture. An
    image search's "image URL" is often a page that shows one, or a hotlink guard's
    placeholder, and that must not become an asset.
    """
    return _download(url, workdir, stem, what="picture", extension=_image_extension,
                     refused="That link is not a picture GAM can store", max_bytes=max_bytes)


def download_pdf(
    url: str,
    workdir: Path,
    stem: str,
    *,
    max_bytes: int = MAX_DOCUMENT_BYTES,
    on_progress: Optional[Progress] = None,
) -> Path:
    """Fetch one PDF into `workdir/<stem>.pdf` and return the path.

    Checked by its first bytes as well as its headers: repositories send PDFs as
    `application/octet-stream`, and a login wall can call itself `application/pdf`.
    """
    path = _download(url, workdir, stem, what="PDF", extension=_pdf_extension,
                     refused="That link is not a PDF", max_bytes=max_bytes,
                     on_progress=on_progress, refusal=NotAPdf)
    with open(path, "rb") as handle:
        # The specification lets the header sit anywhere in the first kilobyte.
        if b"%PDF-" not in handle.read(1024):
            path.unlink(missing_ok=True)
            raise NotAPdf("That link is not a PDF")
    return path


class _CitationMeta(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.found: dict[str, list[str]] = {}

    def handle_starttag(self, tag, attrs) -> None:
        if tag != "meta":
            return
        values = dict(attrs)
        name = (values.get("name") or "").lower()
        content = (values.get("content") or "").strip()
        if name.startswith("citation_") and content:
            self.found.setdefault(name, []).append(content)


def citation_meta(page: str) -> dict[str, list[str]]:
    """The `citation_*` tags Google Scholar asks publishers and repositories to put on a
    paper's page (arXiv, PubMed Central, journals, university archives). They name the PDF
    and say who wrote it, without reading anything out of the page's layout."""
    parser = _CitationMeta()
    parser.feed(page)
    return parser.found


def _download(
    url: str,
    workdir: Path,
    stem: str,
    *,
    what: str,
    extension: Callable[[str, Optional[str]], Optional[str]],
    refused: str,
    max_bytes: int,
    on_progress: Optional[Progress] = None,
    refusal: type[WebFetchError] = WebFetchError,
) -> Path:
    report = on_progress or (lambda _received, _total: None)
    try:
        with _client("identity") as client, _get(client, url) as (final, response):
            if response.status_code >= 400:
                raise _status_error(what, response)
            encoding = response.headers.get("content-encoding", "").strip().lower()
            if encoding not in ("", "identity"):
                if _media_type(response.headers.get("content-type")) == "text/html":
                    raise refusal(refused)
                raise WebFetchError(f"The site sent the {what} compressed, which is refused")

            suffix = extension(final, response.headers.get("content-type"))
            if suffix is None:
                raise refusal(refused)

            total = _content_length(response)
            if total is not None and total > max_bytes:
                raise _too_large(what, max_bytes)

            destination = workdir / f"{stem}{suffix}"
            _stream_to(response, destination, what=what, max_bytes=max_bytes, total=total, report=report)
            return destination
    except httpx.TimeoutException as exc:
        raise WebFetchError(f"The {what} did not download in time") from exc
    except httpx.RequestError as exc:
        raise WebFetchError(f"Could not download the {what} ({type(exc).__name__})") from exc


def _media_type(content_type: Optional[str]) -> str:
    return (content_type or "").split(";", 1)[0].strip().lower()


def _pdf_extension(url: str, content_type: Optional[str]) -> Optional[str]:
    media_type = _media_type(content_type)
    if media_type in ("application/pdf", "application/x-pdf"):
        return ".pdf"
    if media_type == "text/html":
        return None
    named = extension_of(urlsplit(url).path) == ".pdf"
    generic = media_type in ("", "application/octet-stream", "binary/octet-stream",
                             "application/download", "application/force-download")
    return ".pdf" if named or generic else None


def _audio_extension(url: str, content_type: Optional[str]) -> Optional[str]:
    from_path = extension_of(urlsplit(url).path)
    if from_path in AUDIO_EXTENSIONS:
        return from_path
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    return _AUDIO_TYPES.get(media_type)


def _image_extension(url: str, content_type: Optional[str]) -> Optional[str]:
    # The server's type first, unlike a track: picture URLs are full of `.php?id=` and of
    # CDNs that send WebP from a `.jpg` path to browsers that accept it, and the file must
    # be stored under what it is. The path is the fallback for servers that send
    # `application/octet-stream`.
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    if media_type in _IMAGE_TYPES:
        return _IMAGE_TYPES[media_type]
    if media_type.startswith("image/") or media_type in ("", "application/octet-stream", "binary/octet-stream"):
        from_path = extension_of(urlsplit(url).path)
        if from_path in WEB_IMAGE_EXTENSIONS:
            return from_path
    return None


def _stream_to(
    response: httpx.Response, destination: Path, *, what: str, max_bytes: int, total: Optional[int],
    report: Progress,
) -> None:
    received = 0
    started = monotonic()
    try:
        with open(destination, "wb") as handle:
            for chunk in response.iter_bytes():
                received += len(chunk)
                if received > max_bytes:
                    raise _too_large(what, max_bytes)
                if monotonic() - started > MAX_TRACK_SECONDS:
                    raise WebFetchError(f"The {what} did not download in time")
                handle.write(chunk)
                report(received, total)
    except BaseException:
        # BaseException, so a cancel raised from `report` cleans up too.
        destination.unlink(missing_ok=True)
        raise


def _too_large(what: str, max_bytes: int) -> WebFetchError:
    return WebFetchError(f"The {what} is larger than the {max_bytes // (1024 * 1024)} MB limit")
