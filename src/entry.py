"""Cloudflare Python Worker entrypoint for Cover Art Downloader.

Implements the same JSON API as ``app.py`` using the native Cloudflare Workers
Python runtime SDK (``workers``), while static assets (``/``, ``/static/*``)
are served directly from ``./public`` via Cloudflare Workers Static Assets.
"""

import asyncio
import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, unquote, urlencode, urlparse

from workers import Request, Response, WorkerEntrypoint, fetch

DEFAULT_MUSICBRAINZ_API = "https://musicbrainz.org/ws/2"
COVER_ART_API = "https://coverartarchive.org"
ARCHIVE_METADATA_API = "https://archive.org/metadata"

DEFAULT_USER_AGENT = (
    "CoverArtDownloader/1.0 ( https://github.com/aircooledcafe/cover_art_downloader )"
)

# Only proxy downloads from hosts that actually serve Cover Art Archive images.
ALLOWED_DOWNLOAD_HOSTS = ("coverartarchive.org", "archive.org")

MBID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I
)
RELEASE_MBID_PATH_RE = re.compile(
    r"/release/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:/|$)",
    re.I,
)
IA_FILE_RE = re.compile(
    r"^(?:mbid-[0-9a-f-]+-)?(?P<id>\d+)(?:(?:_thumb|-)(?P<thumb>250|500|1200))?\.[^./]+$",
    re.I,
)

# Display order for art types; anything else is sorted alphabetically after these.
ART_TYPE_ORDER = [
    "Front", "Back", "Booklet", "Medium", "Tray", "Obi", "Spine", "Track",
    "Liner", "Sticker", "Poster", "Watermark", "Raw/Unedited", "Matrix/Runout",
    "Top", "Bottom", "Other", "Unknown",
]


# --------------------------------------------------------------------------- #
# Per-isolate rate limiting & caching
# --------------------------------------------------------------------------- #
MB_MIN_INTERVAL = 1.1
MB_MAX_ATTEMPTS = 3
MB_MAX_RETRY_WAIT = 5.0

_mb_lock: Optional[asyncio.Lock] = None
_mb_last_call = 0.0

_MISSING = object()

MB_CACHE_TTL = 30 * 60  # 30 minutes
MB_CACHE_MAX = 500
_mb_cache: Dict[Any, Any] = {}

CAA_CACHE_TTL = 60 * 60  # 1 hour
CAA_CACHE_MAX = 2000
_caa_cache: Dict[str, Any] = {}

_ia_sizes_cache: Dict[str, Any] = {}
_head_size_cache: Dict[str, Any] = {}


def _get_mb_lock() -> asyncio.Lock:
    global _mb_lock
    if _mb_lock is None:
        _mb_lock = asyncio.Lock()
    return _mb_lock


class CoverArtError(Exception):
    """Raised when the Cover Art Archive can't be reached or errors."""


