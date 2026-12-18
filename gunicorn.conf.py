"""Gunicorn configuration for self-hosting the Flask app (app:app).

Uses a single worker process with multiple threads so all requests share the
in-process MusicBrainz rate-limit lock and TTL caches while allowing concurrent
Cover Art Archive artwork-type and size lookups.
"""

import os

port = os.environ.get("PORT", "8080")
bind = f"0.0.0.0:{port}"

# Keep workers at 1 so _mb_lock and in-memory caches are shared across threads.
workers = 1
worker_class = "gthread"
threads = 8
timeout = 60
proc_name = "caa"
