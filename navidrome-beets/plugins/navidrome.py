"""
navidrome.py - Beets companion plugin for Navidrome integration.

1. MusicBrainz & Chroma matcher helper:
   - Normalizes Unicode compatibility characters (e.g. full-width punctuation) via standard NFKC.
   - Cleans generic feature/edition/video noise from title queries and distance checks.
   - Matches artist against canonical artist, credit name, or collaborator list (e.g. MILEY -> Miley Cyrus).
   - Evaluates track distance using primary artist and clean title.
   - Prevents automatic matches between explicitly different recording versions.
   - Checks explicit title languages against the MusicBrainz work's lyrics language.
2. Enhanced LastGenre lookup for multi-artist collaborations & root genres:
   - Hooks LastFmClient and artist stage to resolve primary artist / collaborators on collaborations.
   - Adds 'folk' to the genre whitelist so acoustic/indie folk artists resolve cleanly.
3. Navidrome multi-valued, genre & album harmonization:
   - Ensures all tracks have a valid genre (falls back to ['Music'] for unmatched tracks).
   - Preserves MusicBrainz authoritative multi-valued artists (----:com.apple.iTunes:ARTISTS).
   - Sets primary albumartist on singletons so Navidrome never splits tracks.
   - Harmonizes album release dates across matching album names upon import completion.
   - Sets compilation flag (cpil = 1) only for multi-artist albums.
4. YouTube Music playlists:
   - Builds ordered playlists using the source URLs preserved in the library.
   - Links skipped duplicate uploads to the track Beets kept.
"""

import json
import os
import re
import unicodedata
from collections import defaultdict
from pathlib import Path

from pycountry import languages

from beets import config, ui
from beets.plugins import BeetsPlugin
from beets.autotag import match, TrackInfo
from beets.autotag.distance import string_dist
from beets.importer import DuplicateAction, SingletonImportTask
from beets.library import Item
import beetsplug.musicbrainz as mb


YOUTUBE_URL = re.compile(
    r"https?://(?:www\.|music\.)?youtube\.com/watch\?v=([A-Za-z0-9_-]{11})(?:[&#]|$)"
)
TITLE_SUFFIX = re.compile(r"\s*(\([^()]+\)|\[[^\[\]]+\])$")
NON_VERSION_SUFFIX = re.compile(
    r"(?:featuring|feat\.?|ft\.?|from)\s+.+|"
    r"official|(?:official\s+)?(?:(?:music|lyrics?)\s+video|video|audio|visualizer|lyrics?)"
)


def youtube_id(item: Item) -> str | None:
    result = YOUTUBE_URL.match(item.comments)
    return result[1] if result else None


def clean_title_for_matching(title: str) -> str:
    """Strip generic feature tags, audio/video tags, or edition labels for cleaner matching."""
    if not title:
        return ""
    title = unicodedata.normalize("NFKC", title)
    title = re.sub(r"^[【\[](?:Official|公式|MV)[】\]]\s*", "", title, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"\s*[\(\[](?:From|featuring|feat\.?|ft\.?|Official|Single Version|Album Version|Radio Edit|Remaster(?:ed)?(?:\s*\d+)?|Acoustic Version|Acoustic|Audio|Visualizer|Lyric(?:s)?(?:\s*Video)?|Video|Music Video|Full Spec Edition|Taxi Driver Edition).*?[\)\]]",
        "",
        title,
        flags=re.IGNORECASE
    ).strip()
    return cleaned if cleaned else title


def title_and_version_labels(title: str | None) -> tuple[str, set[str]]:
    """Keep meaningful suffixes separate from the title used for fuzzy matching."""
    title = unicodedata.normalize("NFKC", title or "").rstrip()
    versions = set()
    while suffix := TITLE_SUFFIX.search(title):
        label = " ".join(suffix[1][1:-1].casefold().split())
        if label and not NON_VERSION_SUFFIX.fullmatch(label):
            versions.add(label)
        title = title[:suffix.start()]
    return " ".join(clean_title_for_matching(title).casefold().split()), versions


def language_code(value: str, *, name_only: bool = False) -> str | None:
    """Resolve language names and ISO codes, excluding unspecified languages."""
    value = value.strip().casefold()
    language = languages.get(name=value)
    if not language and not name_only:
        language = (
            languages.get(alpha_3=value)
            or languages.get(alpha_2=value)
            or languages.get(bibliographic=value)
        )
    if language and language.alpha_3 not in {"und", "mul", "mis", "zxx"}:
        return language.alpha_3
    return None


