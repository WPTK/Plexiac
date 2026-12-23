"""The one place that builds a JSON error answer: `{"error": sentence, "code": code[, "field": name]}`.

The sentence is for people and may change; the code is for tools and is one of a closed set. Every error answer in the
app goes through `body()`, so an answer without a code, or with a code outside the set, cannot be sent."""
from __future__ import annotations

CODES: dict[str, str] = {
    "bad_request": "The request was malformed or named something that does not exist.",
    "invalid_value": "A value was readable but not acceptable.",
    "not_found": "There is nothing at that address.",
    "conflict": "The request clashes with the current state.",
    "forbidden": "The request was refused by the cross-site rule.",
    "host_not_allowed": "The address the request was sent to is not one Plexiac answers to.",
    "too_large": "What was sent is larger than the limit.",
    "unsupported_type": "That kind of content is not accepted.",
    "timeout": "The client took too long to send the request.",
    "busy": "Plexiac is rendering as much as it may; try again.",
    "cancelled": "The client went away and the work was stopped.",
    "shutting_down": "Plexiac is stopping; try again in a moment.",
    "internal": "Something unexpected went wrong; the log has the details.",
    "bad_gateway": "A service Plexiac depends on did not answer as needed.",
    "disk_full": "The data folder is full.",
    "title_gone": "The title is no longer in the index.",
    "file_missing": "The title's file is not where Plex said.",
    "file_outside_roots": "The title's file is outside the folders Plexiac may read.",
    "no_video": "The file has no video stream.",
    "render_timeout": "A render took too long and was stopped.",
    "source_unreadable": "FFmpeg could not read the title's file.",
    "no_picture": "FFmpeg ran, read the file and made no picture.",
    "saved_gone": "The saved entry is no longer there.",
    "links_off": "Share links are not turned on.",
}

# Used when a raise site names no code. Any status the app can answer maps to one code.
DEFAULT_CODE: dict[int, str] = {
    400: "bad_request", 403: "forbidden", 404: "not_found", 408: "timeout", 409: "conflict", 413: "too_large",
    415: "unsupported_type", 421: "host_not_allowed", 422: "invalid_value", 429: "busy", 499: "cancelled",
    500: "internal", 502: "bad_gateway", 503: "shutting_down", 504: "render_timeout", 507: "disk_full",
}


def code_for(status: int) -> str:
    """The default code for a status. A status with no entry (405 from the router, say) falls back to its class."""
    return DEFAULT_CODE.get(status) or ("bad_request" if status < 500 else "internal")


def body(status: int, message: str, field: str | None = None, *, code: str | None = None) -> dict[str, str]:
    """The JSON body of an error answer. A code that is not in `CODES` is a bug and raises KeyError at once."""
    code = code or code_for(status)
    if code not in CODES:
        raise KeyError(code)
    return {"error": message, "code": code, **({"field": field} if field else {})}
