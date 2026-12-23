"""Item facets as numpy arrays: filter masks and facet counts without touching SQLite per search."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

import numpy as np

from ..models import FACETS, MULTI_VALUED


@dataclass
class _Facet:
    """The values of one facet. `codes` has one entry per item for single-valued facets (-1 = no value).
    Multi-valued facets are stored as pairs (`entry_row`, `entry_code`): item row i has value code c."""
    values: list[str]
    codes: np.ndarray | None = None
    entry_row: np.ndarray | None = None
    entry_code: np.ndarray | None = None
    rank: np.ndarray | None = None      # position of each value in alphabetical order, for tie-breaks

    def selected(self, wanted: list[str]) -> np.ndarray:
        index = {v: i for i, v in enumerate(self.values)}
        return np.array([index[v] for v in wanted if v in index], np.int64)


def title_value(row: sqlite3.Row) -> str:
    """What the title filter calls an item: the show for an episode, "Name (year)" for a film."""
    if row["kind"] == "episode":
        return row["show_title"] or row["title"]
    return f"{row['title']} ({row['year']})" if row["year"] else row["title"]


def _item_values(row: sqlite3.Row, facets: dict, lib_title: str) -> dict[str, list[str]]:
    year = row["year"]
    show, season = row["show_title"], row["season"]
    single = {
        "library": lib_title,
        "kind": row["kind"],
        "show": show,
        "season": f"{show} - S{season:02d}" if show and season is not None else None,
        "decade": f"{year // 10 * 10}s" if year else None,
        "year": str(year) if year else None,
        "studio": facets.get("studio"),
        "resolution": row["resolution"],
        "hdr": row["hdr"],
        "watched": "watched" if row["watched"] else "unwatched",
        "sub_source": row["sub_source"],
        "title": title_value(row),
    }
    out = {name: [v] for name, v in single.items() if v}
    for name in MULTI_VALUED:
        out[name] = list(dict.fromkeys(facets.get(name) or []))
    return out


# Only the columns `_item_values` and the title sort read: `media` and `sub_detail` are large JSON blobs that the
# facets never use, and `item` has more columns besides.
_FROM_SQL = "FROM item i JOIN library l ON l.id = i.library_id WHERE i.gone = 0 AND l.enabled = 1 ORDER BY i.id"
_LOAD_SQL = (
    "SELECT i.id, i.title, i.show_title, i.season, i.episode, i.kind, i.year, i.resolution, i.hdr, i.watched, "
    "i.sub_source, i.facets, i.n_tokens, l.title AS library_title " + _FROM_SQL)
# The columns above that writing to the index changes (index/store.py and the crawler): see ItemFacets.patched.
_PATCH_SQL = "SELECT i.id, i.n_tokens, i.sub_source " + _FROM_SQL


def _build_facet(name: str, per_row: list[list[str]]) -> _Facet:
    """One facet from each row's values."""
    vocab: dict[str, int] = {}
    entry_row: list[int] = []
    entry_code: list[int] = []
    for r, vals in enumerate(per_row):
        for v in vals:
            entry_row.append(r)
            entry_code.append(vocab.setdefault(v, len(vocab)))
    facet = _Facet(values=list(vocab))
    facet.rank = np.empty(len(vocab), np.int64)
    facet.rank[sorted(range(len(vocab)), key=facet.values.__getitem__)] = np.arange(len(vocab))
    if name in MULTI_VALUED:
        facet.entry_row = np.asarray(entry_row, np.int64)
        facet.entry_code = np.asarray(entry_code, np.int64)
    else:
        facet.codes = np.full(len(per_row), -1, np.int64)
        facet.codes[entry_row] = entry_code
    return facet


_MASK_MEMO_MAX = 256


