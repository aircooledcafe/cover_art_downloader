"""Cover Art Downloader.

A small Flask web application for searching MusicBrainz releases and
downloading their album artwork from the Cover Art Archive.

APIs used:
  * MusicBrainz search:  https://musicbrainz.org/doc/MusicBrainz_API/Search
  * Cover Art Archive:   https://musicbrainz.org/doc/Cover_Art_Archive/API

All upstream requests ask for JSON (``fmt=json`` / ``Accept: application/json``)
and every endpoint exposed by this app returns JSON (apart from the image
download proxy, which streams the image itself).
"""

import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

import requests
from flask import Flask, Response, jsonify, render_template, request, stream_with_context

MUSICBRAINZ_API = os.environ.get("MUSICBRAINZ_API", "https://musicbrainz.org/ws/2").rstrip("/")
COVER_ART_API = "https://coverartarchive.org"
ARCHIVE_METADATA_API = "https://archive.org/metadata"

# MusicBrainz asks every client to identify itself with a meaningful User-Agent.
USER_AGENT = os.environ.get(
    "COVER_ART_USER_AGENT",
    "CoverArtDownloader/1.0 ( https://github.com/aircooledcafe/cover_art_downloader )",
)

REQUEST_TIMEOUT = 15  # seconds

# Only proxy downloads from hosts that actually serve Cover Art Archive images.
ALLOWED_DOWNLOAD_HOSTS = ("coverartarchive.org", "archive.org")

MBID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
RELEASE_MBID_PATH_RE = re.compile(
    r"/release/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:/|$)",
    re.I,
)
IA_FILE_RE = re.compile(
    r"^(?:mbid-[0-9a-f-]+-)?(?P<id>\d+)(?:(?:_thumb|-)(?P<thumb>250|500|1200))?\.[^./]+$",
    re.I,
)

app = Flask(
    __name__,
    static_folder="public/static",
    static_url_path="/static",
    template_folder="public",
)

session = requests.Session()
session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})


# --------------------------------------------------------------------------- #
# MusicBrainz rate limiting (max 1 request / second per their guidelines)
# --------------------------------------------------------------------------- #
MB_MIN_INTERVAL = 1.1
MB_MAX_ATTEMPTS = 3
MB_MAX_RETRY_WAIT = 5.0

_mb_lock = threading.Lock()
_mb_last_call = 0.0


def _parse_retry_wait(headers: Any, attempt: int) -> Optional[float]:
    retry_after = headers.get("Retry-After")
    if retry_after is not None:
        try:
            wait = float(str(retry_after).strip())
        except ValueError:
            wait = None
        if wait is not None and wait >= 0:
            return wait if wait <= MB_MAX_RETRY_WAIT else None

    reset_at = headers.get("X-RateLimit-Reset")
    if reset_at is not None:
        try:
            wait = max(0.0, float(str(reset_at).strip()) - time.time())
        except ValueError:
            wait = None
        if wait is not None:
            return wait if wait <= MB_MAX_RETRY_WAIT else None

    return 1.5 * (2**attempt)


def _musicbrainz_get(path: str, params: Dict[str, Any]) -> requests.Response:
    global _mb_last_call
    params = dict(params, fmt="json")
    with _mb_lock:
        wait = MB_MIN_INTERVAL - (time.monotonic() - _mb_last_call)
        if wait > 0:
            time.sleep(wait)
        for attempt in range(MB_MAX_ATTEMPTS):
            try:
                resp = session.get(f"{MUSICBRAINZ_API}/{path}", params=params, timeout=REQUEST_TIMEOUT)
            finally:
                _mb_last_call = time.monotonic()
            # 503/429 are MusicBrainz's rate-limit responses; honor Retry-After/Reset or back off.
            if resp.status_code not in (429, 503) or attempt == MB_MAX_ATTEMPTS - 1:
                break
            retry_wait = _parse_retry_wait(resp.headers, attempt)
            if retry_wait is None:
                break
            time.sleep(max(MB_MIN_INTERVAL, retry_wait))
        return resp


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _error(message: str, status: int) -> Response:
    resp = jsonify({"error": message})
    resp.status_code = status
    return resp


