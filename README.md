# Cover Art Downloader

A Flask web app for searching [MusicBrainz](https://musicbrainz.org/doc/MusicBrainz_API/Search) releases and downloading their artwork from the [Cover Art Archive](https://musicbrainz.org/doc/Cover_Art_Archive/API).

- Search by album and/or artist
- Pick the release you want from the results
- See all the artwork for that release (Front, Back, Booklet, Medium, …), filter it by type, and download it at 250px, 500px, 1200px or the original size

All API calls use JSON (`fmt=json`). The UI uses only plain HTML, CSS and JavaScript, with no external CSS frameworks.

## Local Setup (Flask)

```bash
python3 -m venv cover_art_downloader_venv
source cover_art_downloader_venv/bin/activate
pip install -r requirements.txt
python app.py
```

Then open http://127.0.0.1:5001.

Set `PORT` to use a different port, `COVER_ART_USER_AGENT` to identify your client (e.g. `MyCoverApp/1.0 ( you@example.com )`), and optionally `MUSICBRAINZ_API` to point at a custom MusicBrainz mirror or proxy (defaults to `https://musicbrainz.org/ws/2`).

### Running with Gunicorn

For self-hosting with Gunicorn, a preconfigured [`gunicorn.conf.py`](gunicorn.conf.py) runs a single multithreaded worker (`workers = 1`, `worker_class = "gthread"`, `threads = 8`, `timeout = 60`) so the MusicBrainz rate-limit lock and in-memory caches are shared across concurrent requests:

```bash
gunicorn -c gunicorn.conf.py app:app
```

Gunicorn defaults to `0.0.0.0:8080` (override with `PORT`). On macOS, prefix with `NO_PROXY=*` (`NO_PROXY=* gunicorn -c gunicorn.conf.py app:app`) to avoid system-proxy fork safety issues.

## Deploying to Cloudflare Workers (via GitHub)

The project includes a native Cloudflare Python Worker ([`src/entry.py`](src/entry.py)) and static assets in `public/` configured via [`wrangler.toml`](wrangler.toml) and [`pyproject.toml`](pyproject.toml).

1. Commit and push the repository to GitHub (`main` branch).
2. In the [Cloudflare Dashboard](https://dash.cloudflare.com/), go to **Workers & Pages** → **Create application** → **Import a repository** (GitHub) and select `cover_art_downloader`.
3. Keep the default settings:
   - **Project name:** `cover-art-downloader` (must match `name` in [`wrangler.toml`](wrangler.toml))
   - **Build command:** *(leave empty)*
   - **Deploy command:** `npx wrangler deploy` (or `uv run pywrangler deploy`)
4. Click **Save and Deploy**. Cloudflare will automatically build and deploy on every push to `main`.

## JSON API

| Endpoint | Description |
|---|---|
| `GET /api/search?album=&artist=&q=&limit=&offset=` | Search MusicBrainz releases |
| `GET /api/release/<mbid>/art-types` | Which artwork types a release has, with counts (used by the results list) |
| `GET /api/release/<mbid>` | Release details plus the available artwork and sizes (pass `?meta=0` to skip the MusicBrainz metadata lookup) |
| `GET /api/image-size?url=` | Returns `Content-Length` bytes for an allowed Cover Art Archive / archive.org image URL |
| `GET /api/download?url=&name=` | Fetches an image through the app with a readable filename (only allows Cover Art Archive and archive.org hosts) |

MusicBrainz requests are serialized and throttled to stay within MusicBrainz's 1 request/second guideline.
