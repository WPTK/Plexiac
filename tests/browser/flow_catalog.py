"""The eleven user flows of the browser pass: one id and one title each. Plain data, so the report script can read it
without a browser. `test_flows_browser.py` has one test per id, and the report script lists any id with a missing result."""
from __future__ import annotations

SIZES = ("phone", "wide")

FLOWS = (
    ("first-run-setup", "First run: connect to Plex and walk the setup steps"),
    ("search-and-filter", "Search, filter, typo, nothing found, and back from a result"),
    ("meme-editor", "Open a result in the editor, move the moment, pick a line, caption it and save"),
    ("copy-and-share", "Copy and Share from the editor, with and without a share sheet"),
    ("strip-editor", "Make a strip: add frames, pick lines, remove a frame and save"),
    ("clip-editor", "Make a GIF clip, cancel one, and download it from Saved"),
    ("saved-edit-remove", "Saved: open, edit again, and remove with a question first"),
    ("settings", "Settings: look, reading pace and storage, kept after a reload"),
    ("status-and-pause", "Status: pause, resume and clear the cache"),
    ("keyboard-and-axe", "Keyboard order in the filter sheet and an accessibility scan of the main pages"),
    ("layout-and-links", "No sideways scroll at narrow and wide windows, and the old maker addresses"),
)