def _lucene_escape(value: str) -> str:
    """Escape a user value so it can be used inside a quoted Lucene phrase."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _build_query(album: str, artist: str, free_text: str) -> str:
    parts: List[str] = []
    if album:
        parts.append(f'release:"{_lucene_escape(album)}"')
    if artist:
        parts.append(f'artist:"{_lucene_escape(artist)}"')
    if free_text:
        parts.append(f"({free_text})")
    return " AND ".join(parts)


def _artist_credit(credits: Optional[List[Dict[str, Any]]]) -> str:
    if not credits:
        return ""
    return "".join(f"{c.get('name', '')}{c.get('joinphrase', '')}" for c in credits)


def _simplify_release(rel: Dict[str, Any]) -> Dict[str, Any]:
    media = rel.get("media") or []
    formats = sorted({m.get("format") for m in media if m.get("format")})
    labels = [
        li["label"]["name"]
        for li in (rel.get("label-info") or [])
        if li.get("label") and li["label"].get("name")
    ]
    rg = rel.get("release-group") or {}
    return {
        "id": rel.get("id"),
        "title": rel.get("title"),
        "artist": _artist_credit(rel.get("artist-credit")),
        "date": rel.get("date", ""),
        "country": rel.get("country", ""),
        "status": rel.get("status", ""),
        "disambiguation": rel.get("disambiguation", ""),
        "score": rel.get("score"),
        "track_count": rel.get("track-count"),
        "formats": formats,
        "labels": labels,
        "barcode": rel.get("barcode", ""),
        "primary_type": rg.get("primary-type", ""),
        "release_group_id": rg.get("id"),
        "thumbnail": f"{COVER_ART_API}/release/{rel.get('id')}/front-250",
    }


def _safe_filename(value: str) -> str:
    value = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", value).strip(" .")
    return value[:180] or "cover"


def _is_allowed_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return urlparse(url).scheme in ("http", "https") and any(
        host == h or host.endswith("." + h) for h in ALLOWED_DOWNLOAD_HOSTS
    )


# --------------------------------------------------------------------------- #
# Caching & Cover Art Archive fetching
# --------------------------------------------------------------------------- #
class CoverArtError(Exception):
    """Raised when the Cover Art Archive can't be reached or errors."""


_MISSING = object()

MB_CACHE_TTL = 30 * 60  # 30 minutes
MB_CACHE_MAX = 500
_mb_cache: Dict[Any, Any] = {}
_mb_cache_lock = threading.Lock()

CAA_CACHE_TTL = 60 * 60  # 1 hour
CAA_CACHE_MAX = 2000
_caa_cache: Dict[str, Any] = {}
_caa_cache_lock = threading.Lock()

_ia_sizes_cache: Dict[str, Any] = {}
_ia_sizes_lock = threading.Lock()

_head_size_cache: Dict[str, Any] = {}
_head_size_lock = threading.Lock()


def _cache_get(cache: Dict[Any, Any], lock: threading.Lock, key: Any, ttl: float) -> Any:
    now = time.monotonic()
    with lock:
        hit = cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    return _MISSING


def _cache_set(
    cache: Dict[Any, Any], lock: threading.Lock, key: Any, value: Any, max_size: int
) -> None:
    now = time.monotonic()
    with lock:
        if len(cache) >= max_size and key not in cache:
            # Drop the oldest entry.
            oldest = min(cache, key=lambda k: cache[k][0])
            cache.pop(oldest, None)
        cache[key] = (now, value)


def _fetch_caa(mbid: str) -> Optional[Dict[str, Any]]:
    """Return the Cover Art Archive JSON for a release, or None if it has no art."""
    hit = _cache_get(_caa_cache, _caa_cache_lock, mbid, CAA_CACHE_TTL)
    if hit is not _MISSING:
        return hit

    resp = None
    last_exc: Optional[Exception] = None
    for attempt in range(2):  # archive.org occasionally fails transiently; retry once.
        try:
            resp = session.get(f"{COVER_ART_API}/release/{mbid}", timeout=REQUEST_TIMEOUT)
            if resp.status_code < 500:
                break
        except requests.RequestException as exc:
            last_exc, resp = exc, None
        if attempt == 0:
            time.sleep(0.5)

    if resp is None:
        raise CoverArtError(f"Could not reach the Cover Art Archive: {last_exc}")

    if resp.status_code == 404:
        payload = None
    elif resp.ok:
        payload = resp.json()
    else:
        raise CoverArtError(f"Cover Art Archive returned HTTP {resp.status_code}.")

    _cache_set(_caa_cache, _caa_cache_lock, mbid, payload, CAA_CACHE_MAX)
    return payload


def _extract_bucket_mbids(mbid: str, payload: Dict[str, Any]) -> List[str]:
    seen: List[str] = []

    def add(candidate: Optional[str]) -> None:
        if not candidate:
            return
        m = RELEASE_MBID_PATH_RE.search(candidate)
        if m:
            val = m.group(1).lower()
            if val not in seen:
                seen.append(val)

    add(payload.get("release"))
    for img in payload.get("images", []):
        add(img.get("image"))
    if not seen:
        seen.append(mbid.lower())
    return seen