def version_languages(labels: set[str]) -> set[str]:
    return {code for label in labels if (code := language_code(label, name_only=True))}


def get_effective_artist_title(artist: str, title: str) -> tuple[str, str]:
    """
    If title is formatted as 'Artist - Title' (standard in YouTube uploads where
    the uploader channel was stored as the artist tag), split and extract them.
    """
    artist = unicodedata.normalize("NFKC", artist) if artist else ""
    title = unicodedata.normalize("NFKC", title) if title else ""
    if " - " in title and (not artist or artist.lower() not in title.lower()):
        parts = title.split(" - ", 1)
        return parts[0].strip(), parts[1].strip()
    return artist, title


def get_primary_artist(artist: str) -> str:
    if not artist:
        return ""
    artist = unicodedata.normalize("NFKC", artist)
    tokens = re.split(
        r'\s*(?:,|&|\bfeaturing\b|\bfeat\.?|\bft\.?|\bwith\b|\bvs\.?|\bx\b|\/|;)\s*',
        artist,
        flags=re.IGNORECASE
    )
    return tokens[0].strip() if tokens and tokens[0].strip() else artist


def best_artist_for_info(item_artist: str, track_info: TrackInfo) -> str:
    """Find the best-matching artist representation between canonical artist, credit, and member artists."""
    candidates = [track_info.artist, getattr(track_info, "artist_credit", None)]
    if getattr(track_info, "artists", None):
        candidates.extend(track_info.artists)

    best = track_info.artist or ""
    best_dist = 1.0
    clean_item = get_primary_artist(item_artist).lower()
    for cand in candidates:
        if not cand:
            continue
        primary = get_primary_artist(cand)
        d = string_dist(clean_item, primary.lower())
        if d < best_dist:
            best_dist = d
            best = primary
    return best


def parse_collaborators(artist: str) -> list[str]:
    if not artist:
        return []
    artist = unicodedata.normalize("NFKC", artist)
    parts = re.split(
        r'\s*(?:,|&|\bfeaturing\b|\bfeat\.?|\bft\.?|\bwith\b|\bvs\.?|\bx\b|\/|;)\s*',
        artist,
        flags=re.IGNORECASE
    )
    artists = []
    for p in parts:
        clean = p.strip().strip("'\"")
        if clean and clean not in artists:
            artists.append(clean)
    return artists


# 1. MusicBrainz query builder and track distance
_orig_get_search = mb.MusicBrainzPlugin.get_search_query_with_filters


def _smart_get_search_query_with_filters(self, query_type, items, artist, name, va_likely):
    if query_type == "track":
        eff_art, eff_name = get_effective_artist_title(artist, name)
        clean_art = get_primary_artist(eff_art)
        clean_tit = clean_title_for_matching(eff_name)
        criteria = {"artist": clean_art, "recording": clean_tit}
        return "", {k: v.lower().strip() for k, v in criteria.items() if v.strip()}
    return _orig_get_search(self, query_type, items, artist, name, va_likely)


mb.MusicBrainzPlugin.get_search_query_with_filters = _smart_get_search_query_with_filters


_orig_track_distance = match.track_distance


def _smart_track_distance(item: Item, track_info: TrackInfo, incl_artist: bool = False):
    eff_art, eff_name = get_effective_artist_title(item.artist, item.title)
    clean_item_title = clean_title_for_matching(eff_name)
    primary_item_artist = get_primary_artist(eff_art)

    clean_info_title = clean_title_for_matching(track_info.title)
    primary_info_artist = best_artist_for_info(primary_item_artist, track_info)

    temp_item = Item(artist=primary_item_artist, title=clean_item_title, length=item.length)
    temp_info = TrackInfo(
        title=clean_info_title,
        track_id=track_info.track_id,
        artist=primary_info_artist,
        artist_id=track_info.artist_id,
        length=track_info.length,
        index=track_info.index,
        medium=track_info.medium,
        artist_sort=track_info.artist_sort,
        disctitle=track_info.disctitle,
        artist_credit=track_info.artist_credit,
        data_source=track_info.data_source,
        data_url=track_info.data_url,
    )
    distance = _orig_track_distance(temp_item, temp_info, incl_artist)

    source_title, source_versions = title_and_version_labels(eff_name)
    candidate_title, candidate_versions = title_and_version_labels(track_info.title)
    source_languages = version_languages(source_versions)
    if not source_languages and (code := language_code(item.language)):
        source_languages = {code}
    candidate_languages = version_languages(candidate_versions)
    if code := language_code(track_info.get("language") or ""):
        candidate_languages = {code}
    # Don't auto-apply a candidate that doesn't confirm an explicit source language.
    if source_languages and source_languages.isdisjoint(candidate_languages):
        distance.add("track_language", 1.0)

    # Missing labels are ambiguous. Penalize cases where both sides specify
    # a different version of the same title.
    if (
        source_title
        and source_title == candidate_title
        and source_versions - candidate_versions
        and candidate_versions - source_versions
    ):
        distance.add("track_version", 1.0)
    return distance


