"""Links that get sent to other people (student links, watch links).

A link built from the *current request's* address is only as good as the address the
teacher happened to open the app on: a localhost / private-IP / tunnel address works for
the teacher and for nobody else ("this site can't be reached"). When PUBLIC_BASE_URL is
set (Render also sets RENDER_EXTERNAL_URL automatically), every shared link is built from
that public address instead.
"""
from flask import current_app, url_for


def public_url(endpoint, **values):
    base = (current_app.config.get("PUBLIC_BASE_URL") or "").rstrip("/")
    path = url_for(endpoint, **values)
    if base.startswith("http"):
        return base + path
    return url_for(endpoint, _external=True, **values)