def _parse_ia_file_sizes(files_list: Any) -> Dict[Tuple[str, str], int]:
    sizes: Dict[Tuple[str, str], int] = {}
    original_sources: Set[Tuple[str, str]] = set()
    if not isinstance(files_list, list):
        return sizes
    for entry in files_list:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").lstrip("/")
        match = IA_FILE_RE.match(name)
        if not match:
            continue
        raw_size = entry.get("size")
        if raw_size is None:
            continue
        try:
            size = int(raw_size)
        except (TypeError, ValueError):
            continue
        if size < 0:
            continue
        img_id = match.group("id")
        key = match.group("thumb") or "original"
        pair = (img_id, key)
        is_original = entry.get("source") == "original"
        if key == "original" and pair in original_sources and not is_original:
            continue
        sizes[pair] = size
        if is_original:
            original_sources.add(pair)
    return sizes


def _fetch_ia_file_sizes(bucket_mbid: str) -> Dict[Tuple[str, str], int]:
    hit = _cache_get(_ia_sizes_cache, _ia_sizes_lock, bucket_mbid, CAA_CACHE_TTL)
    if hit is not _MISSING:
        return hit
    try:
        resp = session.get(
            f"{ARCHIVE_METADATA_API}/mbid-{bucket_mbid}/files",
            timeout=REQUEST_TIMEOUT,
        )
        if not resp.ok:
            return {}
        data = resp.json()
    except (requests.RequestException, ValueError):
        return {}
    sizes = _parse_ia_file_sizes((data or {}).get("result"))
    _cache_set(_ia_sizes_cache, _ia_sizes_lock, bucket_mbid, sizes, CAA_CACHE_MAX)
    return sizes


def _parse_content_length(headers: Any) -> Optional[int]:
    raw = headers.get("Content-Length")
    if raw is None:
        return None
    try:
        size = int(str(raw).strip())
    except ValueError:
        return None
    return size if size >= 0 else None


# Display order for art types; anything else is sorted alphabetically after these.
ART_TYPE_ORDER = [
    "Front", "Back", "Booklet", "Medium", "Tray", "Obi", "Spine", "Track",
    "Liner", "Sticker", "Poster", "Watermark", "Raw/Unedited", "Matrix/Runout",
    "Top", "Bottom", "Other", "Unknown",
]


def _collect_ia_file_sizes(mbid: str, payload: Dict[str, Any]) -> Dict[Tuple[str, str], int]:
    file_sizes: Dict[Tuple[str, str], int] = {}
    for bucket in _extract_bucket_mbids(mbid, payload)[:3]:
        file_sizes.update(_fetch_ia_file_sizes(bucket))
    return file_sizes


