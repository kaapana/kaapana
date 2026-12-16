"""Serves the built web page (ui/dist)."""

from fastapi.staticfiles import StaticFiles


class UiFiles(StaticFiles):
    """Static files whose HTML the browser must ask for on every visit.

    A page the browser stored asks for the scripts of the version it came with, which an
    updated image no longer has. The scripts have hashed names and stay cacheable.
    """

    def file_response(self, full_path, *args, **kwargs):
        response = super().file_response(full_path, *args, **kwargs)
        # By name: a 304 answer has no content type, and it must carry the header too.
        if str(full_path).endswith(".html"):
            response.headers["Cache-Control"] = "no-cache"
        return response
