"""Metadata extraction service."""

import logging
from collections.abc import Iterator
from dataclasses import dataclass

from yubal.client import YTMusicProtocol
from yubal.exceptions import CancellationError, TrackParseError
from yubal.lib.matching import find_best_album_match, find_track_by_fuzzy_title
from yubal.models.cancel import CancelToken
from yubal.models.enums import ContentKind, MatchResult, SkipReason, VideoType
from yubal.models.progress import ExtractProgress
from yubal.models.track import PlaylistInfo, TrackMetadata, UnavailableTrack
from yubal.models.ytmusic import Album, AlbumTrack, Artist, PlaylistTrack, Thumbnail
from yubal.services.cache import ExtractionCache
from yubal.utils.url import parse_playlist_id, parse_video_id

logger = logging.getLogger(__name__)

# Supported video types for download
SUPPORTED_VIDEO_TYPES = frozenset(
    {VideoType.ATV, VideoType.OMV, VideoType.OFFICIAL_SOURCE_MUSIC}
)


def _format_artists(artists: list[Artist]) -> str:
    """Format artists list as 'Artist One; Artist Two'."""
    if not artists:
        return ""
    return "; ".join(a.name for a in artists if a.name)


def _parse_video_type(track: PlaylistTrack) -> VideoType | None:
    """Parse the raw API videoType into a known member.

    Returns None when the field is absent or holds a value YouTube Music has
    added since this enum was written.
    """
    if not track.video_type:
        return None
    try:
        return VideoType(track.video_type)
    except ValueError:
        return None


def _upscale_thumbnail_url(url: str, size: int = 544) -> str:
    """Replace size parameters in a Google thumbnail URL to request a larger image.

    YouTube Music thumbnails are hosted on lh3.googleusercontent.com and support
    URL-based size parameters like ``=w120-h120-l90-rj``. For some albums, the
    API returns only small thumbnail URLs (e.g. 120x120). By replacing the width
    and height parameters, we can request the same image at a higher resolution.

    Args:
        url: Thumbnail URL (may or may not contain size parameters).
        size: Desired width and height in pixels.

    Returns:
        URL with updated size parameters, or the original URL if no size
        parameters were found.
    """
    import re

    return re.sub(r"=w\d+-h\d+", f"=w{size}-h{size}", url)


def _get_square_thumbnail(thumbnails: list[Thumbnail]) -> str | None:
    """Get the largest square thumbnail URL, upscaled if possible."""
    if not thumbnails:
        return None
    square = [t for t in thumbnails if t.width == t.height]
    if square:
        url = max(square, key=lambda t: t.width).url
    else:
        url = thumbnails[-1].url
    return _upscale_thumbnail_url(url)


@dataclass(frozen=True)
class AlbumMatch:
    """Search found a confident album match."""

    album_id: str
    atv_video_id: str | None = None