def _summarise_types(
    payload: Optional[Dict[str, Any]],
    file_sizes: Optional[Dict[Tuple[str, str], int]] = None,
) -> List[Dict[str, Any]]:
    counts: Dict[str, int] = {}
    best_by_type: Dict[str, Dict[str, Any]] = {}
    for img in (payload or {}).get("images", []):
        thumbs = img.get("thumbnails") or {}
        variants: List[Tuple[str, str, str]] = []
        if img.get("image"):
            variants.append(("original", "Original", img["image"]))
        for key, label in (("1200", "1200px"), ("500", "500px"), ("250", "250px")):
            url = thumbs.get(key) or thumbs.get(
                {"250": "small", "500": "large"}.get(key, "")
            )
            if url:
                variants.append((key, label, url))

        img_id = str(img.get("id", ""))
        download_id = str(img["id"]) if img.get("id") is not None else None
        best_key: Optional[str] = None
        best_label: Optional[str] = None
        best_url: Optional[str] = None
        best_bytes: Optional[int] = None
        if variants:
            best_key, best_label, best_url = variants[0]
            if file_sizes:
                best_bytes = file_sizes.get((img_id, best_key))

        for t in img.get("types") or ["Unknown"]:
            counts[t] = counts.get(t, 0) + 1
            if variants:
                size_rank = best_bytes if best_bytes is not None else -1
                flag_rank = (
                    1
                    if (t == "Front" and img.get("front"))
                    or (t == "Back" and img.get("back"))
                    else 0
                )
                rank_tuple = (size_rank, flag_rank)
                current = best_by_type.get(t)
                if current is None or rank_tuple > current["rank"]:
                    best_by_type[t] = {
                        "rank": rank_tuple,
                        "max_bytes": best_bytes,
                        "download_url": best_url,
                        "download_id": download_id,
                        "download_label": best_label,
                    }

    rank = {t: i for i, t in enumerate(ART_TYPE_ORDER)}
    ordered = sorted(counts, key=lambda t: (rank.get(t, len(rank)), t))
    result: List[Dict[str, Any]] = []
    for t in ordered:
        best = best_by_type.get(t) or {}
        result.append(
            {
                "type": t,
                "count": counts[t],
                "max_bytes": best.get("max_bytes"),
                "download_url": best.get("download_url"),
                "download_id": best.get("download_id"),
                "download_label": best.get("download_label"),
            }
        )
    return result


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/search")
def api_search():
    """Search MusicBrainz releases.

    Query params: album, artist, q (raw Lucene / free text), limit, offset.
    """
    album = request.args.get("album", "").strip()
    artist = request.args.get("artist", "").strip()
    free_text = request.args.get("q", "").strip()
    query = _build_query(album, artist, free_text)
    if not query:
        return _error("Please provide an album, artist or search query.", 400)

    try:
        limit = max(1, min(int(request.args.get("limit", 25)), 100))
        offset = max(0, int(request.args.get("offset", 0)))
    except ValueError:
        return _error("limit and offset must be integers.", 400)

    cache_key = ("search", query, limit, offset)
    cached = _cache_get(_mb_cache, _mb_cache_lock, cache_key, MB_CACHE_TTL)
    if cached is not _MISSING:
        out = jsonify(cached)
        out.headers["Cache-Control"] = "public, max-age=900"
        return out

    try:
        resp = _musicbrainz_get("release", {"query": query, "limit": limit, "offset": offset})
    except requests.RequestException as exc:
        return _error(f"Could not reach MusicBrainz: {exc}", 502)

    if resp.status_code in (429, 503):
        err_resp = _error("MusicBrainz is rate limiting requests. Please try again shortly.", 503)
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            err_resp.headers["Retry-After"] = retry_after
        return err_resp
    if not resp.ok:
        return _error(f"MusicBrainz returned HTTP {resp.status_code}.", 502)

    data = resp.json()
    payload = {
        "query": query,
        "count": data.get("count", 0),
        "offset": data.get("offset", offset),
        "limit": limit,
        "releases": [_simplify_release(r) for r in data.get("releases", [])],
    }
    _cache_set(_mb_cache, _mb_cache_lock, cache_key, payload, MB_CACHE_MAX)
    out = jsonify(payload)
    out.headers["Cache-Control"] = "public, max-age=900"
    return out


@app.route("/api/release/<mbid>/art-types")
def api_art_types(mbid: str):
    """Return a summary of which artwork types exist for a release.

    Used by the results list so users can see what's available before
    clicking through. Results are cached, so opening the release afterwards
    doesn't fetch from the Cover Art Archive again.
    """
    if not MBID_RE.match(mbid):
        return _error("Invalid MBID.", 400)
    try:
        payload = _fetch_caa(mbid)
    except CoverArtError as exc:
        return _error(str(exc), 502)

    has_art = bool(payload and payload.get("images"))
    file_sizes = _collect_ia_file_sizes(mbid, payload) if has_art else {}
    types = _summarise_types(payload, file_sizes)
    out = jsonify(
        {
            "id": mbid,
            "has_art": has_art,
            "image_count": len((payload or {}).get("images", [])),
            "types": types,
        }
    )
    out.headers["Cache-Control"] = "public, max-age=3600"
    return out