def _user_agent(env: Any) -> str:
    if env is not None:
        val = getattr(env, "COVER_ART_USER_AGENT", None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return os.environ.get("COVER_ART_USER_AGENT", DEFAULT_USER_AGENT)


def _musicbrainz_api(env: Any) -> str:
    if env is not None:
        val = getattr(env, "MUSICBRAINZ_API", None)
        if isinstance(val, str) and val.strip():
            return val.strip().rstrip("/")
    return os.environ.get("MUSICBRAINZ_API", DEFAULT_MUSICBRAINZ_API).rstrip("/")


def _error(
    message: str, status: int, headers: Optional[Dict[str, str]] = None
) -> Response:
    if headers:
        return Response.json({"error": message}, status=status, headers=headers)
    return Response.json({"error": message}, status=status)


def _cache_get(cache: Dict[Any, Any], key: Any, ttl: float) -> Any:
    now = time.monotonic()
    hit = cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    return _MISSING


def _cache_set(cache: Dict[Any, Any], key: Any, value: Any, max_size: int) -> None:
    now = time.monotonic()
    if len(cache) >= max_size and key not in cache:
        oldest = min(cache, key=lambda k: cache[k][0])
        cache.pop(oldest, None)
    cache[key] = (now, value)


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


def _parse_content_length(headers: Any) -> Optional[int]:
    raw = headers.get("Content-Length")
    if raw is None:
        return None
    try:
        size = int(str(raw).strip())
    except ValueError:
        return None
    return size if size >= 0 else None


def _get_param(params: Dict[str, List[str]], key: str, default: str = "") -> str:
    values = params.get(key)
    return values[0] if values else default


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
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme in ("http", "https") and any(
        host == h or host.endswith("." + h) for h in ALLOWED_DOWNLOAD_HOSTS
    )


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


async def _musicbrainz_get(
    path: str, params: Dict[str, Any], user_agent: str, mb_api: str
) -> Response:
    global _mb_last_call
    query = urlencode({**params, "fmt": "json"})
    url = f"{mb_api}/{path}?{query}"
    headers = {"User-Agent": user_agent, "Accept": "application/json"}

    async with _get_mb_lock():
        wait = MB_MIN_INTERVAL - (time.monotonic() - _mb_last_call)
        if wait > 0:
            await asyncio.sleep(wait)
        for attempt in range(MB_MAX_ATTEMPTS):
            try:
                resp = await fetch(url, headers=headers)
            finally:
                _mb_last_call = time.monotonic()
            # 503/429 are MusicBrainz's rate-limit responses; honor Retry-After/Reset or back off.
            if resp.status not in (429, 503) or attempt == MB_MAX_ATTEMPTS - 1:
                break
            retry_wait = _parse_retry_wait(resp.headers, attempt)
            if retry_wait is None:
                break
            await asyncio.sleep(max(MB_MIN_INTERVAL, retry_wait))
        return resp


async def _fetch_caa(mbid: str, user_agent: str) -> Optional[Dict[str, Any]]:
    """Return the Cover Art Archive JSON for a release, or None if it has no art."""
    hit = _cache_get(_caa_cache, mbid, CAA_CACHE_TTL)
    if hit is not _MISSING:
        return hit

    url = f"{COVER_ART_API}/release/{mbid}"
    headers = {"User-Agent": user_agent, "Accept": "application/json"}
    resp: Optional[Response] = None
    last_exc: Optional[Exception] = None

    for attempt in range(2):  # archive.org occasionally fails transiently; retry once.
        try:
            resp = await fetch(url, headers=headers)
            if resp.status < 500:
                break
        except Exception as exc:
            last_exc, resp = exc, None
        if attempt == 0:
            await asyncio.sleep(0.5)

    if resp is None:
        raise CoverArtError(f"Could not reach the Cover Art Archive: {last_exc}")

    if resp.status == 404:
        payload = None
    elif 200 <= resp.status < 300:
        payload = json.loads(await resp.text())
    else:
        raise CoverArtError(f"Cover Art Archive returned HTTP {resp.status}.")

    _cache_set(_caa_cache, mbid, payload, CAA_CACHE_MAX)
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


async def _fetch_ia_file_sizes(
    bucket_mbid: str, user_agent: str
) -> Dict[Tuple[str, str], int]:
    hit = _cache_get(_ia_sizes_cache, bucket_mbid, CAA_CACHE_TTL)
    if hit is not _MISSING:
        return hit

    url = f"{ARCHIVE_METADATA_API}/mbid-{bucket_mbid}/files"
    headers = {"User-Agent": user_agent, "Accept": "application/json"}
    try:
        resp = await fetch(url, headers=headers)
        if not (200 <= resp.status < 300):
            return {}
        data = json.loads(await resp.text())
    except Exception:
        return {}

    sizes = _parse_ia_file_sizes((data or {}).get("result"))
    _cache_set(_ia_sizes_cache, bucket_mbid, sizes, CAA_CACHE_MAX)
    return sizes


async def _collect_ia_file_sizes(
    mbid: str, payload: Dict[str, Any], user_agent: str
) -> Dict[Tuple[str, str], int]:
    buckets = _extract_bucket_mbids(mbid, payload)[:3]
    file_sizes: Dict[Tuple[str, str], int] = {}
    if len(buckets) == 1:
        file_sizes.update(await _fetch_ia_file_sizes(buckets[0], user_agent))
    elif buckets:
        results = await asyncio.gather(
            *(_fetch_ia_file_sizes(b, user_agent) for b in buckets)
        )
        for partial in results:
            file_sizes.update(partial)
    return file_sizes


# --------------------------------------------------------------------------- #
# Route handlers
# --------------------------------------------------------------------------- #
async def _handle_search(
    params: Dict[str, List[str]], user_agent: str, mb_api: str
) -> Response:
    album = _get_param(params, "album").strip()
    artist = _get_param(params, "artist").strip()
    free_text = _get_param(params, "q").strip()
    query = _build_query(album, artist, free_text)
    if not query:
        return _error("Please provide an album, artist or search query.", 400)

    try:
        limit = max(1, min(int(_get_param(params, "limit", "25")), 100))
        offset = max(0, int(_get_param(params, "offset", "0")))
    except ValueError:
        return _error("limit and offset must be integers.", 400)

    cache_key = ("search", query, limit, offset)
    cached = _cache_get(_mb_cache, cache_key, MB_CACHE_TTL)
    if cached is not _MISSING:
        return Response.json(
            cached, headers={"Cache-Control": "public, max-age=900"}
        )

    try:
        resp = await _musicbrainz_get(
            "release",
            {"query": query, "limit": limit, "offset": offset},
            user_agent,
            mb_api,
        )
    except Exception as exc:
        return _error(f"Could not reach MusicBrainz: {exc}", 502)

    if resp.status in (429, 503):
        retry_after = resp.headers.get("Retry-After")
        err_headers = {"Retry-After": retry_after} if retry_after else None
        return _error(
            "MusicBrainz is rate limiting requests. Please try again shortly.",
            503,
            headers=err_headers,
        )
    if not (200 <= resp.status < 300):
        return _error(f"MusicBrainz returned HTTP {resp.status}.", 502)

    data = json.loads(await resp.text())
    payload = {
        "query": query,
        "count": data.get("count", 0),
        "offset": data.get("offset", offset),
        "limit": limit,
        "releases": [_simplify_release(r) for r in data.get("releases", [])],
    }
    _cache_set(_mb_cache, cache_key, payload, MB_CACHE_MAX)
    return Response.json(payload, headers={"Cache-Control": "public, max-age=900"})


async def _handle_art_types(mbid: str, user_agent: str) -> Response:
    if not MBID_RE.match(mbid):
        return _error("Invalid MBID.", 400)
    try:
        payload = await _fetch_caa(mbid, user_agent)
    except CoverArtError as exc:
        return _error(str(exc), 502)

    has_art = bool(payload and payload.get("images"))
    file_sizes = (
        await _collect_ia_file_sizes(mbid, payload, user_agent) if has_art else {}
    )
    types = _summarise_types(payload, file_sizes)
    return Response.json(
        {
            "id": mbid,
            "has_art": has_art,
            "image_count": len((payload or {}).get("images", [])),
            "types": types,
        },
        headers={"Cache-Control": "public, max-age=3600"},
    )


async def _handle_release(
    mbid: str, params: Dict[str, List[str]], user_agent: str, mb_api: str
) -> Response:
    if not MBID_RE.match(mbid):
        return _error("Invalid MBID.", 400)

    release: Dict[str, Any] = {"id": mbid}
    if _get_param(params, "meta", "1") != "0":
        mb_cache_key = ("release", mbid.lower())
        cached_release = _cache_get(_mb_cache, mb_cache_key, MB_CACHE_TTL)
        if cached_release is not _MISSING:
            release = cached_release
        else:
            try:
                mb = await _musicbrainz_get(
                    f"release/{mbid}",
                    {"inc": "artist-credits+labels+release-groups"},
                    user_agent,
                    mb_api,
                )
                if 200 <= mb.status < 300:
                    release = _simplify_release(json.loads(await mb.text()))
                    _cache_set(_mb_cache, mb_cache_key, release, MB_CACHE_MAX)
            except Exception:
                pass  # Metadata is nice-to-have; artwork is the essential part.

    try:
        payload = await _fetch_caa(mbid, user_agent)
    except CoverArtError as exc:
        return _error(str(exc), 502)

    if payload is None:
        return Response.json({"release": release, "images": [], "caa_url": None})

    file_sizes = await _collect_ia_file_sizes(mbid, payload, user_agent)

    images = []
    for img in payload.get("images", []):
        img_id = str(img.get("id", ""))
        thumbs = img.get("thumbnails") or {}
        sizes = []
        for key, label in (("250", "250px"), ("500", "500px"), ("1200", "1200px")):
            url = thumbs.get(key) or thumbs.get(
                {"250": "small", "500": "large"}.get(key, "")
            )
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
                "preview": thumbs.get("500")
                or thumbs.get("large")
                or img.get("image"),
                "sizes": sizes,
            }
        )

    images.sort(key=lambda i: (not i["front"], not i["back"]))
    return Response.json(
        {"release": release, "images": images, "caa_url": payload.get("release")}
    )


