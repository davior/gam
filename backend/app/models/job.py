import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import Index
from sqlmodel import Field, SQLModel

from app.clock import utcnow

# The actions a job can perform. One table rather than one per action: they share a
# lifecycle, a progress shape and a cancel button, and the activity API would otherwise
# become a union over near-identical tables.
#
# describe/summarize/autotag are declared ahead of M6 because they are in the per-asset
# set below and cost nothing to name.
#
# `backfill_embeddings` was removed in #11 as dead code, with a note saying library-wide
# embedding was bulk enrichment and belonged in M6. Removing an unreferenced constant was
# right; that stated reason was wrong on the facts, and is corrected here rather than
# quietly reversed. docs/plan-of-attack.md lists M5's contents as "embedding provider +
# embed job + backfill", and embeddings/ollama.py justifies its choice of endpoint as
# "the difference between one request and ten thousand on a backfill". Both embedders
# were written expecting this. It returns with a caller.
KIND_TRANSCRIBE = "transcribe"
KIND_DESCRIBE = "describe"
KIND_SUMMARIZE = "summarize"
KIND_AUTOTAG = "autotag"
KIND_EMBED = "embed"
KIND_BACKFILL_EMBEDDINGS = "backfill_embeddings"
# Pulling readable text out of a document so the LLM jobs have something to read. It is
# the odd one out of the per-asset set: it calls no provider, costs nothing, and its
# output is an input to the other three rather than something a user reads directly.
KIND_EXTRACT_TEXT = "extract_text"
# The "Generate all" button: summarize, describe and autotag run one after another as a
# single job, rather than three activity rows the user has to watch separately. See
# `enrichment/generate_all.py` for why that order and not the button order.
KIND_GENERATE_ALL = "generate_all"
# One action applied across a chosen set of assets. Which action, and which assets,
# live in `EnrichmentJob.payload` — see there for why it is one job and not N.
KIND_BULK_ENRICH = "bulk_enrich"
# M7. Cutting a time range with ffmpeg — either into a brand-new standalone asset, or
# in place over an existing clip (`payload["mode"]` says which; see
# `enrichment/extract_subvideo.py`). Deliberately outside `ENRICHMENT_KINDS`: that set
# gates M6's AI-cost bulk-enrichment selection UI, and this calls no provider and
# costs nothing, the same reason `KIND_EXTRACT_TEXT` sits apart from the LLM jobs
# despite also being per-asset.
KIND_EXTRACT_SUBVIDEO = "extract_subvideo"
# A standard-resolution version of a video: its 1080p, its 720p (`enrichment/versions.py`).
# Per-asset and outside `ENRICHMENT_KINDS` for the reasons an extraction is: one ffmpeg
# run, no provider. Which size rides in `payload`.
KIND_MAKE_VERSION = "make_version"
# Rewriting a recording's container so it carries a duration and a seek index
# (`enrichment/remux.py`). For files written as a live stream, which every browser
# recording is. Per-asset and outside `ENRICHMENT_KINDS` for the reasons a version is:
# one ffmpeg run, no provider.
KIND_REMUX = "remux"
# M10. Proposing where an asset came from. Inside `ENRICHMENT_KINDS` unlike the two
# above: it calls a provider and costs money, so it belongs in the bulk-enrichment
# selection UI and its cost estimate.
KIND_ATTRIBUTE = "attribute"
# M10. Re-reading embedded attribution (EXIF, ID3, PDF Author) across a whole library,
# for the files that were already there when M10 landed. Library-wide, and outside
# `ENRICHMENT_KINDS` for the same reason as the two above: it calls no provider and
# costs nothing.
KIND_HARVEST_ATTRIBUTION = "harvest_attribution"
# Downloading a video (or a playlist's worth) from a URL with yt-dlp. A library kind
# rather than a per-asset one because the asset does not exist until the job has run —
# the URL and options ride in `payload`, and the asset it made comes back as
# `created_asset_id` there, exactly as an "extract" sub-video's does. Outside
# `ENRICHMENT_KINDS`: it calls no paid provider. See docs/url-import.md.
KIND_IMPORT_URL = "import_url"
# M8. Making new media with fal.ai — text → image, image → image, image → video. A
# library kind for the same reason as an import: nothing it makes exists until it has
# run, and its bases (there may be ten) are inputs, not the asset the job is about. The
# request, fal's request ids and the assets made all ride in `payload`. Outside
# `ENRICHMENT_KINDS`: it enriches nothing. See docs/m8-ai-generation.md.
KIND_GENERATE = "generate"
# Measuring an audio file's tempo, key and energy from its sound (docs/music-profile.md).
# Per-asset, queued after every audio upload, and in `ENRICHMENT_KINDS` because it acts on
# one asset; it calls no provider and costs nothing but a second of CPU.
KIND_ANALYZE_MUSIC = "analyze_music"
# The same over every audio file in a library, for the ones uploaded before it existed.
# Library-wide for the reasons `KIND_HARVEST_ATTRIBUTION` is.
KIND_ANALYZE_MUSIC_LIBRARY = "analyze_music_library"
# One track chosen from a music library's page (enrichment/page_import.py): downloaded,
# catalogued, and given what the page said about it. A library kind for the reason an
# import is: the asset does not exist until it has run. The track rides in `payload`.
KIND_IMPORT_TRACK = "import_track"