match.track_distance = _smart_track_distance


# 2. Enhanced LastGenre lookup for multi-artist collaborations & root genres
try:
    import beetsplug.lastgenre as lg

    _orig_load_whitelist = lg.LastGenrePlugin._load_whitelist

    def _smart_load_whitelist(self):
        wl = _orig_load_whitelist(self)
        wl.add("folk")
        return wl

    lg.LastGenrePlugin._load_whitelist = _smart_load_whitelist

    _orig_lastfm_fetch = lg.LastFmClient.fetch

    def _smart_lastfm_fetch(self, kind: str, obj, *args: str):
        genres = _orig_lastfm_fetch(self, kind, obj, *args)
        if genres or kind != "track" or args:
            return genres

        # If track lookup returned empty, try the primary artist and cleaned title.
        primary_artist = get_primary_artist(obj.artist)
        clean_title = clean_title_for_matching(obj.title)
        if (primary_artist, clean_title) != (obj.artist, obj.title):
            return _orig_lastfm_fetch(self, kind, obj, primary_artist, clean_title)
        return genres

    lg.LastFmClient.fetch = _smart_lastfm_fetch

    _orig_fetch_artist_stage = lg.LastGenrePlugin._fetch_artist_stage

    def _smart_fetch_artist_stage(self, obj):
        stage_label, new_genres, stage_artist = _orig_fetch_artist_stage(self, obj)
        resolved = self._resolve_genres(new_genres, artist=stage_artist)
        if resolved:
            return stage_label, new_genres, stage_artist

        # If resolution failed (e.g. collaboration string or non-genre tags), try primary artist
        if hasattr(obj, "artist"):
            primary = get_primary_artist(obj.artist)
            if primary and primary != obj.artist:
                alt_genres = self.client.fetch("artist", obj, primary)
                if self._resolve_genres(alt_genres, artist=primary):
                    return f"{stage_label} (primary)", alt_genres, primary

            # Also try individual collaborators if available
            if getattr(obj, "artists", None):
                for alt in obj.artists:
                    p_alt = get_primary_artist(alt)
                    if p_alt and p_alt not in (obj.artist, primary):
                        alt_genres = self.client.fetch("artist", obj, p_alt)
                        if self._resolve_genres(alt_genres, artist=p_alt):
                            return f"{stage_label} (collaborator)", alt_genres, p_alt

        return stage_label, new_genres, stage_artist

    lg.LastGenrePlugin._fetch_artist_stage = _smart_fetch_artist_stage
except ImportError:
    pass


