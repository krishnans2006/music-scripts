"""Download playlist entries and resolve unavailable uploads through YouTube Music."""

import json
import re
import subprocess
import sys
import unicodedata
from pathlib import Path
from tempfile import TemporaryFile

from requests.exceptions import RequestException
from ytmusicapi import YTMusic
from ytmusicapi.exceptions import YTMusicError


ARCHIVE = Path("yt-dlp-archive.txt")
SOURCES = Path(".playlists/sources.jsonl")
PENDING_SOURCES = SOURCES.with_suffix(".tmp")
UNAVAILABLE = re.compile(
    r"^ERROR: \[youtube\] ([\w-]{11}): (?:Video unavailable|This video is not available|Private video)\b",
    re.IGNORECASE,
)
ARTIST_SUFFIX = re.compile(r"\s+(?:- Topic|Official(?: Artist Channel)?|Videos)$", re.IGNORECASE)
TITLE_DETAILS = re.compile(
    r"\s*\((?:(?:feat(?:uring)?\.?|ft\.?)\s+(?P<feature>[^)]+)"
    r"|remaster(?:ed)?(?:\s+\d{4})?"
    r"|studio(?: version| recording\b(?P<studio>[^)]*))?)\)",
    re.IGNORECASE,
)
ARTIST_SEPARATOR = re.compile(r"\s*(?:,|&|\band\b)\s*")
MAX_DURATION_DIFF = 5


def archived_ids():
    if not ARCHIVE.exists():
        return set()
    return {
        line.removeprefix("youtube ")
        for line in ARCHIVE.read_text(encoding="utf-8").splitlines()
        if line.startswith("youtube ")
    }