async def _handle_image_size(
    params: Dict[str, List[str]], user_agent: str
) -> Response:
    url = _get_param(params, "url")
    if not _is_allowed_host(url):
        return _error(
            "Size lookups are only permitted for the Cover Art Archive.", 400
        )

    cached = _cache_get(_head_size_cache, url, CAA_CACHE_TTL)
    if cached is not _MISSING:
        return Response.json(
            {"url": url, "bytes": cached},
            headers={"Cache-Control": "public, max-age=3600"},
        )

    try:
        upstream = await fetch(
            url, method="HEAD", headers={"User-Agent": user_agent}
        )
    except Exception as exc:
        return _error(f"Could not inspect image: {exc}", 502)

    final_url = getattr(getattr(upstream, "js_object", None), "url", None) or url
    if not _is_allowed_host(final_url):
        return _error("Image redirected to an unexpected host.", 400)

    size_bytes = (
        _parse_content_length(upstream.headers)
        if 200 <= upstream.status < 300
        else None
    )
    if size_bytes is not None:
        _cache_set(_head_size_cache, url, size_bytes, CAA_CACHE_MAX)

    return Response.json(
        {"url": url, "bytes": size_bytes},
        headers={"Cache-Control": "public, max-age=3600"},
    )


async def _handle_download(params: Dict[str, List[str]], user_agent: str) -> Response:
    url = _get_param(params, "url")
    name = _get_param(params, "name", "cover")
    if not _is_allowed_host(url):
        return _error(
            "Downloads are only permitted from the Cover Art Archive.", 400
        )

    try:
        upstream = await fetch(url, headers={"User-Agent": user_agent})
    except Exception as exc:
        return _error(f"Could not fetch image: {exc}", 502)

    final_url = upstream.js_object.url or url
    if not _is_allowed_host(final_url):
        return _error("Image redirected to an unexpected host.", 400)
    if not (200 <= upstream.status < 300):
        return _error(
            f"Image request failed with HTTP {upstream.status}.", 502
        )

    content_type = upstream.headers.get("Content-Type", "application/octet-stream")
    ext = os.path.splitext(urlparse(final_url).path)[1].lower()
    if not ext:
        ext = {
            "image/png": ".png",
            "image/gif": ".gif",
            "application/pdf": ".pdf",
        }.get(content_type.split(";")[0], ".jpg")
    filename = _safe_filename(name) + ext

    headers = {
        "Content-Type": content_type,
        "Content-Disposition": f'attachment; filename="{filename}"',
    }
    if upstream.headers.get("Content-Length"):
        headers["Content-Length"] = upstream.headers["Content-Length"]

    return Response(upstream.body, status=200, headers=headers)


