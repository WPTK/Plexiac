"""The indexed typo lookup answers exactly as the scan of every near-length word it replaced."""
from __future__ import annotations

import heapq
import random

import pytest
from rapidfuzz import process
from rapidfuzz.distance import OSA

from plexiac.index.speller import MIN_WORD_LEN, SHORT_WORD_LEN, Speller


def scan(terms: dict[str, int], word: str, limit: int, min_docs: int) -> list[str]:
    """The previous lookup, kept as the reference."""
    if len(word) < MIN_WORD_LEN:
        return []
    max_dist = 1 if len(word) < SHORT_WORD_LEN else 2
    found: list[tuple[int, int, str]] = []
    for n in range(len(word) - max_dist, len(word) + max_dist + 1):
        words = [t for t in terms if len(t) == n]
        for term, dist, _ in process.extract(word, words, scorer=OSA.distance, score_cutoff=max_dist, limit=None):
            if dist > 0 and terms[term] >= min_docs:
                found.append((int(dist), -terms[term], term))
    return [term for _, _, term in heapq.nsmallest(limit, found)]


def edit(rng: random.Random, word: str, alphabet: str) -> str:
    at = rng.randrange(len(word) + 1)
    kind = rng.choice(("insert", "delete", "replace", "swap", "swap"))
    if kind == "insert" or not word:
        return word[:at] + rng.choice(alphabet) + word[at:]
    at = min(at, len(word) - 1)
    if kind == "delete":
        return word[:at] + word[at + 1:]
    if kind == "replace":
        return word[:at] + rng.choice(alphabet) + word[at + 1:]
    at = min(at, len(word) - 2)
    return word if at < 0 else word[:at] + word[at + 1] + word[at] + word[at + 2:]


# Small alphabets make near neighbours and repeated letters common; the last one is outside ASCII and the BMP.
@pytest.mark.parametrize("alphabet", ["ab", "abcd", "abcdefghijklmnopqrstuvwxyz", "a\u00e9\u00df\u4e16\U0001d11e"])
@pytest.mark.parametrize("seed", range(3))
def test_same_suggestions_as_the_scan(alphabet, seed):
    rng = random.Random(f"{alphabet}-{seed}")
    terms: dict[str, int] = {}
    for _ in range(300):
        word = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 16)))
        terms[word] = rng.randint(1, 30)
        for _ in range(3):      # families of neighbours, so most lookups have something to find
            terms[edit(rng, word, alphabet) or word] = rng.randint(1, 30)
    speller = Speller(terms.items())
    vocabulary = list(terms)
    for _ in range(600):
        typed = rng.choice(vocabulary)
        for _ in range(rng.randint(0, 3)):
            typed = edit(rng, typed, alphabet)
        limit, min_docs = rng.choice((1, 3, 1000)), rng.choice((0, 0, 15))
        assert speller.suggest(typed, limit, min_docs) == scan(terms, typed, limit, min_docs), typed


@pytest.mark.parametrize("length", range(3, 14))
def test_every_one_and_two_edit_neighbour_is_found(length):
    """All single edits and all pairs of swaps of one word, so each swap lands on each part boundary."""
    word = "abcdefghijklm"[:length]
    swaps = {word[:i] + word[i + 1] + word[i] + word[i + 2:] for i in range(length - 1)}
    twice = {w[:i] + w[i + 1] + w[i] + w[i + 2:] for w in swaps for i in range(length - 1)}
    subbed = {w[:i] + "z" + w[i + 1:] for w in swaps | {word} for i in range(length)}
    grown = {w[:i] + "z" + w[i:] for w in swaps | {word} for i in range(length + 1)}
    shrunk = {w[:i] + w[i + 1:] for w in swaps | {word} for i in range(length)}
    terms = dict.fromkeys(swaps | twice | subbed | grown | shrunk | {word}, 2)
    speller = Speller(terms.items())
    for typed in (word, *sorted(terms)[::17]):
        assert speller.suggest(typed, len(terms)) == scan(terms, typed, len(terms), 0), typed


def test_empty_vocabulary():
    assert Speller([]).suggest("anything") == []
    assert len(Speller([])) == 0