# One paper the assistant found and the person approved (`enrichment/import_document.py`).
KIND_IMPORT_DOCUMENT = "import_document"

# Kinds that run on the generation queue rather than the enrichment one. A generation
# is minutes of waiting on fal, and on the shared queue at concurrency 1 a video would
# hold every transcription behind it — see `jobs/enrichment.py::generation_queue`.
GENERATION_JOB_KINDS = frozenset({KIND_GENERATE})

# Per-asset actions. Everything in here requires an `asset_id`.
ENRICHMENT_KINDS = frozenset(
    {
        KIND_TRANSCRIBE,
        KIND_DESCRIBE,
        KIND_SUMMARIZE,
        KIND_AUTOTAG,
        KIND_EMBED,
        KIND_EXTRACT_TEXT,
        KIND_GENERATE_ALL,
        KIND_ATTRIBUTE,
        KIND_ANALYZE_MUSIC,
    }
)

# Actions with no single asset, which is the reason `asset_id` is nullable — the worker
# branches on this set rather than on a hardcoded kind, so adding another one needs no
# change to the dispatch. A bulk run over a selection is here too: it has many assets,
# which for the purposes of `asset_id` is the same as having none.
LIBRARY_KINDS = frozenset(
    {
        KIND_BACKFILL_EMBEDDINGS,
        KIND_BULK_ENRICH,
        KIND_HARVEST_ATTRIBUTION,
        KIND_ANALYZE_MUSIC_LIBRARY,
        KIND_IMPORT_URL,
        KIND_IMPORT_TRACK,
        KIND_IMPORT_DOCUMENT,
        KIND_GENERATE,
    }
)


class EnrichmentJob(SQLModel, table=True):
    """One "do this to that asset" task, run on a worker thread.

    Follows gecko-notes' job-table shape — a queued row a background worker picks up,
    with the progress fields multi-minute work needs. `updated_at` doubles as the
    heartbeat: a row that stops advancing is a worker that stopped working.
    """

    # The activity indicator polls "my active jobs", so it filters on both columns.
    __table_args__ = (Index("ix_enrichmentjob_user_status", "user_id", "status"),)

    id: str = Field(default_factory=lambda: str(uuid.uuid4()), primary_key=True)
    user_id: str = Field(index=True)
    # Null for a whole-library job (see LIBRARY_KINDS). `ActivityJobRead.asset_id` was
    # already Optional and the frontend type already `string | null`, so the read path
    # anticipated this shape before the column allowed it.
    asset_id: Optional[str] = Field(default=None, index=True)

    kind: str = Field(index=True)
    status: str = Field(default="queued", index=True)  # queued|processing|done|error|cancelled

    stage: str = Field(default="")     # "Extracting audio" | "Transcribing"
    progress: int = Field(default=0)   # 0-100
    detail: str = Field(default="")

    # Snapshot, so the activity row still reads sensibly after the asset is renamed or
    # deleted. The id is the source of truth; this is for display only.
    asset_name: str = Field(default="")

    # The model actually used, resolved at enqueue time rather than read back from
    # settings later — otherwise a transcript records whatever is configured now, not
    # what produced it.
    model: str = Field(default="")

    error_message: Optional[str] = None

    # What a job needs that does not fit a column, JSON-as-TEXT. Only bulk runs use it
    # today: {"action": "summarize", "asset_ids": [...]}.
    #
    # The selection is stored on the job rather than turned into one job per asset, for
    # the reason `enrichment/backfill.py` already gives: cancellation is per row, so
    # forty per-asset jobs mean forty Cancel clicks and forty near-identical lines in the
    # activity feed. It also puts the consecutive-failure cutoff in one place — a
    # rejected API key fails identically on every asset, and N separate jobs have nowhere
    # to notice that.
    payload: Optional[str] = None

    created_at: datetime = Field(default_factory=utcnow, index=True)
    updated_at: datetime = Field(default_factory=utcnow)