# --------------------------------------------------------------------------- #
# Worker Entrypoint
# --------------------------------------------------------------------------- #
class Default(WorkerEntrypoint):
    async def fetch(self, request: Request) -> Response:
        parsed = urlparse(request.url)
        path = parsed.path
        params = parse_qs(parsed.query, keep_blank_values=True)
        user_agent = _user_agent(self.env)
        mb_api = _musicbrainz_api(self.env)

        if path.startswith("/api/"):
            method = getattr(request.method, "value", str(request.method)).upper()
            if method != "GET":
                return _error("Method not allowed.", 405)

            if path == "/api/search":
                return await _handle_search(params, user_agent, mb_api)

            if path == "/api/image-size":
                return await _handle_image_size(params, user_agent)

            if path == "/api/download":
                return await _handle_download(params, user_agent)

            if path.startswith("/api/release/"):
                rest = path[len("/api/release/") :].strip("/")
                parts = [unquote(p) for p in rest.split("/") if p]
                if len(parts) == 2 and parts[1] == "art-types":
                    return await _handle_art_types(parts[0], user_agent)
                if len(parts) == 1:
                    return await _handle_release(parts[0], params, user_agent, mb_api)

            return _error("Not found.", 404)

        # Static assets fallback (when not already served directly by the edge)
        if hasattr(self.env, "ASSETS"):
            asset_resp = await self.env.ASSETS.fetch(request)
            if asset_resp.status == 404:
                index_url = f"{parsed.scheme}://{parsed.netloc}/index.html"
                index_resp = await self.env.ASSETS.fetch(Request(index_url))
                if 200 <= index_resp.status < 300:
                    return Response(
                        index_resp.body,
                        status=404,
                        headers={"Content-Type": "text/html; charset=utf-8"},
                    )
            return asset_resp

        return _error("Not found.", 404)
