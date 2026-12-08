import client from '@/api/client'
import type { AssetGeneration } from '@/api/generate'
import type { Tag } from '@/api/tags'
import type { ActivityJob } from '@/api/transcripts'

/**
 * The asset library API.
 *
 * Types live here rather than in a shared `types/` directory — the convention carried
 * over from gecko-notes, where each api module owns the shapes it returns. `Tag` is
 * imported rather than redeclared for the same reason: the tag module owns that shape,
 * and a second copy here is a second thing to keep in step with the server.
 */

export type AssetType = 'image' | 'video' | 'audio' | 'document'

export interface Asset {
  id: string
  name: string
  description: string | null
  summary: string | null
  asset_type: AssetType
  source: string
  /** GAM-3. The Video Creator project and render a `gvc_export` came from. */
  origin_project_id?: string | null
  origin_reference_id?: string | null

  /** M7. Provenance on any of clip/promoted/extracted; only a live clip
   *  (`source === 'clip'`) has no file of its own and needs `in_point`/`out_point`
   *  to bound playback of its parent's bytes — a promoted or freshly-extracted
   *  sub-video keeps this as a breadcrumb but is a standalone asset in every other
   *  respect, `source` (not this) is what tells the two apart. */
  parent_asset_id: string | null
  in_point: number | null
  out_point: number | null

  original_name: string | null
  mime_type: string | null
  file_format: string | null
  size_bytes: number

  duration_seconds: number | null
  width: number | null
  height: number | null
  codec: string | null

  /** Signed and time-limited; minted per response, so never cache one. */
  file_url: string | null
  thumb_url: string | null

  /** The row exists but its bytes do not. */
  missing: boolean

  /** Batch-loaded for a page by the server, so reading this is free. */
  tags: Tag[]

  /**
   * M10. Whose work this is — as opposed to `source`, which is how the file got here.
   *
   * These are the *resolved* values: a clip with nothing of its own carries what it
   * inherited from its parent, so a clip of an attributed video shows a real credit
   * rather than eight blanks. `attribution_inherited` names which of them came that
   * way, so the panel can mark them instead of letting an inherited value look like
   * something typed on the clip.
   */
  source_url: string | null
  creator: string | null
  publisher: string | null
  source_title: string | null
  /** ISO 8601 partial: `YYYY`, `YYYY-MM` or `YYYY-MM-DD`. Partial on purpose — a book
   *  is from 1994 and nothing should invent a January 1st for it. */
  published_date: string | null
  retrieved_at: string | null
  license: string | null
  /** An override. Null means the displayed `credit` is composed from the fields above. */
  credit_line: string | null

  /** Read-only: the line to display, composed unless `credit_line` overrides it. */
  credit: string
  attribution_inherited: string[]

  /** What a track sounds like, so Video Creator can find music that fits a scene. Read
   *  from the file's own tags (ID3, Vorbis, MP4) where present, otherwise typed in the
   *  Music tab. Not inherited by a clip: an excerpt can be the quiet intro of a loud
   *  track. Lists are empty, and the rest null, when nothing is known. */
  music_genres: string[]
  music_moods: string[]
  music_instruments: string[]
  music_bpm: number | null
  /** In the notation the file or person wrote it: "Am", "A minor", Camelot "8A". */
  music_key: string | null
  /** Null is "not known", which is not the same as false, "instrumental". */
  music_vocals: boolean | null
  music_energy: MusicEnergy | null
  /** What the audio is. Music and sound effects are not transcribed on upload; null
   *  ("not known") is, like speech. Set from tags, by a music page import, or by hand. */
  audio_kind: AudioKind | null

  /** M8. How a generated asset was made — enough to make it again. Null for anything
   *  fal did not produce. The bases are named inside it, not as `parent_asset_id`: a
   *  parent would lend this its attribution and put it in the base's Clip tab. */
  generation: AssetGeneration | null

  upload_date: string
  modified_date: string
  metadata_modified_date: string
}

export interface UploadRejection {
  filename: string
  code: string
  message: string
}

export interface UploadResult {
  created: Asset[]
  rejected: UploadRejection[]
}

/**
 * Every filter the listing understands.
 *
 * Named exactly as the query string names them, so the object passes straight to axios
 * with no mapping layer to drift. `tag` repeats and is ANDed by the server — picking a
 * second tag narrows, which is the only behaviour that makes a filter chip feel right.
 */
export interface ListAssetsParams {
  asset_type?: AssetType
  q?: string
  tag?: string[]
  category_id?: string
  source?: string
  min_duration?: number
  max_duration?: number
  uploaded_after?: string
  uploaded_before?: string
  /** M10. Each of these resolves through a clip's parent server-side, so filtering by
   *  publisher returns the clips that inherit it as well as the asset itself. */
  creator?: string
  publisher?: string
  source_title?: string
  published_after?: string
  published_before?: string
  /** True for "still missing a source" — how a backlog gets worked through. */
  unattributed?: boolean
  /** Clips are left out of the library list unless asked for, or unless `source` names
   *  them: they are windows onto other assets and would double every long recording. */
  include_clips?: boolean
  limit?: number
  offset?: number
}