class NavidromePlugin(BeetsPlugin):
    def __init__(self):
        super().__init__()
        config["match"].add(
            {
                "distance_weights": {"track_version": 3.0, "track_language": 4.0},
                "max_rec": {"track_version": "medium", "track_language": "medium"},
            }
        )
        self._log.info("Navidrome plugin active: multi-artist, genre enhancement, harmonization, and playlists enabled")
        self.register_listener("mb_track_extract", self.on_mb_track_extract)
        self.register_listener("import_begin", self.on_import_begin)
        self.register_listener("item_imported", self.on_item_imported)
        self.register_listener("import", self.on_import_finished)

    def on_mb_track_extract(self, data):
        # Release language describes the track listing, not the sung audio.
        codes = set()
        for relation in data.get("work_relations", []):
            if relation["type"] != "performance":
                continue
            work = relation["work"]
            values = work.get("languages") or [work.get("language")]
            codes.update(code for value in values if value and (code := language_code(value)))
        return {"language": codes.pop()} if len(codes) == 1 else {}

    def commands(self):
        command = ui.Subcommand("yt-playlists", help="generate M3U8 files from YouTube playlist order")
        command.parser.usage = "%prog SOURCES"
        command.func = self.write_playlists
        return [command]

    def write_playlists(self, lib, opts, args):
        if len(args) != 1:
            raise ui.UserError("Pass the playlist manifest created by ./01download.sh.")

        directory = Path(os.fsdecode(lib.directory))
        entries = {}
        for item in lib.items():
            path = Path(os.fsdecode(item.path))
            if not path.is_relative_to(directory) or not path.is_file():
                continue

            relative_path = path.relative_to(directory).as_posix()
            if relative_path.startswith("#"):
                relative_path = f"./{relative_path}"
            title = " ".join(f"{item.artist} - {item.title}".splitlines())
            entry = f"#EXTINF:{int(item.length)},{title}\n{relative_path}\n"

            if video_id := youtube_id(item):
                entries[video_id] = entry
            for alias in item.get("youtube_aliases", "").split():
                entries.setdefault(alias, entry)

        directory.mkdir(parents=True, exist_ok=True)
        for line in Path(args[0]).read_text(encoding="utf-8").splitlines():
            playlist = json.loads(line)
            name = playlist["title"].replace("/", "_")
            tracks = playlist["entries"]
            if playlist["original_url"].endswith("?list=LM"):
                name = "Liked Music"
                tracks = reversed(tracks)  # Keep Liked Music oldest first.

            missing = 0
            with (directory / f"{name}.m3u8").open("w", encoding="utf-8") as output:
                output.write("#EXTM3U\n")
                for track in tracks:
                    video_id = track.get("download_id", track.get("id")) if track else None
                    entry = entries.get(video_id)
                    if entry:
                        output.write(entry)
                    else:
                        missing += 1
            if missing:
                self._log.warning("{}: {} entries have no local audio", name, missing)

    def on_import_begin(self, session):
        resolve_duplicate = session.get_duplicate_action

        # Keep both source IDs when Beets keeps one of two matching uploads.
        def get_duplicate_action(task, duplicates):
            action = resolve_duplicate(task, duplicates)
            if action != DuplicateAction.SKIP or not isinstance(task, SingletonImportTask):
                return action
            if len(duplicates) != 1:
                return action

            existing = duplicates[0]
            video_id = youtube_id(task.item)
            aliases = existing.get("youtube_aliases", "").split()
            if video_id and video_id != youtube_id(existing) and video_id not in aliases:
                existing["youtube_aliases"] = " ".join([*aliases, video_id])
                existing.store()
            return action

        session.get_duplicate_action = get_duplicate_action

    def on_item_imported(self, lib, item: Item):
        changed = False

        # Prefer MusicBrainz authoritative multi-valued artists if already populated
        if not item.artists:
            collabs = parse_collaborators(item.artist)
            if len(collabs) > 1:
                item.artists = collabs
                changed = True
            elif item.artist:
                item.artists = [item.artist]
                changed = True

        # Ensure singletons have a primary albumartist so Navidrome doesn't split tracks
        primary_art = item.artists[0] if item.artists else get_primary_artist(item.artist)
        if not item.albumartist and primary_art:
            item.albumartist = primary_art
            item.albumartists = [primary_art]
            changed = True

        # Ensure all tracks have a genre tag (fallback to ['Music'] for unmatched tracks)
        if not getattr(item, "genres", None):
            item.genres = ["Music"]
            changed = True

        if changed:
            item.store()
            item.try_write()

    def on_import_finished(self, lib, paths):
        """Harmonize album release dates and compilation flag across imported albums."""
        albums = defaultdict(list)
        for item in lib.items():
            if item.album:
                albums[item.album].append(item)

        for album_name, items in albums.items():
            if len(items) <= 1:
                continue

            # Determine canonical date (earliest non-zero year)
            valid_years = [i.year for i in items if i.year and i.year > 0]
            canonical_year = min(valid_years) if valid_years else None

            # Check if multi-artist compilation based on primary artist
            primary_artists = {get_primary_artist(i.artist) for i in items}
            is_comp = len(primary_artists) > 1
            canonical_albumartist = "Various Artists" if is_comp else list(primary_artists)[0]

            for item in items:
                updated = False
                if canonical_year and item.year != canonical_year:
                    item.year = canonical_year
                    updated = True
                if is_comp and not item.comp:
                    item.comp = True
                    updated = True
                if item.albumartist != canonical_albumartist:
                    item.albumartist = canonical_albumartist
                    item.albumartists = [canonical_albumartist]
                    updated = True
                if updated:
                    item.store()
                    item.try_write()

        self._log.info("Navidrome album harmonization completed.")