class MetadataExtractorService:
    """Service for extracting metadata from YouTube Music playlists.

    Pipeline Overview:
    ==================
    1. extract() - Main entry point: fetches playlist, classifies content type,
                   yields progress updates as tracks are processed
    2. _classify_playlist_as_album_or_playlist() - Determines if playlists
                   represent complete albums vs curated playlists
    3. _extract_single_track() - Processes each track: validates video type,
                   searches for album info, builds complete metadata
    4. _match_playlist_track_to_album() - Four-tier matching strategy to find
                   the corresponding album track (video ID → title → duration → fuzzy)
    5. _build_metadata_with_album_info() - Constructs final TrackMetadata using
                   enriched album information
    """

    def __init__(self, client: YTMusicProtocol, *, download_ugc: bool = False) -> None:
        """Initialize the service.

        Args:
            client: YouTube Music API client for fetching playlist/album data.
            download_ugc: If True, extract UGC tracks as unofficial instead of
                skipping them. Also covers tracks whose video type is missing
                from the API.
        """
        self._client = client
        self._download_ugc = download_ugc

    # ============================================================================
    # PUBLIC API - Main entry points for metadata extraction
    # ============================================================================

    def _check_cancellation(self, cancel_token: CancelToken | None) -> None:
        """Check if operation has been cancelled and raise if so.

        Args:
            cancel_token: Optional cancellation token to check.

        Raises:
            CancellationError: If cancel_token.is_cancelled is True.
        """
        if cancel_token and cancel_token.is_cancelled:
            raise CancellationError("Operation cancelled")

    def extract(
        self,
        url: str,
        max_items: int | None = None,
        cancel_token: CancelToken | None = None,
        cache: ExtractionCache | None = None,
    ) -> Iterator[ExtractProgress]:
        """Extract metadata from any YouTube Music URL with progress updates.

        This is the main extraction pipeline. It automatically detects whether
        the URL is a single track, album, or playlist, then processes accordingly.
        Progress updates are yielded as each track completes, making this ideal
        for CLI progress bars or UI updates.

        URL types supported:
        - Single track: https://music.youtube.com/watch?v=VIDEO_ID
        - Album: https://music.youtube.com/playlist?list=OLAK5uy_...
        - Playlist: https://music.youtube.com/playlist?list=PL...

        Why yield progress: Allows callers to display real-time feedback during
        long-running extractions (some playlists have hundreds of tracks).

        Args:
            url: YouTube Music URL (single track, album, or playlist).
            max_items: Maximum number of tracks to extract. If None, extracts
                all tracks. Useful for testing or quick previews. Ignored for
                single tracks.
            cancel_token: Optional token for cancellation support. Checked
                after playlist fetch, after classification, and before/after
                each track extraction.

        Yields:
            ExtractProgress with current/total counts and the extracted track.
            The track field may be a fallback if extraction failed for that track.

        Raises:
            CancellationError: If cancel_token.is_cancelled becomes True.
            PlaylistParseError: If URL is invalid (for playlists).
            TrackParseError: If URL is invalid (for single tracks).
            PlaylistNotFoundError: If playlist doesn't exist.
            TrackNotFoundError: If track doesn't exist.
            UpstreamAPIError: If API requests fail.

        Example:
            >>> for progress in extractor.extract(url):
            ...     print(f"[{progress.current}/{progress.total}]")
        """
        # Check if this is a single track URL
        video_id = parse_video_id(url)
        if video_id:
            yield from self._extract_single_track_as_progress(url)
            return

        # Playlist/album extraction
        playlist_id = parse_playlist_id(url)
        logger.debug("Extracting metadata for playlist: %s", playlist_id)

        playlist = self._client.get_playlist(playlist_id)
        self._check_cancellation(cancel_token)
        playlist_total = len(playlist.tracks) + playlist.unavailable_count
        unavailable_count = playlist.unavailable_count

        # Apply max_items limit if specified
        tracks = playlist.tracks
        limited = False
        if max_items and max_items < len(playlist.tracks):
            logger.debug("Limiting to %d of %d tracks", max_items, playlist_total)
            tracks = tracks[:max_items]
            # Don't report unavailable count when truncating (outside scope)
            unavailable_count = 0
            limited = True

        total = len(tracks)
        logger.debug(
            "Processing %d tracks (limited=%s, unavailable=%d)",
            total,
            limited,
            unavailable_count,
        )

        # Classify content: determines if playlist is a complete album
        # (all tracks from one album) or a curated playlist (e.g., "Top songs")
        kind = self._classify_playlist_as_album_or_playlist(
            playlist_id, playlist.tracks
        )
        self._check_cancellation(cancel_token)

        # Convert raw unavailable track dicts to domain models
        unavailable_tracks = [
            UnavailableTrack(
                title=raw.get("title"),
                artists=raw.get("artists", []),
                album=raw.get("album"),
                reason=SkipReason(raw["reason"]),
            )
            for raw in playlist.unavailable_tracks_raw
        ]

        # Get unavailable tracks (only include when not limited)
        unavailable_for_info: list[UnavailableTrack] = (
            [] if limited else unavailable_tracks
        )

        playlist_info = PlaylistInfo(
            playlist_id=playlist_id,
            title=playlist.title,
            cover_url=_get_square_thumbnail(playlist.thumbnails),
            kind=kind,
            author=playlist.author.name if playlist.author else None,
            unavailable_tracks=unavailable_for_info,
        )

        extracted_count = 0
        cached_count = 0
        unmatched_count = 0
        skipped_by_reason: dict[SkipReason, int] = {}
        skipped_tracks: list[tuple[PlaylistTrack, SkipReason]] = []

        for track in tracks:
            self._check_cancellation(cancel_token)

            # Fast path: use cached metadata if available
            cached = cache.get(track.video_id) if cache else None
            if cached is not None:
                logger.debug("Using cached metadata for '%s'", track.title)
                extracted_count += 1
                cached_count += 1
                yield ExtractProgress(
                    current=extracted_count,
                    total=total,
                    playlist_total=playlist_total,
                    skipped_by_reason=skipped_by_reason.copy(),
                    track=cached,
                    playlist_info=playlist_info,
                )
                continue

            # Slow path: full extraction with API calls
            try:
                metadata, skip_reason = self._extract_single_track(track)
                self._check_cancellation(cancel_token)
            except CancellationError:
                raise
            except Exception as e:
                logger.exception(
                    "Failed to extract track '%s': %s",
                    track.title,
                    e,
                )
                # Continue with partial results instead of failing entirely
                fallback_type = self._determine_video_type(track)
                metadata, skip_reason = (
                    self._create_fallback_metadata(
                        track,
                        fallback_type,
                        match_result=(
                            MatchResult.MATCHED
                            if fallback_type
                            else MatchResult.UNOFFICIAL
                        ),
                    ),
                    None,
                )

            # Skip tracks that return None with a skip reason
            if metadata is None and skip_reason is not None:
                skipped_by_reason[skip_reason] = (
                    skipped_by_reason.get(skip_reason, 0) + 1
                )
                skipped_tracks.append((track, skip_reason))
                logger.debug(
                    "Skipped track '%s': %s",
                    track.title,
                    skip_reason.label,
                )
                continue

            extracted_count += 1
            if metadata and metadata.match_result == MatchResult.UNMATCHED:
                unmatched_count += 1
            yield ExtractProgress(
                current=extracted_count,
                total=total,
                playlist_total=playlist_total,
                skipped_by_reason=skipped_by_reason.copy(),
                track=metadata,
                playlist_info=playlist_info,
            )

        # Structured extraction summary — the extractor owns this log
        # Merge unavailable track reasons into a combined skip dict for stats
        all_skipped_by_reason = dict(skipped_by_reason)
        for ut in unavailable_for_info:
            all_skipped_by_reason[ut.reason] = (
                all_skipped_by_reason.get(ut.reason, 0) + 1
            )

        total_skipped = sum(all_skipped_by_reason.values())
        total_in_playlist = extracted_count + total_skipped
        kind_label = kind.value.capitalize()

        # Build summary message parts
        detail_parts: list[str] = []
        if cached_count:
            detail_parts.append(f"{cached_count} cached")
        if unmatched_count:
            detail_parts.append(f"{unmatched_count} unmatched")
        if total_skipped:
            skip_parts = [
                f"{count} {reason.label}"
                for reason, count in all_skipped_by_reason.items()
            ]
            detail_parts.append(f"{total_skipped} skipped: {', '.join(skip_parts)}")

        msg = f"{kind_label} contains {total_in_playlist} tracks"
        if detail_parts:
            msg += f" ({', '.join(detail_parts)})"

        # WARNING for unavailable or UGC tracks, INFO otherwise
        has_unavailable = any(ut.reason for ut in unavailable_for_info)
        use_warning = has_unavailable or SkipReason.UGC in skipped_by_reason
        log = logger.warning if use_warning else logger.info

        log(
            msg,
            extra={
                "stats": {
                    "stats_type": "extraction",
                    "success": extracted_count,
                    "cached": cached_count,
                    "unmatched": unmatched_count,
                    "failed": 0,
                    "skipped_by_reason": {
                        k.value: v for k, v in all_skipped_by_reason.items()
                    },
                }
            },
        )

        # Log individual skipped track details
        for ut in unavailable_for_info:
            logger.warning(
                "  - %s by %s (%s)",
                ut.title or "Unknown",
                ut.artist_display,
                ut.reason.label,
            )
        for skipped_track, reason in skipped_tracks:
            detail = reason.label
            if reason == SkipReason.UGC:
                detail += " — see README to enable UGC downloads"
            logger.warning(
                "  - %s by %s (%s)",
                skipped_track.title,
                _format_artists(skipped_track.artists),
                detail,
            )

    def _extract_single_track_as_progress(self, url: str) -> Iterator[ExtractProgress]:
        """Extract a single track and yield it as ExtractProgress.

        This is an internal helper that converts the single track extraction
        into the same progress-based format used by playlist extraction.
        This allows `extract()` to handle all URL types uniformly.

        Args:
            url: YouTube Music watch URL with video ID.

        Yields:
            Single ExtractProgress with the track metadata or skip info.
            Always yields exactly one progress update.

        Raises:
            TrackParseError: If URL doesn't contain a video ID.
            TrackNotFoundError: If track doesn't exist.
            UpstreamAPIError: If API requests fail.
        """
        video_id = parse_video_id(url)
        if not video_id:
            raise TrackParseError(f"Could not extract video ID from: {url}")

        logger.debug("Extracting metadata for track: %s", video_id)

        # Fetch track using get_watch_playlist (same format as playlist tracks)
        track = self._client.get_track(video_id)

        # Process through existing single track extraction logic
        metadata, skip_reason = self._extract_single_track(track)

        # Create synthetic playlist info (needed even for skipped tracks)
        playlist_info = PlaylistInfo(
            playlist_id=video_id,
            title=metadata.title if metadata else track.title,
            cover_url=(
                metadata.cover_url
                if metadata
                else _get_square_thumbnail(track.thumbnails)
            ),
            kind=ContentKind.TRACK,
            author=None,
            unavailable_tracks=[],
        )

        # Yield progress with skip reason if skipped
        if metadata is None and skip_reason is not None:
            logger.info("Track skipped: %s", skip_reason.label)
            if skip_reason == SkipReason.UGC:
                logger.info(
                    "UGC downloads are disabled. See the README configuration "
                    "section to enable downloading user-generated content."
                )
            yield ExtractProgress(
                current=1,
                total=1,
                playlist_total=1,
                skipped_by_reason={skip_reason: 1},
                track=None,
                playlist_info=playlist_info,
            )
            return

        # Normal case: yield progress with track metadata
        yield ExtractProgress(
            current=1,
            total=1,
            playlist_total=1,
            skipped_by_reason={},
            track=metadata,
            playlist_info=playlist_info,
        )

    # ============================================================================
    # CONTENT CLASSIFICATION - Distinguish albums from curated playlists
    # ============================================================================

    def _classify_playlist_as_album_or_playlist(
        self, playlist_id: str, tracks: list[PlaylistTrack]
    ) -> ContentKind:
        """Classify playlist as a complete album vs a curated playlist.

        Why this matters: YouTube Music creates playlists for both complete albums
        (all tracks from one album) and curated collections (e.g., "Top songs from
        artist"). We need to distinguish these because they require different
        metadata handling strategies.

        Classification strategy (4 checks, all must pass):
        1. Has tracks - Not empty
        2. Single album reference - All tracks point to same album ID
        3. Album exists - Can fetch the album from YouTube Music
        4. Complete match - Playlist contains ALL tracks from the album

        Why so strict: Prevents false positives like "Greatest Hits" playlists
        that contain a subset of tracks from a single album.

        Args:
            playlist_id: The playlist ID to classify.
            tracks: List of tracks in the playlist.

        Returns:
            ContentKind.ALBUM if complete album, ContentKind.PLAYLIST otherwise.
        """
        # Check 1: Must have tracks
        if not tracks:
            logger.debug("Not an album: no tracks")
            return ContentKind.PLAYLIST

        # Check 2: All tracks must reference the same album
        album_ids = {t.album.id for t in tracks if t.album and t.album.id}
        logger.debug("Album IDs found on tracks: %s", album_ids)

        if len(album_ids) != 1:
            logger.debug(
                "Not an album: tracks reference %d different albums", len(album_ids)
            )
            return ContentKind.PLAYLIST

        # Check 3: Fetch the album to verify it exists
        album_id = next(iter(album_ids))
        try:
            album = self._client.get_album(album_id)
        except Exception as e:
            logger.debug("Not an album: failed to fetch album %s: %s", album_id, e)
            return ContentKind.PLAYLIST

        # Check 4: Playlist must contain all album tracks
        matched_album_tracks: set[str] = set()

        for playlist_track in tracks:
            album_track = self._match_playlist_track_to_album(album, playlist_track)
            if album_track and album_track.video_id:
                matched_album_tracks.add(album_track.video_id)

        matched_count = len(matched_album_tracks)
        logger.debug(
            "Album track matching: %d/%d matched",
            matched_count,
            len(album.tracks),
        )

        if matched_count == len(album.tracks):
            logger.debug("Detected complete album: %s", album.title)
            return ContentKind.ALBUM

        logger.debug(
            "Not an album: matched %d/%d tracks", matched_count, len(album.tracks)
        )
        return ContentKind.PLAYLIST

    # ============================================================================
    # SINGLE TRACK EXTRACTION - Process individual tracks and enrich with album data
    # ============================================================================

    def _extract_single_track(
        self, track: PlaylistTrack
    ) -> tuple[TrackMetadata | None, SkipReason | None]:
        """Extract and enrich metadata for a single track.

        This is the core per-track processing pipeline:
        1. Validate video type (skip unsupported types; extract UGC and untyped
           tracks as unofficial when download_ugc is enabled)
        2. Find album info (from track data or search)
        3. Fetch full album details from YouTube Music
        4. Build enriched metadata with album info, or fallback to basic data

        Why search for albums: Some playlist tracks don't include album IDs,
        so we search YouTube Music to find the corresponding album. This ensures
        we get complete metadata (track numbers, year, album artists, etc).

        Tracks where no confident album match is found are marked as unmatched
        and routed to the ``_Unmatched/`` folder by the downloader.

        Args:
            track: Playlist track to process.

        Returns:
            Tuple of (metadata, skip_reason):
            - (TrackMetadata, None) on success (including unmatched tracks)
            - (None, SkipReason) if track should be skipped

        Raises:
            Exception: Search API failures propagate to the caller.
        """
        video_type = self._determine_video_type(track)

        if video_type is None:
            # UGC uploads, podcast episodes, types YouTube Music added after
            # this enum was written, and tracks where the API omits videoType
            # entirely. All have a valid videoId and play fine — only their
            # metadata is unreliable — so route them to _Unofficial/ rather
            # than dropping them, gated on the user opting into UGC downloads.
            metadata = self._create_unofficial_metadata(track)
            if metadata is not None:
                return metadata, None

            is_ugc = _parse_video_type(track) == VideoType.UGC
            return None, SkipReason.UGC if is_ugc else SkipReason.UNSUPPORTED_VIDEO_TYPE

        album_id = track.album.id if track.album else None
        search_atv_id: str | None = None

        # OSM tracks without album: skip search, route to _Unmatched/.
        # These are channel uploads (ambient, covers, loops) — searching would
        # match a different version (e.g., 3 min album cut vs 1 hour loop).
        if not album_id and video_type == VideoType.OFFICIAL_SOURCE_MUSIC:
            metadata = self._create_fallback_metadata(
                track, video_type, match_result=MatchResult.UNMATCHED
            )
            assert metadata is not None  # video_type validated above
            return metadata, None

        # For tracks without album, search for album info
        if not album_id:
            match self._search_for_album(track):
                case None:
                    # Download as unmatched instead of skipping
                    metadata = self._create_fallback_metadata(
                        track, video_type, match_result=MatchResult.UNMATCHED
                    )
                    assert metadata is not None  # video_type validated above
                    return metadata, None
                case AlbumMatch(album_id=aid, atv_video_id=atv_id):
                    album_id = aid
                    search_atv_id = atv_id

        # Fetch album details if we have an ID
        album: Album | None = None
        if album_id:
            try:
                album = self._client.get_album(album_id)
            except Exception as e:
                logger.debug("Failed to fetch album %s: %s", album_id, e)

        # Build enriched metadata from album, or fallback to basic metadata
        if album:
            return (
                self._build_metadata_with_album_info(
                    track, album, video_type, search_atv_id
                ),
                None,
            )
        return self._create_fallback_metadata(track, video_type), None

    # ============================================================================
    # VIDEO TYPE VALIDATION - Ensure track is a supported format
    # ============================================================================

    def _determine_video_type(self, track: PlaylistTrack) -> VideoType | None:
        """Validate and determine the video type from track information.

        Why this matters: YouTube Music has different video types (ATV = Audio Track
        Video, OMV = Official Music Video, OSM = Official Source Music, UGC = User
        Generated Content, etc). We support ATV, OMV, and OSM because they have
        reliable metadata. UGC videos often have incorrect or missing metadata.

        Args:
            track: Playlist track to check.

        Returns:
            VideoType enum value if supported, or None if missing/unsupported.
            Callers route the None cases to ``_Unofficial/``.
        """
        video_type = _parse_video_type(track)

        if video_type is None:
            logger.debug(
                "Missing or unknown video type '%s' for track '%s'",
                track.video_type,
                track.title,
            )
            return None

        # Only ATV, OMV, and OSM carry album-shaped metadata we can trust
        if video_type not in SUPPORTED_VIDEO_TYPES:
            logger.debug(
                "Unsupported video type '%s' for track '%s'",
                video_type.name,
                track.title,
            )
            return None

        return video_type

    # ============================================================================
    # ALBUM DISCOVERY - Search for album info when not directly available
    # ============================================================================

    def _search_for_album(self, track: PlaylistTrack) -> AlbumMatch | None:
        """Search YouTube Music to find album information for a track.

        Why search: Some playlist tracks don't include album IDs in their metadata.
        Searching allows us to find the canonical album and enrich the track with
        complete metadata (track numbers, album artists, release year, etc).

        Search strategy: Query using "artist + title", validate that the result
        title matches the original track (to avoid wrong albums), and take the
        first matching result with album information.

        Args:
            track: Track to search for.

        Returns:
            AlbumMatch if a confident match was found, or None if no album
            could be confidently associated (low similarity or no results).

        Raises:
            TrackParseError: If the track has no searchable metadata.
            Exception: If the search API call fails (propagated to caller).
        """
        artists = _format_artists(track.artists)
        query = f"{artists} {track.title}".strip()

        if not query:
            raise TrackParseError("Empty search query: no artists or title")

        results = self._client.search_songs(query)

        if not results:
            return None

        # Use the matching module to find the best album match
        match, had_results_with_album = find_best_album_match(
            track_title=track.title,
            track_artists=list(track.artists),
            search_results=results,
            video_type_atv_value=VideoType.ATV.value,
        )

        if match:
            title_match = match.title_match
            artist_match = match.artist_match

            # Reject low-confidence title matches
            if not title_match.is_good_match:
                logger.debug(
                    "Low title match for '%s': '%s' (%.0f%%)",
                    track.title,
                    title_match.candidate_normalized,
                    title_match.similarity,
                )
                logger.warning(
                    "'%s' by %s -> _Unmatched/ (no confident album match)",
                    track.title,
                    _format_artists(track.artists),
                )
                return None

            # Log base title match info (title is acceptable)
            if title_match.is_base_match:
                logger.debug(
                    "Base title match for '%s': '%s' (base: %.0f%%, full: %.0f%%)",
                    track.title,
                    title_match.candidate_normalized,
                    title_match.base_similarity,
                    title_match.similarity,
                )

            # Reject low-confidence artist matches
            if not artist_match.is_good_match:
                logger.debug(
                    "Low artist match for '%s': %s vs %s (%.0f%%)",
                    title_match.candidate_normalized,
                    artist_match.target_artists,
                    artist_match.candidate_artists,
                    artist_match.best_score,
                )
                logger.warning(
                    "'%s' by %s -> _Unmatched/ (no confident album match)",
                    track.title,
                    _format_artists(track.artists),
                )
                return None

            # Good match
            logger.debug(
                "Album search match: '%s' (title: %.0f%%, artist: %.0f%%)",
                title_match.candidate_normalized,
                title_match.similarity,
                artist_match.best_score,
            )
            return AlbumMatch(album_id=match.album_id, atv_video_id=match.atv_video_id)

        # Had results with album info but none matched title
        if had_results_with_album:
            logger.debug(
                "No matching album found for '%s' by %s",
                track.title,
                artists,
            )
            logger.warning(
                "'%s' by %s -> _Unmatched/ (no confident album match)",
                track.title,
                artists,
            )
            return None

        return None

    # ============================================================================
    # TRACK MATCHING - Four-tier strategy to match playlist tracks to album tracks
    # ============================================================================

    def _match_playlist_track_to_album(
        self, album: Album, track: PlaylistTrack
    ) -> AlbumTrack | None:
        """Match a playlist track to its album track using 4-tier strategy.

        Why this is complex: Playlist tracks and album tracks may have different
        video IDs, slightly different titles (e.g., "Song" vs "Song (Remaster)"),
        or other variations. We need multiple fallback strategies to reliably
        match them.

        Matching tiers (in order of reliability):
        1. Video ID match - Most reliable, matches exact video
        2. Title match (exact) - Case-insensitive exact title match
        3. Duration match - If only one album track has matching duration
        4. Fuzzy title match - Uses similarity algorithm (50-80% threshold)

        Why four tiers: Balances accuracy (avoiding false matches) with coverage
        (successfully matching as many tracks as possible).

        Args:
            album: Album to search in.
            track: Playlist track to find in album.

        Returns:
            Matching album track or None if no confident match found.
        """
        target_video_id = track.video_id
        target_title = track.title.lower().strip()
        target_duration = track.duration_seconds

        # First try: match by video_id (most reliable)
        for album_track in album.tracks:
            if album_track.video_id == target_video_id:
                return album_track

        # Second try: match by title (exact, case-insensitive)
        for album_track in album.tracks:
            if album_track.title.lower().strip() == target_title:
                return album_track

        # Third try: match by duration if unique
        if target_duration:
            matches = [t for t in album.tracks if t.duration_seconds == target_duration]
            if len(matches) == 1:
                return matches[0]

        # Fourth try: fuzzy title match using matching module
        fuzzy_result = find_track_by_fuzzy_title(album.tracks, track.title)
        if fuzzy_result:
            if fuzzy_result.is_acceptable:
                if not fuzzy_result.is_high_confidence:
                    logger.warning(
                        "Low confidence track match: '%s' -> '%s' (%.0f%%)",
                        track.title,
                        fuzzy_result.matched_track.title,
                        fuzzy_result.score,
                    )
                return fuzzy_result.matched_track
            # Low confidence - reject but log the best match found
            logger.warning(
                "No confident match for '%s' (best: '%s' @ %.0f%%)",
                track.title,
                fuzzy_result.matched_track.title,
                fuzzy_result.score,
            )
        return None

    # ============================================================================
    # METADATA CONSTRUCTION - Build final TrackMetadata objects
    # ============================================================================

    def _resolve_video_ids(
        self,
        playlist_video_id: str,
        album_video_id: str | None,
        video_type: VideoType,
        search_atv_id: str | None,
    ) -> tuple[str | None, str | None]:
        """Resolve OMV and ATV video IDs from multiple sources.

        Why this matters: Tracks can have two video variants (OMV and ATV), and
        we want to capture both when possible. This allows users to choose their
        preferred format during download (audio track vs music video).

        Resolution logic:
        - If playlist track is ATV: use it directly, get OMV from album
        - If playlist track is OMV: use it, get ATV from search results

        Why check if IDs are different: Sometimes album returns the same video ID
        for both variants. We only store OMV if it's actually different from ATV.

        Args:
            playlist_video_id: Video ID from the playlist track.
            album_video_id: Video ID from the album track (if found).
            video_type: Whether the playlist track is ATV or OMV.
            search_atv_id: ATV video ID from search results (if any).

        Returns:
            Tuple of (omv_video_id, atv_video_id).
        """
        if video_type == VideoType.ATV:
            # Playlist track is ATV
            atv_id = playlist_video_id
            # OMV comes from album, but only if different from ATV
            omv_id = album_video_id if album_video_id != atv_id else None
        else:
            # Playlist track is OMV
            omv_id = album_video_id or playlist_video_id
            atv_id = search_atv_id

        return omv_id, atv_id

    def _build_metadata_with_album_info(
        self,
        track: PlaylistTrack,
        album: Album,
        video_type: VideoType,
        search_atv_id: str | None,
    ) -> TrackMetadata:
        """Build enriched track metadata using album information.

        This is where we combine playlist track data with album data to create
        complete, accurate metadata. Album info provides:
        - Track numbers and total tracks
        - Album artists (may differ from track artists)
        - Release year
        - High-quality album art
        - Canonical track titles

        Why prefer album data: Album metadata is more authoritative and complete
        than playlist metadata. If we can't match the track to the album, we
        fall back to the original playlist track data.

        Args:
            track: Original playlist track.
            album: Album containing the track.
            video_type: Source video type (ATV or OMV).
            search_atv_id: ATV video ID from search (if any).

        Returns:
            Complete track metadata with album information.
        """
        album_track = self._match_playlist_track_to_album(album, track)

        # Use album track info if found, otherwise use original track info
        track_title = album_track.title if album_track else track.title
        track_artists = album_track.artists if album_track else track.artists
        track_number = album_track.track_number if album_track else None

        # Resolve video IDs
        album_video_id = album_track.video_id if album_track else None
        omv_id, atv_id = self._resolve_video_ids(
            playlist_video_id=track.video_id,
            album_video_id=album_video_id,
            video_type=video_type,
            search_atv_id=search_atv_id,
        )

        return TrackMetadata(
            source_video_id=track.video_id,
            omv_video_id=omv_id,
            atv_video_id=atv_id,
            title=track_title,
            artists=[a.name for a in track_artists],
            album=album.title,
            album_artists=[a.name for a in album.artists],
            track_number=track_number,
            total_tracks=len(album.tracks) if album.tracks else None,
            year=album.year,
            cover_url=_get_square_thumbnail(album.thumbnails),
            video_type=video_type,
            duration_seconds=track.duration_seconds,
        )

    def _create_unofficial_metadata(self, track: PlaylistTrack) -> TrackMetadata | None:
        """Build metadata for a track whose video type we cannot trust.

        Covers UGC uploads, podcast episodes, unrecognised video types, and
        tracks the API returns with no videoType at all. These are downloadable
        but their metadata is not album-shaped, so they are routed to
        ``_Unofficial/`` instead of the artist/album tree.

        Args:
            track: Playlist track to create metadata from.

        Returns:
            Unofficial track metadata, or None when UGC downloads are disabled
            (the caller then reports the track as skipped).
        """
        if not self._download_ugc:
            return None

        return self._create_fallback_metadata(
            track,
            _parse_video_type(track),
            match_result=MatchResult.UNOFFICIAL,
        )

    def _create_fallback_metadata(
        self,
        track: PlaylistTrack,
        video_type: VideoType | None,
        *,
        match_result: MatchResult = MatchResult.MATCHED,
    ) -> TrackMetadata | None:
        """Create basic metadata when album information is unavailable.

        Why fallback: If we can't find album info (no search results, low
        confidence match, album doesn't exist), we still want to extract what
        we can from the playlist track itself. This ensures the user gets
        something rather than nothing.

        Fallback limitations (missing data):
        - No track numbers
        - No total tracks
        - No album-level release year (falls back to the YouTube upload year)
        - No album artists (uses track artists instead)
        - Lower quality album art

        Args:
            track: Playlist track to create fallback from.
            video_type: Video type, or None when the API reported one we do
                not recognise.
            match_result: How the track was matched — controls download routing.

        Returns:
            Basic track metadata, or None if the track has no video ID.
        """
        if not track.video_id:
            return None

        # Assign video ID based on track type
        if video_type == VideoType.ATV:
            omv_id = None
            atv_id = track.video_id
        elif video_type in (VideoType.OMV, VideoType.OFFICIAL_SOURCE_MUSIC):
            omv_id = track.video_id
            atv_id = None
        else:
            # UGC, podcasts, and unrecognised types have no official OMV/ATV
            # counterpart — the ID lives in source_video_id
            omv_id = None
            atv_id = None

        artists = [a.name for a in track.artists if a.name.strip()] or [
            "Unknown Artist"
        ]
        return TrackMetadata(
            source_video_id=track.video_id,
            omv_video_id=omv_id,
            atv_video_id=atv_id,
            title=track.title,
            artists=artists,
            album=track.album.name if track.album else track.title,
            album_artists=artists,
            track_number=None,
            total_tracks=None,
            year=self._client.get_upload_year(track.video_id),
            cover_url=_get_square_thumbnail(track.thumbnails),
            video_type=video_type,
            duration_seconds=track.duration_seconds,
            match_result=match_result,
        )
