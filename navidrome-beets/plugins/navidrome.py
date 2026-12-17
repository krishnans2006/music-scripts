"""
navidrome.py - Beets companion plugin for Navidrome integration.

1. MusicBrainz & Chroma matcher helper:
   - Normalizes Unicode compatibility characters (e.g. full-width punctuation) via standard NFKC.
   - Cleans generic feature/edition/video noise from title queries and distance checks.
   - Matches artist against canonical artist, credit name, or collaborator list (e.g. MILEY -> Miley Cyrus).
   - Requires compatible titles, performing artists, and recording versions for quiet imports.
   - Checks explicit title languages against the MusicBrainz work's lyrics language.
2. Enhanced LastGenre lookup for multi-artist collaborations & root genres:
   - Hooks LastFmClient and artist stage to resolve primary artist / collaborators on collaborations.
   - Adds 'folk' to the genre whitelist so acoustic/indie folk artists resolve cleanly.
3. Navidrome multi-valued, genre & album harmonization:
   - Ensures all tracks have a valid genre (falls back to ['Music'] for unmatched tracks).
   - Preserves MusicBrainz authoritative multi-valued artists (----:com.apple.iTunes:ARTISTS).
   - Sets primary albumartist on singletons so Navidrome never splits tracks.
   - Uses authoritative release metadata to harmonize album tags.
4. YouTube Music playlists:
   - Builds ordered playlists using the source URLs preserved in the library.
   - Links skipped duplicate uploads to the track Beets kept.
"""

import json
import locale
import os
import re
import subprocess
import unicodedata
from collections import defaultdict
from functools import cache, partial
from pathlib import Path

from pycountry import languages
from requests import RequestException, Session

from beets import config, ui, util
from beets.plugins import BeetsPlugin
from beets.autotag import match, TrackInfo
from beets.autotag.distance import _string_dist_basic, string_dist
from beets.dbcore.query import MatchQuery
from beets.importer import Action, DuplicateAction, SingletonImportTask
from beets.library import Item, ReadError
import beetsplug.musicbrainz as mb

try:
    from ytmusicapi import YTMusic
    from ytmusicapi.exceptions import YTMusicError
except ImportError:
    YTMusic = None


YOUTUBE_URL = re.compile(
    r"https?://(?:www\.|music\.)?youtube\.com/watch\?v=([A-Za-z0-9_-]{11})(?:[&#]|$)"
)
TITLE_SUFFIX = re.compile(r"\s*(\([^()]+\)|\[[^\[\]]+\]|【[^】]+】)$")
TITLE_SEPARATOR = re.compile(r"\s+[-–—]\s+")
FEATURE_CREDIT = re.compile(r"\b(?:featuring|feat\.?|ft\.?|with)\s+(.+)", re.I)
NON_VERSION_SUFFIX = re.compile(
    r"(?:featuring|feat\.?|ft\.?|from|with)\s+.+|"
    r"official|(?:official\s+)?(?:(?:music|lyrics?)\s+video|video|audio|visualizer|lyrics?)"
)
EDITION_SUFFIX = re.compile(
    r"(?:(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?|"
    r"(?:radio|single|album|studio|acoustic|live(?: acoustic)?)(?:\s+(?:version|edit|mix|recording))?|"
    r"live\s+(?:at|from|in)\s+.+|from the vault)"
)
INSTRUMENTAL = re.compile(r"\b(?:instrumental|karaoke|no vocals?|backing track)\b")
NO_RAP = re.compile(r"\b(?:no|without)\b.*\brap\b|\brap[- ]free\b")
NAMED_EDIT = re.compile(
    r"\b(?:re-?record(?:ed|ing)?|remix|mix|edit|version|demo|cover|a cappella|\d+[ -]*min(?:ute)?s?)\b"
)
DISAMBIG_VERSION = re.compile(
    r"^(?:instrumental|karaoke|no\b|without\b|.*['’]s version\b|"
    r".*\bremix\b|.*\b\d+[ -]*min(?:ute)?s?\b)"
)
ARTIST_SEPARATOR = re.compile(
    r"\s*(?:,|&|\bfeaturing\b|\bfeat\.?(?=\s)|\bft\.?(?=\s)|"
    r"\bwith\b|\bvs\.?(?=\s)|\s+x\s+|\s+/\s+|;)\s*",
    re.I,
)
AUTO_MATCH_GUARDS = {
    "track_title_conflict": 3.0,
    "track_artist_conflict": 3.0,
    "track_version": 3.0,
    "track_language": 4.0,
}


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