export interface AssetPage {
  data: Asset[]
  total: number
  limit: number
  offset: number
}

export interface AssetUpdate {
  name?: string
  description?: string | null
  summary?: string | null

  /** M10. The only path that can *correct* attribution: the harvester fills blanks
   *  only, and an AI may propose but never write. */
  source_url?: string | null
  creator?: string | null
  publisher?: string | null
  source_title?: string | null
  published_date?: string | null
  retrieved_at?: string | null
  license?: string | null
  credit_line?: string | null

  /** A list replaces the stored one whole; an empty list clears it. */
  music_genres?: string[]
  music_moods?: string[]
  music_instruments?: string[]
  music_bpm?: number | null
  music_key?: string | null
  music_vocals?: boolean | null
  music_energy?: MusicEnergy | null
  audio_kind?: AudioKind | null
}

export const AUDIO_KINDS = ['music', 'speech', 'sfx'] as const

export type AudioKind = (typeof AUDIO_KINDS)[number]

export const MUSIC_ENERGY_LEVELS = ['low', 'medium', 'high'] as const

export type MusicEnergy = (typeof MUSIC_ENERGY_LEVELS)[number]

/** The attribution fields, in the order the panel shows them. */
export const ATTRIBUTION_FIELDS = [
  'creator',
  'source_title',
  'publisher',
  'published_date',
  'source_url',
  'license',
  'retrieved_at',
  'credit_line',
] as const

export type AttributionField = (typeof ATTRIBUTION_FIELDS)[number]

/**
 * What the audio player draws its scrub bar from: peak amplitudes in 0..1, laid out
 * evenly over `duration` seconds. Computed by the server on first view and cached,
 * because letting the browser decode the file itself means downloading all of it.
 * A clip gets its parent's, since that is the file it plays.
 */
export interface Waveform {
  duration: number
  peaks: number[]
}

interface DataResponse<T> {
  data: T
}

export const assetsApi = {
  list(params: ListAssetsParams = {}): Promise<AssetPage> {
    return client.get('/assets', { params }).then((r) => r.data)
  },

  get(id: string): Promise<Asset> {
    return client.get<DataResponse<Asset>>(`/assets/${id}`).then((r) => r.data.data)
  },

  peaks(id: string): Promise<Waveform> {
    return client
      .get<DataResponse<Waveform>>(`/assets/${id}/peaks`)
      .then((r) => r.data.data)
  },

  /**
   * Upload one or more files.
   *
   * `onProgress` reports 0-1 for the whole batch. Video is large enough that an
   * upload with no feedback reads as a hang.
   */
  upload(files: File[], onProgress?: (fraction: number) => void): Promise<UploadResult> {
    const body = new FormData()
    files.forEach((file) => body.append('files', file))

    return client
      .post<UploadResult>('/assets', body, {
        // Deliberately not setting Content-Type: the browser has to add the multipart
        // boundary itself, and naming the type without it produces an unparseable body.
        headers: { 'Content-Type': undefined },
        onUploadProgress(event) {
          if (!onProgress || !event.total) return
          onProgress(event.loaded / event.total)
        },
      })
      .then((r) => r.data)
  },

  update(id: string, changes: AssetUpdate): Promise<Asset> {
    return client
      .patch<DataResponse<Asset>>(`/assets/${id}`, changes)
      .then((r) => r.data.data)
  },

  /**
   * `withClips` also deletes the live clips cut from this asset, in the same
   * transaction: the delete guard's "Delete clips too". Without it, a parent with live
   * clips is refused with `asset_has_dependent_clips`.
   */
  remove(id: string, options: { withClips?: boolean } = {}): Promise<void> {
    return client
      .delete(`/assets/${id}`, {
        params: options.withClips ? { with_clips: true } : undefined,
      })
      .then(() => undefined)
  },

  /**
   * Re-read embedded metadata for every file already in the library.
   *
   * For everything uploaded before M10 existed: the EXIF and ID3 have been sitting on
   * disk the whole time and nothing ever looked. Returns the queued job, which shows up
   * in the activity feed like any other.
   */
  harvestAttribution(): Promise<ActivityJob> {
    return client
      .post<DataResponse<ActivityJob>>('/assets/harvest-attribution')
      .then((r) => r.data.data)
  },

  /** Measure tempo, key and energy for every track still missing one. New uploads are
   *  analysed as they land; this is for the ones that came before. */
  analyzeMusicLibrary(): Promise<ActivityJob> {
    return client
      .post<DataResponse<ActivityJob>>('/assets/analyze-music')
      .then((r) => r.data.data)
  },
}