class ItemFacets:
    """All items that can appear in results (not gone, library enabled), one row each, ordered by item id.

    Attributes used by the searcher: `ids` (item ids), `n_tokens`, and `title_rank` (position of each row when
    sorted by title, for tie-breaks and for browsing)."""

    def __init__(self, ids: np.ndarray, n_tokens: np.ndarray, title_rank: np.ndarray, facets: dict[str, _Facet]):
        self.ids = ids
        self.n_tokens = n_tokens
        self.title_rank = title_rank
        self._facets = facets
        # Filter masks by (facet, values). This object never changes once built, so a mask never goes stale; a reload
        # or a patch builds a new object and with it a new memo. shortcut: cleared when full, not an LRU; upgrade if hit rate matters.
        self._mask_memo: dict[tuple[str, tuple[str, ...]], np.ndarray] = {}

    @classmethod
    def load(cls, con: sqlite3.Connection) -> ItemFacets:
        rows = con.execute(_LOAD_SQL).fetchall()
        n = len(rows)
        per_row: dict[str, list[list[str]]] = {f: [] for f in FACETS}
        for row in rows:
            values = _item_values(row, json.loads(row["facets"] or "{}"), row["library_title"])
            for f in FACETS:
                per_row[f].append(values.get(f, []))
        facets = {f: _build_facet(f, per_row[f]) for f in FACETS}
        sort_key = sorted(range(n), key=lambda r: (
            (rows[r]["show_title"] or rows[r]["title"]).casefold(),
            rows[r]["season"] if rows[r]["season"] is not None else -1,
            rows[r]["episode"] if rows[r]["episode"] is not None else -1,
            rows[r]["title"].casefold(), rows[r]["id"]))
        title_rank = np.empty(n, np.int64)
        title_rank[sort_key] = np.arange(n)
        return cls(np.array([r["id"] for r in rows], np.int64), np.array([r["n_tokens"] for r in rows], np.int64),
                   title_rank, facets)

    def patched(self, con: sqlite3.Connection) -> ItemFacets | None:
        """A new table that differs from this one in what an index write changes, sharing the rest; this one is left
        as it is for the searches reading it. None when the rows are no longer the same items (load again)."""
        cur = con.cursor()
        cur.row_factory = None
        rows = cur.execute(_PATCH_SQL).fetchall()
        ids = np.fromiter((r[0] for r in rows), np.int64, len(rows))
        if not np.array_equal(ids, self.ids):
            return None
        n_tokens = np.fromiter((r[1] for r in rows), np.int64, len(rows))
        sub_source = _build_facet("sub_source", [[r[2]] if r[2] else [] for r in rows])
        return ItemFacets(self.ids, n_tokens, self.title_rank, {**self._facets, "sub_source": sub_source})

    def __len__(self) -> int:
        return len(self.ids)

    def rows(self, item_ids: np.ndarray) -> np.ndarray:
        """Item id to row index; -1 for an id that is not in the facets (gone, disabled library, unknown)."""
        item_ids = np.asarray(item_ids, np.int64)
        if len(self.ids) == 0:
            return np.full(len(item_ids), -1, np.int64)
        pos = np.minimum(np.searchsorted(self.ids, item_ids), len(self.ids) - 1)
        return np.where(self.ids[pos] == item_ids, pos, -1)

    def _facet_mask(self, name: str, wanted: list[str]) -> np.ndarray:
        """The rows holding any of `wanted` in facet `name`. Read-only, shared between calls."""
        key = (name, tuple(sorted(set(wanted))))
        out = self._mask_memo.get(key)
        if out is None:
            out = self._compute_mask(name, wanted)
            out.flags.writeable = False
            if len(self._mask_memo) >= _MASK_MEMO_MAX:
                self._mask_memo.clear()
            self._mask_memo[key] = out      # a racing thread stores an equal array: harmless
        return out

    def _compute_mask(self, name: str, wanted: list[str]) -> np.ndarray:
        facet = self._facets[name]
        codes = facet.selected(wanted)
        if facet.codes is not None:
            return np.isin(facet.codes, codes)
        assert facet.entry_row is not None and facet.entry_code is not None  # noqa: S101 - a multi-valued facet
        out = np.zeros(len(self), bool)
        out[facet.entry_row[np.isin(facet.entry_code, codes)]] = True
        return out

    def mask(self, filters: dict[str, list[str]], skip: str | None = None) -> np.ndarray | None:
        """Items passing every filter: values inside a facet are OR-ed, facets are AND-ed. `skip` leaves one
        facet out. None when no filter applies."""
        out: np.ndarray | None = None
        for name, wanted in filters.items():
            if name == skip or not wanted or name not in self._facets:
                continue
            m = self._facet_mask(name, wanted)
            out = m if out is None else out & m
        return out

    def title_rows(self, matched: np.ndarray, weights: np.ndarray | None = None) -> list[tuple[str, str, int]]:
        """(title, kind, lines) for every title with a matched row, most lines first, then by name. `weights` is the
        number of lines per row; without it each matched row counts one."""
        facet, kind = self._facets["title"], self._facets["kind"]
        assert facet.codes is not None and kind.codes is not None and facet.rank is not None  # noqa: S101 - both single-valued, set by load
        sel = matched & (facet.codes >= 0)
        codes = facet.codes[sel]
        size = len(facet.values)
        if weights is None:
            lines = np.bincount(codes, minlength=size)
        else:
            lines = np.bincount(codes, weights=weights[sel], minlength=size).astype(np.int64)
        kind_of = np.full(size, -1, np.int64)
        kind_of[codes] = kind.codes[sel]
        seen = np.nonzero(np.bincount(codes, minlength=size))[0]
        order = seen[np.lexsort((facet.rank[seen], -lines[seen]))]
        return [(facet.values[c], kind.values[kind_of[c]] if kind_of[c] >= 0 else "", int(lines[c])) for c in order]

    def counts(self, matched: np.ndarray, filters: dict[str, list[str]],
               top: int = 30) -> dict[str, list[tuple[str, int]]]:
        """Per facet, (value, items) among `matched` (a boolean mask over rows) that pass every filter except
        the facet's own. Sorted by count then value, cut to `top`; selected values are always listed."""
        out: dict[str, list[tuple[str, int]]] = {}
        for name, facet in self._facets.items():
            if name == "title":      # a filter only: the Filter sheet counts titles itself (title_rows), search output has no such facet
                continue
            others = self.mask(filters, skip=name)
            m = matched if others is None else matched & others
            assert facet.rank is not None  # noqa: S101 - set by load for every facet
            if facet.codes is not None:
                counts = np.bincount(facet.codes[m & (facet.codes >= 0)], minlength=len(facet.values))
            else:
                assert facet.entry_row is not None and facet.entry_code is not None  # noqa: S101 - a multi-valued facet
                counts = np.bincount(facet.entry_code[m[facet.entry_row]], minlength=len(facet.values))
            chosen = set(facet.selected(filters.get(name) or []).tolist())
            seen = np.nonzero(counts)[0]
            rows = seen[np.lexsort((facet.rank[seen], -counts[seen]))][:top].tolist()
            rows += [c for c in sorted(chosen) if c not in rows]
            if rows:
                out[name] = [(facet.values[c], int(counts[c])) for c in rows]
        return out
