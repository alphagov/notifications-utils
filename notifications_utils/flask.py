from collections.abc import Container
from typing import Final

from flask import abort, current_app, request

_dot_segments: Final[Container] = (".", "..")


def reject_dot_segments() -> None:
    "Intended for use as a `before_request` hook to disallow path traversal"

    # this is the path_info from *before* flask normalized it
    path_info = request.environ.get("PATH_INFO", "")

    if any(seg in _dot_segments for seg in path_info.split("/")):
        current_app.logger.warning(
            "Rejecting request: original path_info included path traversal segment",
            extra={"original_path_info": path_info},
        )
        abort(400, description="Path traversal segments are not supported.")