def read_playlists(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def playlist_tracks(playlists):
    return [
        track for playlist in playlists for track in playlist["entries"] if track and track.get("id")
    ]


def download(video_ids, options):
    if not video_ids:
        return set()

    unavailable = set()
    with TemporaryFile(mode="w+t", encoding="utf-8") as urls:
        for video_id in video_ids:
            urls.write(f"https://music.youtube.com/watch?v={video_id}\n")
        urls.seek(0)
        with subprocess.Popen(
            [
                "yt-dlp", *options, "--color", "never", "--newline",
                "--no-abort-on-error", "--no-break-on-existing",
                "--download-archive", str(ARCHIVE), "--batch-file", "-",
            ],
            stdin=urls,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
        ) as process:
            for line in process.stdout:
                print(line, end="", flush=True)
                if match := UNAVAILABLE.match(line):
                    unavailable.add(match[1])
    return unavailable


def normalized_text(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def title_details(title):
    """Keep explicit featured artists and studio recording descriptions for comparison."""
    return {
        match.lastgroup: detail
        for match in TITLE_DETAILS.finditer(title)
        if match.lastgroup and (detail := normalized_text(match[match.lastgroup]))
    }


def artist_credit_key(artist):
    return tuple(filter(None, ARTIST_SEPARATOR.split(normalized_text(artist))))


def artist_matches(catalog, song, artist_key, channel_id):
    credits = song.get("artists")
    if not credits:
        video_id = song["videoId"]
        try:
            video = catalog.get_song(video_id).get("videoDetails") or {}
        except (RequestException, YTMusicError) as error:
            print(f"Could not verify the artist for {video_id}: {error}", file=sys.stderr)
            return False
        credits = [{"id": video.get("channelId"), "name": video.get("author")}]
    lead = credits[0]
    if channel_id and lead.get("id") == channel_id:
        return True
    lead_key = artist_credit_key(lead.get("name") or "")
    full_key = artist_credit_key(" & ".join(credit.get("name") or "" for credit in credits))
    return artist_key in (lead_key, full_key)


def search_candidates(catalog, video_id, title, artist, duration, channel_id):
    """Return alternative IDs with their title tier and duration difference."""
    if not (title and artist and duration):
        return {}

    title_key = normalized_text(title)
    artist = ARTIST_SUFFIX.sub("", artist)
    artist_key = artist_credit_key(artist)
    search_title = TITLE_DETAILS.sub("", title)
    base_title_key = normalized_text(search_title)
    if not (base_title_key and artist_key):
        return {}

    details = title_details(title)
    quoted_title = title.replace('"', " ")
    quoted_artist = artist.replace('"', " ")
    matches = {}
    lookup_error = None
    queries = (f"{artist} {search_title}", f'"{quoted_title}" "{quoted_artist}"')
    for query in queries:
        try:
            songs = catalog.search(query, filter="songs", limit=10)
        except (RequestException, YTMusicError) as error:
            lookup_error = error
            continue
        for song in songs:
            alternative = song.get("videoId")
            length = song.get("duration_seconds")
            if not alternative or alternative == video_id or length is None:
                continue
            gap = abs(length - duration)
            if gap > MAX_DURATION_DIFF:
                continue
            candidate_title = song.get("title") or ""
            relaxed = normalized_text(candidate_title) != title_key
            if relaxed:
                if normalized_text(TITLE_DETAILS.sub("", candidate_title)) != base_title_key:
                    continue
                candidate_details = title_details(candidate_title)
                if any(
                    details[key] != candidate_details[key]
                    for key in details.keys() & candidate_details.keys()
                ):
                    continue
            rank = (relaxed, gap)
            if alternative in matches and matches[alternative] <= rank:
                continue
            if artist_matches(catalog, song, artist_key, channel_id):
                matches[alternative] = rank
    if not matches and lookup_error is not None:
        raise lookup_error
    return matches


def candidates(catalog, source):
    video_id = source["id"]
    title = source.get("title") or ""
    artist = source.get("artist") or source.get("channel") or source.get("uploader") or ""
    duration = source.get("duration")
    channel_id = source.get("channel_id")
    metadata = (title, artist, duration, channel_id)
    matches = search_candidates(catalog, video_id, *metadata)
    if any(not relaxed for relaxed, _ in matches.values()):
        return matches

    # A playlist uploader can differ from the recording's catalog artist.
    try:
        original = catalog.get_song(video_id).get("videoDetails") or {}
        enriched = (
            title or original.get("title"),
            original.get("author") or artist,
            duration or int(original.get("lengthSeconds") or 0),
            original.get("channelId") or channel_id,
        )
        if enriched != metadata:
            for alternative, rank in search_candidates(catalog, video_id, *enriched).items():
                matches[alternative] = min(matches.get(alternative, rank), rank)
    except (RequestException, YTMusicError):
        if not matches:
            raise
    return matches


def resolve(plans, selected, unavailable, downloaded, options):
    catalog = YTMusic()
    for video_id, track in plans.items():
        if video_id not in unavailable or selected[video_id] in downloaded:
            continue
        try:
            alternatives = candidates(catalog, track)
        except (RequestException, YTMusicError) as error:
            print(f"Catalog lookup failed for {video_id}: {error}", file=sys.stderr)
            continue

        # Try exact titles first. Within each tier, prefer an archived upload.
        def priority(video_id):
            relaxed, gap = alternatives[video_id]
            return relaxed, video_id not in downloaded, gap

        for alternative in sorted(alternatives, key=priority):
            if alternative not in downloaded:
                download([alternative], options)
                downloaded.update(archived_ids())
            if alternative in downloaded:
                selected[video_id] = alternative
                print(f"Resolved {track.get('title', video_id)}: {video_id} -> {alternative}", flush=True)
                break


def main(options):
    playlists = read_playlists(PENDING_SOURCES)
    entries = playlist_tracks(playlists)
    unidentified = sum(len(playlist["entries"]) for playlist in playlists) - len(entries)
    plans = {track["id"]: track for track in entries}
    downloaded = archived_ids()
    selected = {video_id: video_id for video_id in plans}
    if SOURCES.exists():
        for track in playlist_tracks(read_playlists(SOURCES)):
            video_id = track["id"]
            previous = track.get("download_id")
            if video_id in selected and video_id not in downloaded and previous in downloaded:
                selected[video_id] = previous

    pending = [video_id for video_id in dict.fromkeys(selected.values()) if video_id not in downloaded]
    unavailable = download(pending, options)
    downloaded.update(archived_ids())
    if unavailable:
        resolve(plans, selected, unavailable, downloaded, options)

    for track in entries:
        video_id = track["id"]
        if selected[video_id] != video_id:
            track["download_id"] = selected[video_id]

    with PENDING_SOURCES.open("w", encoding="utf-8") as output:
        for playlist in playlists:
            output.write(json.dumps(playlist) + "\n")
    PENDING_SOURCES.replace(SOURCES)

    missing = [
        f"{track.get('title', vid)} ({vid})"
        for vid, track in plans.items()
        if selected[vid] not in downloaded
    ]
    for track in missing:
        print(f"No audio downloaded for {track}", file=sys.stderr)
    if unidentified:
        print(f"No video ID for {unidentified} playlist entries", file=sys.stderr)
    return bool(missing or unidentified)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