def normalized_label(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(value.replace("’", "'").replace("‐", "-").split())


def duplicate_tags(artist: str, title: str) -> tuple[str, str]:
    return (
        re.sub(r"[\W_]+", "", normalized_label(artist)),
        re.sub(r"[\W_]+", "", normalized_label(title)),
    )


def matching_duplicate_tags(source: tuple[str, str], existing: Item) -> bool:
    kept = duplicate_tags(existing.artist, existing.title)
    return all(
        not incoming or not stored or incoming == stored
        for incoming, stored in zip(source, kept)
    )


def audio_hash(item: Item) -> bytes | None:
    try:
        return subprocess.check_output(
            [
                "ffmpeg", "-nostdin", "-v", "error", "-i", item.filepath,
                "-map", "0:a:0", "-c:a", "pcm_f32le", "-f", "hash", "-hash", "sha256", "-",
            ],
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def version_label(label: str) -> str | None:
    if NON_VERSION_SUFFIX.fullmatch(label) or EDITION_SUFFIX.fullmatch(label):
        return None
    if INSTRUMENTAL.search(label):
        return "karaoke" if "karaoke" in label else "instrumental"
    if NO_RAP.search(label):
        return "no rap"
    if label.startswith(("no ", "without ")) or NAMED_EDIT.search(label):
        return re.sub(r"\b(\d+)[ -]*(?:minute|min)s?\b", r"\1 minute", label)
    return None


def title_details(title: str) -> tuple[str, set[str], set[str], list[str]]:
    """Separate recording and credit labels, keeping ordinary subtitles in the title."""
    base = unicodedata.normalize("NFKC", title).strip()
    subtitles = []
    versions = set()
    audio_languages = set()
    guests = []
    while suffix := TITLE_SUFFIX.search(base):
        label = normalized_label(suffix[1][1:-1])
        if version := version_label(label):
            versions.add(version)
        elif language := language_code(label, name_only=True):
            audio_languages.add(language)
        elif credit := FEATURE_CREDIT.fullmatch(label):
            guests.append(credit[1])
        elif not (NON_VERSION_SUFFIX.fullmatch(label) or EDITION_SUFFIX.fullmatch(label)):
            subtitles.append(suffix[1])
        base = base[:suffix.start()]
    separators = list(TITLE_SEPARATOR.finditer(base))
    if separators:
        last_separator = separators[-1]
        label = normalized_label(base[last_separator.end():])
        if version := version_label(label):
            versions.add(version)
            base = base[:last_separator.start()]
        elif EDITION_SUFFIX.fullmatch(label) or NON_VERSION_SUFFIX.fullmatch(label):
            base = base[:last_separator.start()]
    title = " ".join([base, *reversed(subtitles)]).strip()
    return clean_title_for_matching(title), versions, audio_languages, guests


def youtube_music_track(catalog: YTMusic, video_id: str) -> tuple[str, list[str]] | None:
    """Read the playback catalog row for the exact upload, including its version title."""
    for track in catalog.get_watch_playlist(videoId=video_id, limit=1).get("tracks") or []:
        if track.get("videoId") == video_id:
            artists = [artist["name"] for artist in track.get("artists") or [] if artist.get("name")]
            if track.get("title") and artists:
                return track["title"], artists
    return None


def catalog_duplicate_tags(title: str, artists: list[str]) -> tuple[str, str]:
    base, versions, audio_languages, guests = title_details(title)
    title = " ".join([base, *sorted(versions), *sorted(audio_languages), *sorted(guests)])
    return duplicate_tags(", ".join(artists), title)


def recording_versions(title_versions: set[str], disambiguation: str, album: str) -> set[str]:
    versions = title_versions | {
        version
        for part in normalized_label(disambiguation).split(", ")
        if DISAMBIG_VERSION.match(part) and (version := version_label(part))
    }
    # An explicit instrumental/karaoke or rerecording release can supply a label.
    _, album_versions, _, _ = title_details(album)
    return versions | {
        version for version in album_versions if version in {"instrumental", "karaoke"}
        or version.endswith("'s version")
    }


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


def get_effective_artist_title(artist: str, title: str) -> tuple[str, str]:
    """
    If title is formatted as 'Artist - Title' (standard in YouTube uploads where
    the uploader channel was stored as the artist tag), split and extract them.
    """
    artist = unicodedata.normalize("NFKC", artist) if artist else ""
    title = unicodedata.normalize("NFKC", title) if title else ""
    parts = TITLE_SEPARATOR.split(title, maxsplit=1)
    if len(parts) == 2:
        if normalized_label(parts[0]) == normalized_label(artist):
            return artist, parts[1].strip()
        title_base, _, _, _ = title_details(title)
        if title_base == parts[0].strip():
            return artist, title
        if not artist or artist.casefold() not in title.casefold():
            return parts[0].strip(), parts[1].strip()
    return artist, title


def get_primary_artist(artist: str) -> str:
    if not artist:
        return ""
    artist = unicodedata.normalize("NFKC", artist)
    tokens = ARTIST_SEPARATOR.split(artist, maxsplit=1)
    return tokens[0].strip() if tokens and tokens[0].strip() else artist


def parse_collaborators(artist: str) -> list[str]:
    if not artist:
        return []
    artist = unicodedata.normalize("NFKC", artist)
    parts = ARTIST_SEPARATOR.split(artist)
    artists = []
    for p in parts:
        clean = p.strip().strip("'\"")
        if clean and clean not in artists:
            artists.append(clean)
    return artists


def similar_artist(source: str, candidate: str) -> bool:
    def name(value: str) -> str:
        return re.sub(r"\s+(?:-\s+topic|official(?: youtube channel)?)$", "", normalized_label(value))

    return string_dist(name(source), name(candidate)) <= 0.18


def compare_credits(artist: str, guests: list[str], info: TrackInfo) -> tuple[bool, bool]:
    """Check the lead and protect explicit guests and short performer credits."""
    names = info.artists or parse_collaborators(info.artist)
    credits = info.artists_credit or parse_collaborators(info.artist_credit)
    candidate_leads = [group[0] for group in (names, credits) if group]
    candidate_names = [*names, *credits]
    source_names = list(dict.fromkeys(parse_collaborators(artist)))
    whole_credit = any(
        similar_artist(artist, name)
        for name in (info.artist, info.artist_credit)
        if name
    )
    lead_matches = whole_credit or any(
        similar_artist(get_primary_artist(artist), name) for name in candidate_leads
    )

    def credited(name: str) -> bool:
        # A feature credit can spell out the performer's band affiliation.
        performer = name.split(" of ", 1)[0]
        return any(
            similar_artist(name, candidate) or similar_artist(performer, candidate)
            for candidate in candidate_names
        )

    # A matching collaboration can be credited in a different order.
    complete_credit = len(source_names) > 1 and all(map(credited, source_names))
    lead_matches = lead_matches or complete_credit
    if guests:
        guests_match = all(
            credited(guest)
            or all(map(credited, parse_collaborators(re.sub(r"\s+and\s+", ", ", guest))))
            for guest in guests
        )
        return lead_matches, guests_match
    if not whole_credit and (len(source_names) in (2, 3) or FEATURE_CREDIT.search(artist)):
        return lead_matches, all(map(credited, source_names[1:]))
    return lead_matches, True


# 1. MusicBrainz query builder and track distance
_orig_get_search = mb.MusicBrainzPlugin.get_search_query_with_filters


def _smart_get_search_query_with_filters(self, query_type, items, artist, name, va_likely):
    if query_type == "track":
        eff_art, eff_name = get_effective_artist_title(artist, name)
        clean_art = get_primary_artist(eff_art)
        # Search with version labels intact so the right edition can reach the scorer.
        clean_tit = clean_title_for_matching(eff_name)
        criteria = {"artist": clean_art, "recording": clean_tit}
        return "", {k: v.lower().strip() for k, v in criteria.items() if v.strip()}
    return _orig_get_search(self, query_type, items, artist, name, va_likely)


mb.MusicBrainzPlugin.get_search_query_with_filters = _smart_get_search_query_with_filters


_orig_track_distance = match.track_distance


def _smart_track_distance(item: Item, track_info: TrackInfo, incl_artist: bool = False):
    eff_art, eff_name = get_effective_artist_title(item.artist, item.title)
    source_title, source_versions, source_languages, guests = title_details(eff_name)
    candidate_title, candidate_versions, candidate_languages, _ = title_details(track_info.title or "")
    lead_matches, credits_match = compare_credits(eff_art, guests, track_info)
    source_artist = get_primary_artist(eff_art)
    candidate_artist = source_artist if lead_matches else get_primary_artist(track_info.artist)

    temp_item = Item(artist=source_artist, title=source_title, length=item.length)
    temp_info = TrackInfo(
        title=candidate_title,
        track_id=track_info.track_id,
        artist=candidate_artist,
        length=track_info.length,
        data_source=track_info.data_source,
    )
    distance = _orig_track_distance(temp_item, temp_info, incl_artist)

    # A good aggregate score cannot compensate for a substantially different title.
    title_delta = _string_dist_basic(source_title.replace("&", "and"), candidate_title.replace("&", "and"))
    short_title = min(len(re.sub(r"\W", "", title)) for title in (source_title, candidate_title)) < 6
    if not source_title or not candidate_title or title_delta > (0.20 if short_title else 0.34):
        distance.add("track_title_conflict", 1.0)
    artist_conflict = not credits_match or (eff_art and not lead_matches)

    source_versions = recording_versions(source_versions, item.trackdisambig, item.album)
    candidate_versions = recording_versions(
        candidate_versions, track_info.get("trackdisambig") or "", track_info.album or ""
    )
    # A duet or guest version of a solo album track needs evidence in the source tags.
    solo_album_track = item.album and not guests and len(parse_collaborators(eff_art)) == 1
    multiple_artists = len(track_info.artists or []) > 1 or FEATURE_CREDIT.search(track_info.artist or "")
    if solo_album_track and multiple_artists:
        artist_conflict = True
    if incl_artist and artist_conflict:
        distance.add("track_artist_conflict", 1.0)
    if source_versions != candidate_versions:
        distance.add("track_version", 1.0)

    if not source_languages and (code := language_code(item.language)):
        source_languages = {code}
    if code := language_code(track_info.get("language") or ""):
        candidate_languages.add(code)
    if source_languages and source_languages.isdisjoint(candidate_languages):
        distance.add("track_language", 1.0)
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
                "distance_weights": AUTO_MATCH_GUARDS,
                "max_rec": dict.fromkeys(AUTO_MATCH_GUARDS, "medium"),
            }
        )
        self._log.info("Navidrome plugin active: multi-artist, genre enhancement, harmonization, and playlists enabled")
        self.register_listener("mb_track_extract", self.on_mb_track_extract)
        self.register_listener("import_begin", self.on_import_begin)
        self.register_listener("import_task_choice", self.keep_version_title)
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
        archive = ui.Subcommand("yt-archive-staging", help="archive staged uploads already represented in the library")
        archive.parser.usage = "%prog STAGING ARCHIVE"
        archive.func = self.archive_staging
        return [command, archive]

    def archive_staging(self, lib, opts, args):
        if len(args) != 2:
            raise ui.UserError("Pass the staging directory and the archive directory.")
        staging, archive = (Path(name).resolve() for name in args)
        if archive.is_relative_to(staging):
            raise ui.UserError("The archive directory must be outside staging.")
        if not staging.is_dir():
            return
        directory = Path(os.fsdecode(lib.directory)).resolve()
        represented = set()
        for item in lib.items():
            path = Path(os.fsdecode(item.path)).resolve()
            if path.is_relative_to(directory) and not path.is_relative_to(staging) and path.is_file():
                represented.update(item.get("youtube_aliases", "").split())
                if video_id := youtube_id(item):
                    represented.add(video_id)

        for path in sorted(staging.iterdir()):
            if path.is_symlink() or not path.is_file() or path.stem not in represented:
                continue
            try:
                video_id = youtube_id(Item.from_path(path))
            except ReadError as error:
                self._log.warning("Leaving {} in staging: {}", path.name, error)
                continue
            if video_id == path.stem:
                archive.mkdir(parents=True, exist_ok=True)
                destination = util.unique_path(str(archive / path.name))
                util.move(path, destination)
                self._log.info("Archived {} in {}", path.name, destination)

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
        catalog = None

        @cache
        def catalog_track(video_id):
            nonlocal catalog
            if video_id and YTMusic is not None:
                try:
                    if catalog is None:
                        requests_session = Session()
                        requests_session.request = partial(requests_session.request, timeout=5)
                        current_locale = locale.setlocale(locale.LC_ALL)
                        try:
                            catalog = YTMusic(requests_session=requests_session)
                        finally:
                            locale.setlocale(locale.LC_ALL, current_locale)
                    return youtube_music_track(catalog, video_id)
                except (
                    RequestException, YTMusicError, json.JSONDecodeError, LookupError, TypeError,
                ) as error:
                    self._log.debug("YouTube Music lookup failed for {}: {}", video_id, error)
            return None

        # Keep both source IDs when Beets keeps one of two matching uploads.
        def get_duplicate_action(task, duplicates):
            action = resolve_duplicate(task, duplicates)
            if action != DuplicateAction.SKIP or not isinstance(task, SingletonImportTask):
                return action

            video_id = youtube_id(task.item)
            if not video_id or any(video_id == youtube_id(item) for item in duplicates):
                return action
            # A previously kept upload can have different tags from this match.
            if session.lib.items(MatchQuery("comments", task.item.comments)).get():
                return action

            digest = audio_hash(task.item)
            matches = [item for item in duplicates if digest and digest == audio_hash(item)]
            if not matches:
                # Compare source tags before applying the proposed MusicBrainz match.
                source_tags = duplicate_tags(task.item.artist, task.item.title)
                matches = [item for item in duplicates if matching_duplicate_tags(source_tags, item)]
                source = catalog_track(video_id) if matches else None
                if source:
                    source_key = catalog_duplicate_tags(*source)
                    matches = [
                        item for item in matches
                        if not (track := catalog_track(youtube_id(item)))
                        or catalog_duplicate_tags(*track) == source_key
                    ]

                if not matches:
                    if source:
                        title, artists = source
                        task.item.title = title
                        task.item.artist = ", ".join(artists)
                        task.item.artists = artists
                        task.set_choice(Action.RETAG)
                    else:
                        task.set_choice(Action.ASIS)
                    self._log.info("Keeping {} as a separate upload", video_id)
                    return DuplicateAction.KEEP

            if len(matches) != 1:
                return action

            existing = matches[0]
            aliases = existing.get("youtube_aliases", "").split()
            if video_id not in aliases:
                existing["youtube_aliases"] = " ".join([*aliases, video_id])
                existing.store()
            return action

        session.get_duplicate_action = get_duplicate_action

    def keep_version_title(self, session, task):
        if not isinstance(task, SingletonImportTask) or not isinstance(task.match, match.TrackMatch):
            return
        _, source_title = get_effective_artist_title(task.item.artist, task.item.title)
        _, source_versions, _, _ = title_details(source_title)
        info = task.match.info
        _, candidate_versions, _, _ = title_details(info.title or "")
        confirmed_versions = recording_versions(
            candidate_versions, info.get("trackdisambig") or "", info.album or ""
        )
        if candidate_versions < source_versions <= confirmed_versions:
            info.title = source_title
        elif not candidate_versions & {"instrumental", "karaoke"}:
            source_release_versions = recording_versions(source_versions, task.item.trackdisambig, task.item.album)
            for version in ("karaoke", "instrumental"):
                if version in source_release_versions & confirmed_versions:
                    info.title = f"{info.title} ({version.capitalize()})"
                    break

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
        """Fill missing album tags only when tracks share a release identity."""
        albums = defaultdict(list)
        for item in lib.items():
            if item.album_id:
                albums["album", item.album_id].append(item)
            elif item.mb_albumid:
                albums["musicbrainz", item.mb_albumid].append(item)

        for items in albums.values():
            if len(items) <= 1:
                continue
            dates = {(i.year, i.month, i.day) for i in items if i.year}
            credits = {(i.albumartist, tuple(i.albumartists)) for i in items if i.albumartist}

            for item in items:
                updated = False
                if len(dates) == 1 and not item.year:
                    item.year, item.month, item.day = next(iter(dates))
                    updated = True
                if len(credits) == 1 and not item.albumartist:
                    item.albumartist, artists = next(iter(credits))
                    item.albumartists = list(artists) or [item.albumartist]
                    updated = True
                if updated and item.try_write():
                    item.store()

        self._log.info("Navidrome album harmonization completed.")