@app.route("/api/release/<mbid>")
def api_release(mbid: str):
    """Return release details plus all cover art available for it."""
    if not MBID_RE.match(mbid):
        return _error("Invalid MBID.", 400)

    # Release metadata (title / artist) from MusicBrainz unless caller already has it.
    release: Dict[str, Any] = {"id": mbid}
    if request.args.get("meta", "1") != "0":
        mb_cache_key = ("release", mbid.lower())
        cached_release = _cache_get(_mb_cache, _mb_cache_lock, mb_cache_key, MB_CACHE_TTL)
        if cached_release is not _MISSING:
            release = cached_release
        else:
            try:
                mb = _musicbrainz_get(
                    f"release/{mbid}", {"inc": "artist-credits+labels+release-groups"}
                )
                if mb.ok:
                    release = _simplify_release(mb.json())
                    _cache_set(_mb_cache, _mb_cache_lock, mb_cache_key, release, MB_CACHE_MAX)
            except requests.RequestException:
                pass  # Metadata is nice-to-have; artwork is the essential part.

    # Cover art listing from the Cover Art Archive.
    try:
        payload = _fetch_caa(mbid)
    except CoverArtError as exc:
        return _error(str(exc), 502)

    if payload is None:
        return jsonify({"release": release, "images": [], "caa_url": None})

    file_sizes = _collect_ia_file_sizes(mbid, payload)

    images = []
    for img in payload.get("images", []):
        img_id = str(img.get("id", ""))
        thumbs = img.get("thumbnails") or {}
        # Cover Art Archive provides 250/500/1200 thumbnails plus the original.
        sizes = []
        for key, label in (("250", "250px"), ("500", "500px"), ("1200", "1200px")):
            url = thumbs.get(key) or (thumbs.get({"250": "small", "500": "large"}.get(key, "")))
            if url:
                sizes.append(
                    {
                        "key": key,
                        "label": label,
                        "url": url,
                        "bytes": file_sizes.get((img_id, key)),
                    }
                )
        if img.get("image"):
            sizes.append(
                {
                    "key": "original",
                    "label": "Original",
                    "url": img["image"],
                    "bytes": file_sizes.get((img_id, "original")),
                }
            )

        images.append(
            {
                "id": img.get("id"),
                "types": img.get("types") or ["Unknown"],
                "front": img.get("front", False),
                "back": img.get("back", False),
                "comment": img.get("comment", ""),
                "approved": img.get("approved", False),
                "preview": thumbs.get("500") or thumbs.get("large") or img.get("image"),
                "sizes": sizes,
            }
        )

    # Show front covers first, then backs, then everything else.
    images.sort(key=lambda i: (not i["front"], not i["back"]))
    return jsonify({"release": release, "images": images, "caa_url": payload.get("release")})


@app.route("/api/image-size")
def api_image_size():
    """Return Content-Length in bytes for a single Cover Art Archive image URL."""
    url = request.args.get("url", "")
    if not _is_allowed_host(url):
        return _error("Size lookups are only permitted for the Cover Art Archive.", 400)

    cached = _cache_get(_head_size_cache, _head_size_lock, url, CAA_CACHE_TTL)
    if cached is not _MISSING:
        out = jsonify({"url": url, "bytes": cached})
        out.headers["Cache-Control"] = "public, max-age=3600"
        return out

    try:
        upstream = session.head(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
    except requests.RequestException as exc:
        return _error(f"Could not inspect image: {exc}", 502)

    if not _is_allowed_host(upstream.url):
        return _error("Image redirected to an unexpected host.", 400)

    size_bytes = _parse_content_length(upstream.headers) if upstream.ok else None
    if size_bytes is not None:
        _cache_set(_head_size_cache, _head_size_lock, url, size_bytes, CAA_CACHE_MAX)

    out = jsonify({"url": url, "bytes": size_bytes})
    out.headers["Cache-Control"] = "public, max-age=3600"
    return out


@app.route("/api/download")
def api_download():
    """Proxy an image from the Cover Art Archive with a friendly filename.

    Browsers ignore the ``download`` attribute for cross-origin links, so we
    stream the file through Flask and set Content-Disposition ourselves.
    """
    url = request.args.get("url", "")
    name = request.args.get("name", "cover")
    if not _is_allowed_host(url):
        return _error("Downloads are only permitted from the Cover Art Archive.", 400)

    try:
        upstream = session.get(url, stream=True, timeout=REQUEST_TIMEOUT, allow_redirects=True)
    except requests.RequestException as exc:
        return _error(f"Could not fetch image: {exc}", 502)

    if not _is_allowed_host(upstream.url):
        upstream.close()
        return _error("Image redirected to an unexpected host.", 400)
    if not upstream.ok:
        upstream.close()
        return _error(f"Image request failed with HTTP {upstream.status_code}.", 502)

    content_type = upstream.headers.get("Content-Type", "application/octet-stream")
    ext = os.path.splitext(urlparse(upstream.url).path)[1].lower()
    if not ext:
        ext = {"image/png": ".png", "image/gif": ".gif", "application/pdf": ".pdf"}.get(
            content_type.split(";")[0], ".jpg"
        )
    filename = _safe_filename(name) + ext

    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    if upstream.headers.get("Content-Length"):
        headers["Content-Length"] = upstream.headers["Content-Length"]

    def generate():
        try:
            for chunk in upstream.iter_content(chunk_size=64 * 1024):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    return Response(stream_with_context(generate()), content_type=content_type, headers=headers)


@app.errorhandler(404)
def not_found(_e):
    if request.path.startswith("/api/"):
        return _error("Not found.", 404)
    return render_template("index.html"), 404


if __name__ == "__main__":
    # Port 5000 is used by AirPlay Receiver on macOS, so default to 5001.
    app.run(host="0.0.0.0", debug=False, port=int(os.environ.get("PORT", 5001)))
