"""Scoring and report rendering.

One strict score per expected field: Correct / Wrong / Missing (see reports/2026-11-30/minexa_benchmark_report_20261130.md,
section 4 and "Appendix: detailed rules").
"""
import html as html_lib
import json
import os
import re
import statistics
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from functools import lru_cache
from typing import Any
from urllib.parse import unquote, urljoin

import numpy as np
from lxml import etree
from rich.console import Console
from rich.table import Table
from scipy.optimize import linear_sum_assignment

import services
from settings import COST_SCENARIOS, MINEXA_PLANS, PARALLEL_RUNS, PRICES, PROVIDERS, minexa_url_cost

console = Console()

CORRECT, WRONG, MISSING = "correct", "wrong", "missing"
TAGGED = "correct (text_with_tags)"  # Correct, but only a Minexa text_with_tags column holds it: needs custom parsing

# ---------------------------------------------------------------------------------------------------------------
# 1. Normalization
# ---------------------------------------------------------------------------------------------------------------

_KEEP_BETWEEN_DIGITS = ".,:/-"
_PLACEHOLDER = {ch: chr(0xE000 + i) for i, ch in enumerate(_KEEP_BETWEEN_DIGITS)}
_RESTORE = str.maketrans({v: k for k, v in _PLACEHOLDER.items()})
_PROTECT_RE = re.compile(r"(?<=\d)[.,:/-](?=\d)")


class _PunctTable(dict):
    """str.translate table, filled lazily: punctuation (P*) and symbols (S*) -> space, everything else kept."""
    def __missing__(self, cp: int):
        value = " " if unicodedata.category(chr(cp))[0] in "PS" and not 0xE000 <= cp < 0xE000 + 16 else cp
        self[cp] = value
        return value


_PUNCT_TABLE = _PunctTable()
_NUMBER_FULL_RE = re.compile(r"^[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$|^[-+]?\.\d+$")
_NUMBER_FIND_RE = re.compile(r"(?<![\d.,])(?:(?<=\s)-|^-)?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?![\d])")
_URL_START_RE = re.compile(r"^(?:[a-z][a-z0-9+.-]*://|//|/|\./|\.\./)")
_URL_EXT_RE = re.compile(r"\.[a-z0-9]{2,5}(?:[/?#]|$)")
_ORDINAL_RE = re.compile(r"(\d)(?:st|nd|rd|th)\b")
_DATE_FIND_RES = (
    re.compile(r"\d{4}[-/.]\d{1,2}(?:[-/.]\d{1,2})?"),
    re.compile(r"\d{1,2}[-/.]\d{1,2}[-/.]\d{4}"),
    re.compile(r"(?:\d{1,2}(?:st|nd|rd|th)?\s+)?[a-z]{3,9}\.?\s+(?:\d{1,2}(?:st|nd|rd|th)?,?\s+)?\d{4}"),
)
_DATE_DAY_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%d.%m.%Y",
                     "%B %d, %Y", "%b %d, %Y", "%B %d %Y", "%b %d %Y", "%d %B %Y", "%d %b %Y", "%d %B, %Y",
                     "%b. %d, %Y", "%d %b. %Y")
_DATE_MONTH_FORMATS = ("%Y-%m", "%Y/%m", "%B %Y", "%b %Y", "%B, %Y", "%m/%Y", "%b. %Y")


_ESCAPES = {"n": " ", "r": " ", "t": " ", '"': '"', "'": "'", "/": "/", "\\": "\\"}
_ESCAPE_RE = re.compile(r"\\(u[0-9a-fA-F]{4}|[nrt\"'/\\])")


def decode_value(value: Any) -> str:
    """A value as the page displays it: HTML entities (&amp; &#233; &nbsp;) and escape sequences (\\n \\t \\" \\u00e9)
    turned into the characters they stand for. Leftover encoding is not a change of the data."""
    text = str(value)
    for _ in range(2):  # double-encoded values (&amp;amp;)
        decoded = _ESCAPE_RE.sub(lambda m: chr(int(m.group(1)[1:], 16)) if m.group(1)[0] == "u"
                                 else _ESCAPES[m.group(1)], html_lib.unescape(text))
        if decoded == text:
            break
        text = decoded
    return text


def _base(value: Any) -> str:
    return unicodedata.normalize("NFKC", str(value)).casefold()


@lru_cache(maxsize=500_000, typed=True)
def norm_text(value: Any) -> str:
    """NFKC + casefold, punctuation/symbols -> space (except . , : / - between two digits), collapse whitespace."""
    s = _PROTECT_RE.sub(lambda m: _PLACEHOLDER[m.group(0)], _base(value))
    return " ".join(s.translate(_PUNCT_TABLE).translate(_RESTORE).split())


def _number(text: str) -> float | None:
    """Whole atom is a number once currency signs, %, and spaces are removed."""
    s = "".join(ch for ch in text if unicodedata.category(ch) != "Sc" and ch not in "%  ")
    if not _NUMBER_FULL_RE.match(s):
        return None
    return round(float(s.replace(",", "")), 9)


def numbers_in(text: str) -> set[float]:
    return {round(float(m.group(0).replace(",", "")), 9) for m in _NUMBER_FIND_RE.finditer(text)}


@lru_cache(maxsize=200_000)
def _parse_date(text: str) -> frozenset:
    s = _ORDINAL_RE.sub(r"\1", " ".join(text.split())).strip(" .,")
    out = set()
    for fmt in _DATE_DAY_FORMATS:
        try:
            d = datetime.strptime(s, fmt)
            out.add((d.year, d.month, d.day))
        except ValueError:
            pass
    for fmt in _DATE_MONTH_FORMATS:
        try:
            d = datetime.strptime(s, fmt)
            out.add((d.year, d.month, None))
        except ValueError:
            pass
    return frozenset(out)


def dates_in(text: str) -> set:
    found = set(_parse_date(text))
    for pattern in _DATE_FIND_RES:
        for m in pattern.finditer(text):
            found |= _parse_date(m.group(0))
    return found


def _url(raw: str, page_url: str) -> str | None:
    """URL-looking atom (absolute, root/dot-relative, or a relative path like 'a/b/c.html') -> resolved URL."""
    s = raw.strip()
    low = s.casefold()
    if not s or any(ch.isspace() for ch in s):
        return None
    if not (_URL_START_RE.match(low) or ("/" in low and not low.startswith("/") and _URL_EXT_RE.search(low))):
        return None
    return _base(urljoin(page_url, s)).rstrip("/")


class Atom:
    """One atomic value, normalized. kind is inferred from the value itself: url, num, date or text."""
    __slots__ = ("raw", "text", "kind", "url", "num", "dates", "_nums", "_dates_in")

    def __init__(self, raw: Any, page_url: str):
        self.raw = str(raw)
        decoded = decode_value(self.raw)
        base = _base(decoded).strip()
        self.text = norm_text(decoded)
        self.url = _url(decoded, page_url)
        self.num = None if self.url else _number(base)
        self.dates = frozenset() if self.url or self.num is not None else _parse_date(base)
        self.kind = "url" if self.url else "num" if self.num is not None else "date" if self.dates else "text"
        self._nums: set | None = None
        self._dates_in: set | None = None

    def numbers(self) -> set[float]:
        if self._nums is None:
            self._nums = numbers_in(_base(self.raw))
        return self._nums

    def all_dates(self) -> set:
        if self._dates_in is None:
            self._dates_in = dates_in(_base(self.raw))
        return self._dates_in


# ---------------------------------------------------------------------------------------------------------------
# 2. Flattening (shape and object keys ignored; empty strings and nulls dropped)
# ---------------------------------------------------------------------------------------------------------------

def flatten(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, Mapping):
        return [leaf for v in value.values() for leaf in flatten(v)]
    if isinstance(value, (list, tuple)):
        return [leaf for v in value for leaf in flatten(v)]
    if isinstance(value, str) and not value.strip():
        return []
    return [value]


def atoms(value: Any, page_url: str) -> list[Atom]:
    return [a for a in (Atom(v, page_url) for v in flatten(value)) if a.text or a.url]


# ---------------------------------------------------------------------------------------------------------------
# 3. Field score: the returned values must be the expected values (F1 over values)
# ---------------------------------------------------------------------------------------------------------------

def _value_key_uncached(raw: Any, page_url: str) -> str | None:
    """value_key without filling its cache (or norm_text's): for one-off long texts such as joined tag spans."""
    text = decode_value(raw)
    url = _url(text, page_url)
    if url:
        return "url " + url
    return norm_text.__wrapped__(text) or None


@lru_cache(maxsize=500_000, typed=True)
def value_key(raw: Any, page_url: str) -> str | None:
    """One value as compared: HTML entities and escapes decoded, NFKC + casefold, punctuation and whitespace
    normalized (norm_text). URLs compare as resolved URLs. Nothing else: dates and numbers are NOT reinterpreted, so
    "2010-05" != "May 2010" and "1500" != "1,500" != "$1,500.00". None when nothing is left."""
    text = decode_value(raw)
    url = _url(text, page_url)
    if url:
        return "url " + url
    return norm_text(text) or None


def values_of(value: Any, page_url: str) -> list[str]:
    """Every value inside, shape ignored (string, list, objects: their values; sub-key names ignored)."""
    return [k for k in (value_key(v, page_url) for v in flatten(value)) if k]


def match_score(expected: list[str], returned: list[str]) -> float:
    """F1 over values: 2 x matched / (expected + returned). Order ignored, duplicates count. Missing AND extra values
    lower it, so returning more than asked never pays. Both empty = 1, one side empty = 0.
    Same text, packaged differently: when the values differ but all of one side, joined in order, equals all of the
    other side joined (e.g. a srcset as one string vs the same 3 entries as a list), the score is 1. Values are already
    normalized (punctuation -> space), so the separator does not matter; the order and the whole text must match."""
    if not expected:
        return 1.0 if not returned else 0.0
    if not returned:
        return 0.0
    if expected == returned:
        return 1.0
    if len(expected) == 1 and len(returned) == 1:  # one value each, and they differ
        return 0.0
    common =sum((Counter(expected) & Counter(returned)).values())
    score = 2 * common / (len(expected) + len(returned))
    if score < 1 and len(expected) != len(returned) and " ".join(expected) == " ".join(returned):
        return 1.0
    return score


_KEY_RE = re.compile(r"[^a-z0-9]+")


def _lookup(record: Mapping, column: str) -> tuple[bool, Any]:
    if column in record:
        return True, record[column]
    wanted = _KEY_RE.sub("", column.lower())
    for key, value in record.items():
        if _KEY_RE.sub("", str(key).lower()) == wanted:
            return True, value
    return False, None


def returned_records(data: Any, kind: str) -> list[Mapping]:
    if isinstance(data, Mapping):
        rows = data.get("items") if isinstance(data.get("items"), list) else [data]
    elif isinstance(data, list):
        rows = data
    else:
        rows = []
    rows = [r for r in rows if isinstance(r, Mapping)]
    return rows[:1] if kind == "detail" else rows


# ---------------------------------------------------------------------------------------------------------------
# 5. Hallucination: page index (all text nodes + attribute values)
# ---------------------------------------------------------------------------------------------------------------

_TAG = "\x00"  # marks a boundary between two text nodes of the page


def _glued(haystack: str, start: int, end: int, needle: str) -> bool:
    """The match continues a word or number: "15" in "150" or in "15.99", "Inter" in "International"."""
    def joined(a: str, b: str, c: str | None) -> bool:
        return (a.isalnum() and b.isalnum()) or (a.isdigit() and b in ".," and c is not None and c.isdigit())
    before = haystack[start - 1] if start > 0 else ""
    before2 = haystack[start - 2] if start > 1 else None
    after = haystack[end] if end < len(haystack) else ""
    after2 = haystack[end + 1] if end + 1 < len(haystack) else None
    return bool((before and (joined(before, needle[0], None) or (before.isdigit() is False and before in ".,"
                                                                  and before2 is not None and before2.isdigit()
                                                                  and needle[0].isdigit())))
                or (after and joined(needle[-1], after, after2)))


def _bounded_find(haystack: str, needle: str) -> bool:
    start = haystack.find(needle)
    while start != -1:
        if not _glued(haystack, start, start + len(needle), needle):
            return True
        start = haystack.find(needle, start + 1)
    return False


def _bounded_regex(haystack: str, pattern: "re.Pattern", needle: str) -> bool:
    return any(not _glued(haystack, m.start(), m.end(), needle) for m in pattern.finditer(haystack))


_LINK_RE = re.compile(r"(?:[a-z][a-z0-9+.-]*:|/|www\.)\S*%[0-9a-f]{2}", re.I)  # a link with a %XX escape


class PageIndex:
    def __init__(self, page_html: str, page_url: str):
        tree = services.parse_html(page_html)
        texts = [" ".join(" ".join(tree.itertext()).split())]
        urls: set[str] = set()
        for element in tree.iter():
            for value in getattr(element, "attrib", {}).values():
                texts.append(value)
                url = _url(value, page_url)
                if url:
                    urls.add(url)
        base = _base(" \n ".join(texts))
        self.text = " " + norm_text.__wrapped__(base) + " "  # not cached: a whole page, used once
        self.numbers = numbers_in(base)
        self.dates = dates_in(base)
        self.urls = urls
        self._cache: dict[str, bool] = {}
        # Verbatim sources, case-sensitive and un-normalized. Only what the page itself renders identically is
        # forgiven: whitespace runs (collapsed), entities (decoded by the parser) and text split across tags (the
        # page's text nodes + tails are joined both with a space and with nothing).
        pieces = [re.sub(r"\s+", " ", p) for p in tree.itertext()]
        comments = [c.text or "" for c in tree.iter(etree.Comment)]
        attrs = [v for element in tree.iter() for v in getattr(element, "attrib", {}).values()]
        self.raw_text = _TAG.join(p for p in pieces if p)          # page text, text-node boundaries marked
        self._raw_flat = self.raw_text.replace(_TAG, "").replace(" ", "")
        self.raw_exact = ["\n".join(" ".join(v.split()) for v in attrs),
                          "\n".join(" ".join(c.split()) for c in comments)]
        self._raw_cache: dict[str, bool] = {}

    def verbatim(self, value: str) -> bool:
        """True when value appears in the page exactly as written (not inside a longer word or number), as is or once
        its HTML entities and escape sequences are decoded."""
        decoded = decode_value(value)
        if self._verbatim(value) or (decoded != str(value) and self._verbatim(decoded)):
            return True
        # A link percent-encoded by the service (tel:0117%20463%200288, ti%C3%ABsto, %5B0%5D) is the same link as
        # its decoded form on the page (tel:0117 463 0288): forgiven like HTML entities. Links only, not text.
        unquoted = unquote(decoded)
        return unquoted != decoded and bool(_LINK_RE.match(decoded.strip())) and self._verbatim(unquoted)

    def _verbatim(self, value: str) -> bool:
        value = " ".join(str(value).split())
        if not value:
            return True
        if value not in self._raw_cache:
            # Quick reject: a regex match below implies the value, spaces removed, is in the page text with spaces
            # and boundary marks removed. Most values fail or pass the exact-attribute check without the regex.
            if value.replace(" ", "") not in self._raw_flat:
                self._raw_cache[value] = any(_bounded_find(source, value) for source in self.raw_exact)
                return self._raw_cache[value]
            # Quick accept: the value as is, inside one text node (no boundary to cross).
            if _bounded_find(self.raw_text, value):
                self._raw_cache[value] = True
                return True
            # In the text, the value may cross text-node boundaries (<b>£</b>15.99): any number of boundary marks
            # is allowed between two characters, and a space in the value also matches a boundary.
            # Built so no two quantifiers can match the same characters ("\0*[ \0]+\0*" around a space backtracks
            # exponentially on code blocks with many spaces and tags): \0* between two characters of
            # a word, [ \0]+ alone for a space. Same matches as before.
            words = [f"{_TAG}*".join(re.escape(ch) for ch in word) for word in value.split(" ")]
            pattern = re.compile(f"[ {_TAG}]+".join(words))
            self._raw_cache[value] = (_bounded_regex(self.raw_text, pattern, value)
                                      or any(_bounded_find(source, value) for source in self.raw_exact))
        return self._raw_cache[value]

    def in_attribute_only(self, value: str) -> bool:
        """True when value is an attribute value of the page (href, title, ...) and not in its text."""
        value = " ".join(decode_value(value).split())
        return (bool(value) and _bounded_find(self.raw_exact[0], value)
                and not _bounded_find(self.raw_text, value))

    def contains(self, atom: Atom) -> bool:
        if atom.url and atom.url in self.urls:
            return True
        if atom.num is not None and atom.num in self.numbers:
            return True
        if atom.dates and atom.dates & self.dates:
            return True
        if not atom.text:
            return False
        if atom.text not in self._cache:
            self._cache[atom.text] = f" {atom.text} " in self.text
        return self._cache[atom.text]


# ---------------------------------------------------------------------------------------------------------------
# Column matching (every service): pick, per expected key, the returned column whose values match it best
# ---------------------------------------------------------------------------------------------------------------

_MINEXA_META_KEYS = {"value", "tag", "attribute", "type"}
_GENERIC_VALUES = {"n a", "na", "yes", "no", "none", "true", "false", "null", "unknown", "nan"}
TAG_SPAN = 12  # a value split across inline tags may span up to this many consecutive text_with_tags nodes


def _name_similarity(key: str, column: str) -> float:
    """Share of name words in common (price_total vs price_unit = 1/3). Only breaks ties."""
    a = set(re.findall(r"[a-z]+", key.lower()))
    b = set(re.findall(r"[a-z]+", column.lower()))
    return len(a & b) / len(a | b) if a | b else 0.0


def is_tagged(value: Any) -> bool:
    """A Minexa text_with_tags column: a list of {"value", "tag", "attribute", "type"} items, one per page node. Getting
    a field out of it needs custom parsing, unlike a text / attribute / object / list column."""
    return (isinstance(value, list) and bool(value)
            and all(isinstance(i, Mapping) and "value" in i and "tag" in i and set(i) <= _MINEXA_META_KEYS
                    for i in value))


def minexa_value(value: Any) -> Any:
    """Minexa text_with_tags items are {"value": ..., "tag": ..., "attribute": ..., "type": ...}: only "value" is data."""
    if isinstance(value, Mapping):
        if "value" in value and set(value) <= _MINEXA_META_KEYS:
            return minexa_value(value["value"])
        return {k: minexa_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [minexa_value(v) for v in value]
    return value


def raw_rows(data: Any) -> list[Mapping]:
    """The returned records of any service: {"items": [...]} (lists, Minexa), one object (detail) or a list."""
    if isinstance(data, Mapping):
        rows = data.get("items") if isinstance(data.get("items"), list) else [data]
    elif isinstance(data, list):
        rows = data
    else:
        rows = []
    return [r for r in rows if isinstance(r, Mapping)]


def tag_values(items: list, page_url: str, wanted: frozenset[str] | None = None) -> frozenset[str]:
    """The values a text_with_tags column holds: each node, plus consecutive nodes joined (with and without a space,
    up to TAG_SPAN nodes): a sentence split across inline tags is still one value.
    wanted: the expected value keys that may be looked up (tag_recall only asks about expected values); only those are
    kept. A column holding a whole section yields millions of joined spans, so keeping them all (and caching them in
    value_key/norm_text) took gigabytes. Joined spans skip the value_key cache for the same reason."""
    texts = [str(i.get("value")) for i in items if isinstance(i, Mapping) and i.get("value") not in (None, "")]
    out: set[str] = set()
    if wanted is None:
        for start in range(len(texts)):
            for end in range(start + 1, min(len(texts), start + TAG_SPAN) + 1):
                for joined in (" ".join(texts[start:end]), "".join(texts[start:end])):
                    key = value_key(joined, page_url) if end == start + 1 else _value_key_uncached(joined, page_url)
                    if key:
                        out.add(key)
                    if end == start + 1:
                        break  # one node: both joins are the same text
        return frozenset(out)

    # Filtered: a joined span is normalized (slow) only when it can equal a wanted key. Its letters and digits are
    # the concatenation of its nodes' letters and digits (norm_text works per character), so the span is extended
    # node by node and dropped as soon as that is no prefix of a wanted key. Exceptions are computed exactly: a node
    # ending in a possibly split entity/escape, a node starting with a combining character (NFKC joins across), and
    # URL keys (a "".join of nodes without whitespace may form a URL).
    text_sigs = {_sig(k) for k in wanted if not k.startswith("url ")}
    prefixes = {s[:n] for s in text_sigs for n in range(len(s) + 1)}
    want_urls = any(k.startswith("url ") for k in wanted)
    node_sigs, joins_left, joins_right, no_space = [], [], [], []
    for t in texts:
        key = value_key(t, page_url)
        if key and key in wanted:
            out.add(key)
        decoded = decode_value(t)
        node_sigs.append(_sig(norm_text(decoded)))
        joins_left.append(not _SPLIT_END_RE.search(t))
        joins_right.append(not decoded or not (unicodedata.combining(decoded[0])
                                               or unicodedata.category(decoded[0]).startswith("M")
                                               or 0x1160 <= ord(decoded[0]) <= 0x11FF))
        no_space.append(not any(ch.isspace() for ch in decoded))
    for start in range(len(texts)):
        sig, exact, url_ok = node_sigs[start], False, want_urls and no_space[start]
        for end in range(start + 2, min(len(texts), start + TAG_SPAN) + 1):
            last = end - 1
            exact = exact or not (joins_left[last - 1] and joins_right[last])
            sig += node_sigs[last]
            url_ok = url_ok and no_space[last]
            text_ok = exact or sig in prefixes
            if not (text_ok or url_ok):
                break
            joins = []
            if exact or sig in text_sigs:
                joins = [" ".join(texts[start:end]), "".join(texts[start:end])]
            elif url_ok:
                joins = ["".join(texts[start:end])]
            for joined in joins:
                key = _value_key_uncached(joined, page_url)
                if key and key in wanted:
                    out.add(key)
    return frozenset(out)


_SPLIT_END_RE = re.compile(r"&[#\w]*;?$|\\$")  # a node ending in an entity or escape that the next node may continue


def _sig(text: str) -> str:
    """The letters and digits of a text, in order: what a span's norm_text keeps besides spaces and punctuation."""
    return "".join(ch for ch in text if ch.isalnum())


def expected_keys(expected_rows: Iterable[Any], page_url: str) -> frozenset[str]:
    """Every value key of these expected rows (all keys, shape ignored): the wanted set of tag_values."""
    return frozenset(k for row in expected_rows for k in values_of(row, page_url))


def tagged_rows(data: Any, page_url: str, wanted: frozenset[str] | None = None) -> list[dict[str, frozenset[str]]]:
    """Per returned row: {text_with_tags column: the (wanted) values it holds}."""
    return [{k: tag_values(v, page_url, wanted) for k, v in row.items() if is_tagged(v)} for row in raw_rows(data)]


def normal_rows(data: Any, page_url: str, columns: Iterable[str]) -> list[dict[str, frozenset[str]]]:
    """Per returned row: {normal (not text_with_tags) column among columns: its value keys}. For home columns."""
    wanted = set(columns)
    return [{k: frozenset(values_of(minexa_value(v), page_url)) for k, v in row.items()
             if k in wanted and not is_tagged(v)} for row in raw_rows(data)]


def tag_recall(expected: list[str], held: frozenset[str] | None) -> float | None:
    """Share of the expected values a text_with_tags column holds (extra nodes are not penalized: the column holds a
    whole section). None when nothing is expected or there is no such column."""
    if not expected or held is None:
        return None
    return sum(1 for e in expected if e in held) / len(expected)


def compose(row: Mapping, spec: Mapping[str, str]) -> list[dict]:
    """A list-of-objects value built from one column per subfield, item i of each column -> object i."""
    values = {sub: minexa_value(row.get(col)) for sub, col in spec.items()}
    n = max([len(v) for v in values.values() if isinstance(v, list)] + [1])
    out = []
    for i in range(n):
        obj = {sub: (v[i] if i < len(v) else "") if isinstance(v, list) else (v if i == 0 else "")
               for sub, v in values.items()}
        if any(flatten(obj)):
            out.append(obj)
    return out


def _mapped_value(row: Mapping, target: Any) -> tuple[bool, Any]:
    if isinstance(target, Mapping):
        return True, compose(row, target)
    if target and target in row:
        return True, minexa_value(row[target])
    return False, None


def _best(scores: dict[str, float], key: str, floor: float = 0.0) -> tuple[str | None, float]:
    """Highest mean score, ties to the closer name. Only a score above floor (default 0) counts."""
    top, rank = None, None
    for column, score in scores.items():
        r = (score, _name_similarity(key, column))
        if score > floor and (rank is None or r > rank):
            top, rank = column, r
    return top, (rank[0] if rank else 0.0)


def column_map(samples: Sequence[tuple[Any, Any, str, int]], columns: Sequence[str], kind: str,
               pick_columns: bool = False) -> tuple[dict[str, Any], dict[str, dict], list[str], dict[str, str]]:
    """Pair every expected key with the returned column that holds it best, for one service on one site.

    samples: (case.expected, returned data, page_url, container text length), one per scored page and successful run.
    1. Rows are aligned first (detail: the single record; list: Hungarian matching on how many expected values each
       returned row holds).
    2. Per key, the normal column (text / attribute / object / list) with the highest mean match score over all aligned
       pages and runs wins; ties go to the closer name. Two keys may share a column.
    3. A list-of-objects key may instead be built from one column per subfield (item i of each column = object i),
       each subfield getting its own best column; used when that scores higher.
    4. No column above 0: the column with the key's own name is kept if there is one (a wrong value stays Wrong).
    5. Minexa: per key, the text_with_tags column holding the most expected values (mean share over the pages where the
       key is not empty) is kept apart for score_run.
    A column that is text_with_tags on any row is never a normal column: pairing would see it as empty (its values are
    left out above) while scoring would read its values. pick_columns (Minexa, which returns every column and lets the
    client request the useful ones): a column is paired only if it scores above pairing nothing (the key's own empty
    rows), and rule 4 does not apply. LLM services are asked for each key by name and keep rule 4.
    Returns ({key: column | {subfield: column} | None}, {key: details}, [], {key: text_with_tags column})."""
    prepared = []  # (expected row, {column: values}, {tagged column: held values}, raw row, page_url)
    candidates: list[str] = []
    tagged_anywhere: set[str] = set()
    for expected, data, page_url, _ in samples:
        rows = raw_rows(data)[: 1 if kind == "detail" else None]
        exp_rows = [expected] if kind == "detail" else list(expected or [])
        wanted = expected_keys(exp_rows, page_url)
        rows_info = []
        for row in rows:
            strict = {k: values_of(minexa_value(v), page_url) for k, v in row.items() if not is_tagged(v)}
            tags = {k: tag_values(v, page_url, wanted) for k, v in row.items() if is_tagged(v)}
            tagged_anywhere.update(tags)
            candidates += [k for k in strict if k not in candidates]
            rows_info.append((strict, tags, row))
        if not exp_rows or not rows_info:
            continue
        if kind == "detail":
            prepared.append((exp_rows[0], *rows_info[0], page_url))
            continue
        exp_vals = [{k: values_of(e.get(k), page_url) for k in columns} for e in exp_rows]
        sim = np.zeros((len(exp_rows), len(rows_info)))
        for j, (strict, _, _) in enumerate(rows_info):
            held = Counter(v for vals in strict.values() for v in vals)
            for i, ev in enumerate(exp_vals):
                sim[i, j] = sum(sum(1 for v in vals if v in held) / len(vals) for vals in ev.values() if vals)
        for i, j in zip(*linear_sum_assignment(sim, maximize=True)):
            if sim[i, j] > 0:
                prepared.append((exp_rows[i], *rows_info[j], page_url))

    mapping: dict[str, Any] = {}
    details: dict[str, dict] = {}
    tag_map: dict[str, str] = {}
    n = len(prepared) or 1
    tag_cols = list(dict.fromkeys(c for _, _, tags, _, _ in prepared for c in tags))
    candidates = [c for c in candidates if c not in tagged_anywhere]
    for key in columns:
        exp_vals = [values_of(exp.get(key), url) for exp, _, _, _, url in prepared]
        scores = {c: sum(match_score(ev, item[1].get(c, [])) for ev, item in zip(exp_vals, prepared)) / n
                  for c in candidates}
        # Pairing nothing: the key's empty rows score 1, the others 0.
        floor = sum(match_score(ev, []) for ev in exp_vals) / n if pick_columns else 0.0
        column, best = _best(scores, key, floor)
        target: Any = column
        info: dict[str, Any] = {"via": "column", "score": round(best, 4)}
        if pick_columns:
            info["none_score"] = round(floor, 4)
            if column is None:
                best = floor
        subs = list(dict.fromkeys(k for exp, *_ in prepared if isinstance(exp.get(key), list)
                                  for o in exp.get(key) if isinstance(o, Mapping) for k in o))
        if subs:
            spec = {}
            for sub in subs:
                sub_exp = [values_of([o.get(sub, "") for o in (exp.get(key) or []) if isinstance(o, Mapping)], url)
                           for exp, _, _, _, url in prepared]
                pages = max(1, sum(1 for se in sub_exp if se))
                sub_scores = {c: sum(match_score(se, item[1].get(c, [])) for se, item in zip(sub_exp, prepared)
                                     if se) / pages for c in candidates}
                sub_col, _ = _best(sub_scores, sub)
                if sub_col:
                    spec[sub] = sub_col
            if spec:
                split = sum(match_score(ev, values_of(compose(item[3], spec), item[4]))
                            for ev, item in zip(exp_vals, prepared)) / n
                if split > best:
                    target, info = spec, {"via": "split", "score": round(split, 4)}
        if target is None and not pick_columns:
            same = next((c for c in candidates if _KEY_RE.sub("", c.lower()) == _KEY_RE.sub("", key.lower())), None)
            if same:
                target, info = same, {"via": "same name", "score": round(scores.get(same, 0.0), 4)}
        mapping[key], details[key] = target, info
        if tag_cols:  # Minexa: the text_with_tags column for this key
            rec = {}
            for c in tag_cols:
                vals = [tag_recall(ev, item[2].get(c)) for ev, item in zip(exp_vals, prepared) if ev]
                rec[c] = sum(v or 0.0 for v in vals) / len(vals) if vals else 0.0
            tag_col, tag_score = _best(rec, key)
            if tag_col:
                tag_map[key] = tag_col
                info["text_with_tags"], info["text_with_tags_score"] = tag_col, round(tag_score, 4)
            # Home columns: the normal columns holding (whole) values of this key on more than half of the samples
            # where it has a value. score_run counts a value found only there as Correct without custom parsing.
            with_value = [(set(ev), item[1]) for ev, item in zip(exp_vals, prepared) if ev]
            hold = Counter(c for ev, strict in with_value for c in candidates if ev & set(strict.get(c, ())))
            home = [c for c, k in hold.items() if 2 * k > len(with_value)]
            if home:
                info["home_columns"] = home
    return mapping, details, [], tag_map


def requested_columns(mapping: Mapping[str, Any], tag_map: Mapping[str, str]) -> list[str]:
    """The Minexa columns a client would request for these keys: every paired column, every subfield column of a split
    key, and every text_with_tags column used for Needs custom parsing."""
    out: list[str] = []
    for key, target in mapping.items():
        out += list(target.values()) if isinstance(target, Mapping) else [target] if target else []
        if tag_map.get(key):
            out.append(tag_map[key])
    return list(dict.fromkeys(out))


def apply_column_map(data: Any, mapping: Mapping[str, Any]) -> Any:
    """Rename the returned columns to the expected keys (and build split list-of-objects keys). Unpaired columns and
    text_with_tags columns are dropped."""
    out = []
    for row in raw_rows(data):
        record = {}
        for key, target in mapping.items():
            present, value = _mapped_value(row, target)
            if present:
                record[key] = value
        out.append(record)
    return {"items": out}


def describe_target(target: Any) -> str:
    if isinstance(target, Mapping):
        return ", ".join(f"{sub} ← `{col}`" for sub, col in target.items())
    return f"`{target}`" if target else "—"


# ---------------------------------------------------------------------------------------------------------------
# 3 + 4. Scoring one run
# ---------------------------------------------------------------------------------------------------------------

MISATTRIBUTED, HALLUCINATED, INCOMPLETE = "misattributed", "hallucinated", "incomplete"
FRAGMENT_WORDS = 3  # a value of at least this many words found inside the other side's text = the same text, cut differently


def _same_text(expected: list[str], returned: list[str]) -> bool:
    """Labelling only (the score is unchanged): True when the returned values are the expected text cut differently,
    i.e. some value of FRAGMENT_WORDS+ words of one side is inside the other side's text (a fragment of the title, a
    paragraph returned as sentences, two values joined). Then a 0% field is the right field, Incomplete, not
    Misattributed."""
    exp_text, ret_text = f" {' '.join(expected)} ", f" {' '.join(returned)} "
    return (any(len(v.split()) >= FRAGMENT_WORDS and f" {v} " in exp_text for v in returned)
            or any(len(v.split()) >= FRAGMENT_WORDS and f" {v} " in ret_text for v in expected))


class FieldScore:
    """One scored field (score_run "fields"). A slotted object instead of a dict: a full run scores millions of
    fields, and as dicts they took over a gigabyte. Read like a dict: f["result"], f.get("wrong_type")."""
    __slots__ = ("record", "returned_record", "field", "expected", "returned", "result", "score", "wrong_type",
                 "swapped_with", "from_row", "tagged_column", "home_columns")

    def __init__(self, record: int, returned_record: int | None, field: str, expected: Any, returned: Any,
                 result: str, score: float, tagged_column: str | None):
        self.record, self.returned_record, self.field = record, returned_record, field
        self.expected, self.returned, self.result, self.score = expected, returned, result, score
        self.tagged_column = tagged_column
        self.wrong_type = self.swapped_with = self.from_row = self.home_columns = None

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def __setitem__(self, key: str, value: Any) -> None:
        setattr(self, key, value)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


def _generic(value_key_: str) -> bool:
    """A value too common to prove where a field is ("n a", "yes", "1"): never enough on its own for home columns."""
    return len(value_key_) <= 2 or value_key_ in _GENERIC_VALUES


def score_run(case: Any, data: Any, errored: bool, page: PageIndex | None,
              tagged: Sequence[Mapping[str, frozenset]] | None = None,
              tag_map: Mapping[str, str] | None = None,
              normal: Sequence[Mapping[str, frozenset]] | None = None,
              home: Mapping[str, Sequence[str]] | None = None) -> dict[str, Any]:
    """Per-field scores, counts, row matching and hallucination counts for one run.

    Field score = match_score(expected values, returned values), 0 to 1 (F1, shape ignored, values compared as
    value_key). Correct = 1, Missing = expected non-empty and nothing returned, Wrong = anything else. Minexa: when the
    normal column scores below 1, the key's text_with_tags column (tag_map) is scored too, as the share of expected
    values it holds; the higher score wins, and when it is the text_with_tags one the field counts in Needs tag
    parsing (Correct at 1)."""
    columns, page_url = list(case.columns), case.original_url
    exp_rows = [] if case.unscored else ([case.expected] if case.kind == "detail" else list(case.expected))
    exp_vals = [{c: values_of(r.get(c), page_url) for c in columns} for r in exp_rows]
    returned = [] if errored else returned_records(data, case.kind)
    ret_raw = [{c: _lookup(r, c)[1] for c in columns} for r in returned]
    ret_vals = [{c: values_of(v, page_url) for c, v in raw.items()} for raw in ret_raw]
    tagged = list(tagged or [])[:len(returned)]
    tagged += [{}] * (len(returned) - len(tagged))
    normal = list(normal or [])[:len(returned)]
    normal += [{}] * (len(returned) - len(normal))
    if case.kind == "list":  # blank returned rows (every column empty) are not rows
        kept = [k for k, vals in enumerate(ret_vals) if any(vals.values())]
        ret_raw, ret_vals, tagged = [ret_raw[k] for k in kept], [ret_vals[k] for k in kept], [tagged[k] for k in kept]
        normal = [normal[k] for k in kept]

    hall_total = hall_bad = 0
    hall_examples: list[str] = []
    if page is not None:
        for raw in ret_raw:
            for value in raw.values():
                for atom in atoms(value, page_url):
                    hall_total += 1
                    if not page.verbatim(atom.raw):  # hallucinated = not on the page exactly as written
                        hall_bad += 1
                        if len(hall_examples) < 10:
                            hall_examples.append(atom.raw[:160])

    scores = [[{c: match_score(ev[c], rv[c]) for c in columns} for rv in ret_vals] for ev in exp_vals]
    sim = np.zeros((len(exp_vals), len(ret_vals)))
    for i, per_exp in enumerate(scores):
        for j, row in enumerate(per_exp):
            sim[i, j] = sum(row.values()) / max(1, len(columns))
    pairs: dict[int, int] = {}
    if sim.size:
        for i, j in zip(*linear_sum_assignment(sim, maximize=True)):
            if sim[i, j] > 0:
                pairs[int(i)] = int(j)
    if case.kind == "detail" and exp_rows and ret_vals and 0 not in pairs:
        pairs[0] = 0  # a detail page has one record: always compare it

    fields = []
    for i, ev in enumerate(exp_vals):
        j = pairs.get(i)
        for column in columns:
            expected, got = ev[column], (ret_vals[j][column] if j is not None else [])
            score = scores[i][j][column] if j is not None else (1.0 if not expected else 0.0)
            tag_column = None
            if expected and score < 1 and j is not None and tag_map and tag_map.get(column):
                recall = tag_recall(expected, tagged[j].get(tag_map[column]))
                if recall is not None and recall > score:
                    score, tag_column = recall, tag_map[column]
            home_cols = None
            if score == 1 and tag_column and home and home.get(column):
                # Every expected value is a whole value of the key's home columns (the normal columns that hold this
                # key on most pages of the site) on this row: no custom parsing, only the benchmark paired another
                # column. Generic values ("n a", "yes", "1") prove nothing and keep the field in text_with_tags.
                held = frozenset().union(*(normal[j].get(c, frozenset()) for c in home[column]))
                if all(v in held and not _generic(v) for v in expected):
                    home_cols = [c for c in home[column] if set(expected) & normal[j].get(c, frozenset())]
                    tag_column = None
            if score == 1:
                result = TAGGED if tag_column else CORRECT
            elif expected and not got and not tag_column:
                result = MISSING
            else:
                result = WRONG
            entry = FieldScore(record=i, returned_record=j, field=column, expected=exp_rows[i].get(column),
                               returned=ret_raw[j][column] if j is not None else None, result=result,
                               score=round(score, 4), tagged_column=tag_column)
            entry["home_columns"] = home_cols
            if result == WRONG:
                if tag_column:
                    entry["wrong_type"] = INCOMPLETE
                elif page is not None:
                    on_page = all(page.verbatim(a.raw) for a in atoms(entry["returned"], page_url))
                    if not on_page:
                        entry["wrong_type"] = HALLUCINATED
                    elif score > 0 or _same_text(expected, got):
                        entry["wrong_type"] = INCOMPLETE
                    else:
                        entry["wrong_type"] = MISATTRIBUTED
                        entry["swapped_with"] = next((o for o in columns if o != column and ev[o]
                                                      and match_score(ev[o], got) == 1), None)
                        entry["from_row"] = next((k for k, other in enumerate(exp_vals) if k != i and other[column]
                                                  and match_score(other[column], got) == 1), None)
            fields.append(entry)
    ev_filled = {(i, c): bool(ev[c]) for i, ev in enumerate(exp_vals) for c in columns}
    counts = Counter(f["result"] for f in fields)
    wrong_types = Counter(f["wrong_type"] for f in fields if f["wrong_type"])
    # Fields with an expected value (non-empty), and empty fields where something was returned.
    filled = [f for f in fields if ev_filled[f["record"], f["field"]]]
    return {"fields": fields, "correct": counts[CORRECT] + counts[TAGGED], "wrong": counts[WRONG],
            "ne_fields": len(filled), "ne_correct": sum(1 for f in filled if f["result"] in (CORRECT, TAGGED)),
            "ne_strict": sum(1 for f in filled if f["result"] == CORRECT),
            "empty_fields": len(fields) - len(filled),
            "empty_filled": sum(1 for f in fields if f["result"] == WRONG and not ev_filled[f["record"], f["field"]]),
            "missing": counts[MISSING],
            # Needs custom parsing: Correct only via text_with_tags. A Wrong field partly in text_with_tags is not
            # counted: its data is not all there.
            "tagged": sum(1 for f in fields if f["result"] == TAGGED),
            "home": sum(1 for f in fields if f["home_columns"]),
            "score_sum": sum(f["score"] for f in fields),
            "misattributed": wrong_types[MISATTRIBUTED], "wrong_hallucinated": wrong_types[HALLUCINATED],
            "incomplete": wrong_types[INCOMPLETE],
            "swapped": sum(1 for f in fields if f["swapped_with"]),
            "other_row": sum(1 for f in fields if f["from_row"] is not None),
            "expected_fields": len(fields), "rows_expected": len(exp_rows), "rows_returned": len(ret_vals),
            "rows_matched": len(pairs), "hall_total": hall_total, "hall_bad": hall_bad,
            "hall_examples": hall_examples,
            # Consistency compares the values returned for each field, whatever their shape (consistency_value).
            "answers": {(f["record"], f["field"]): ("<error>" if errored else consistency_value(f["returned"]))
                        for f in fields}}


def consistency_value(value: Any) -> tuple[str, ...]:
    """What Consistency compares for one field of one run: the values inside, whatever the shape.
    - strings and numbers -> one value (true / false for booleans), HTML entities and escapes decoded, outer
      whitespace trimmed, otherwise exact (case, punctuation, 1500 vs 1500.0 all count);
    - lists -> their items' values, in list order;
    - objects -> all their values sorted, in the object's place (sub-key names and key order ignored);
    - empty values ("", whitespace, null, [], {}) are dropped; nothing left = empty ().
    So "1500" = 1500 = ["1500"] and {"price": "1500", "beds": "2"} = {"beds": "2", "cost": "1500"}, but ["a", "b"] !=
    ["b", "a"], ["a", "a"] != ["a"] and "1500" != empty."""
    if value is None:
        return ()
    if isinstance(value, Mapping):
        return tuple(sorted(v for item in value.values() for v in consistency_value(item)))
    if isinstance(value, (list, tuple)):
        return tuple(v for item in value for v in consistency_value(item))
    text = ("true" if value else "false") if isinstance(value, bool) else str(value)
    text = decode_value(text).strip()
    return (text,) if text else ()


def _stability(scores: Sequence[dict], runs: Sequence[Any]) -> tuple[float | None, int, int]:
    """Run-to-run stability over the successful runs (errored runs are counted in Failed runs, not here).
    Per field slot (detail: field; list: expected row x field) the answer is consistency_value(returned value): the
    values inside, shape ignored, order and characters kept. Same code for every service, Minexa included.
    Returns (run-to-run agreement = mean share of runs giving the most common answer, unstable slots = slots with
    more than one distinct answer, slots). Needs at least 2 successful runs."""
    ok = [s for s, r in zip(scores, runs) if r.error is None]
    if len(ok) < 2 or not ok[0]["answers"]:
        return None, 0, 0
    agreement, unstable = [], 0
    for slot in ok[0]["answers"]:
        answers = Counter(s["answers"].get(slot) for s in ok)
        agreement.append(answers.most_common(1)[0][1] / len(ok))
        unstable += len(answers) > 1
    return statistics.fmean(agreement), unstable, len(agreement)


def summarize(case: Any, runs: Sequence[Any], scores: Sequence[dict], setup_min: float) -> dict[str, Any]:
    ok = [r for r in runs if r.error is None]
    costs = [r.cost for r in ok if r.cost is not None]
    training = [r.training_s for r in runs if r.training_s is not None]
    depths = [r.container_depth for r in runs if r.container_depth is not None]
    elapsed = [r.minexa_elapsed_s for r in ok if r.minexa_elapsed_s is not None]
    n = len(scores) or 1

    def mean_time(name: str) -> float | None:
        """Over all runs, failed ones too: their time is part of the group's time. None = no measured time."""
        times = [getattr(r, name) for r in runs if getattr(r, name) is not None]
        return statistics.fmean(times) if times else None

    summary = {
        "kind": case.kind, "unscored": case.unscored, "runs": len(runs),
        "failed": sum(1 for r in runs if r.error is not None),
        "ms": mean_time("ms"), "ms_scored": mean_time("ms_scored"), "ms_clean": mean_time("ms_clean"),
        "cost": statistics.fmean(costs) if costs else None,
        "credits": statistics.fmean(r.credits for r in ok) if ok else None,
        "cost_nocache": statistics.fmean(r.cost_nocache if r.cost_nocache is not None else (r.cost or 0.0)
                                         for r in ok) if ok else None,
        "training": statistics.fmean(training) if training else None, "setup": setup_min,
        "minexa_elapsed": statistics.fmean(elapsed) if elapsed else None,
        "tokens_in": statistics.fmean(tins) if (tins := [r.tokens_in for r in ok if r.tokens_in]) else None,
        "tokens_out": statistics.fmean(touts) if (touts := [r.tokens_out for r in ok if r.tokens_in]) else None,
        "minexa_plan": next((r.minexa_plan for r in ok if r.minexa_plan), None),
        "depth": max(depths) if depths else None,
        "container_used": next((r.container_used for r in runs if r.container_used), None),
        "hall_total": sum(s["hall_total"] for s in scores), "hall_bad": sum(s["hall_bad"] for s in scores),
        # page-runs that returned values / that returned at least one hallucinated value (Pages with hallucination)
        "hall_runs": sum(1 for s in scores if s["hall_total"]), "hall_hit_runs": sum(1 for s in scores if s["hall_bad"]),
        "replayed": sum(1 for r in runs if r.replayed),
    }
    if case.unscored:
        summary.update(correct=None, wrong=None, missing=None, tagged=None, score_sum=None, match=None,
                       ne_fields=None, ne_correct=None, ne_strict=None, empty_fields=None, empty_filled=None,
                       expected_fields=None, accuracy=None,
                       misattributed=None, incomplete=None, wrong_hallucinated=None, swapped=None, other_row=None,
                       agreement=None, unstable=None, slots=None, rows_expected=None, rows_matched=None, rows_returned=None)
        return summary
    exp_fields = scores[0]["expected_fields"] if scores else 0
    summary.update(
        correct=sum(s["correct"] for s in scores) / n, wrong=sum(s["wrong"] for s in scores) / n,
        missing=sum(s["missing"] for s in scores) / n, tagged=sum(s["tagged"] for s in scores) / n,
        **{k: sum(s[k] for s in scores) / n
           for k in ("ne_fields", "ne_correct", "ne_strict", "empty_fields", "empty_filled")},
        score_sum=sum(s["score_sum"] for s in scores) / n,
        match=statistics.fmean(s["score_sum"] / s["expected_fields"] for s in scores) if exp_fields else None,
        expected_fields=exp_fields,
        misattributed=sum(s["misattributed"] for s in scores) / n,
        incomplete=sum(s["incomplete"] for s in scores) / n,
        wrong_hallucinated=sum(s["wrong_hallucinated"] for s in scores) / n,
        swapped=sum(s["swapped"] for s in scores) / n, other_row=sum(s["other_row"] for s in scores) / n,
        accuracy=statistics.fmean(s["correct"] / s["expected_fields"] for s in scores) if exp_fields else None,
        **dict(zip(("agreement", "unstable", "slots"), _stability(scores, runs))),
        rows_expected=sum(s["rows_expected"] for s in scores), rows_matched=sum(s["rows_matched"] for s in scores),
        rows_returned=sum(s["rows_returned"] for s in scores))
    return summary


# ---------------------------------------------------------------------------------------------------------------
# Aggregation and rendering
# ---------------------------------------------------------------------------------------------------------------

def _ratio(num: float | None, den: float | None) -> float | None:
    return None if num is None or not den else num / den


def _consistency(unstable: float | None, slots: float | None) -> float | None:
    """Share of fields (key x test URL) that returned the exact same value on every successful run."""
    share = _ratio(unstable, slots)
    return None if share is None else 1 - share


def per_service(summaries: Mapping[tuple, dict], service: str, kind: str) -> dict[str, Any] | None:
    rows = [(cid, s) for (name, cid, _), s in summaries.items() if name == service and s["kind"] == kind]
    if not rows:
        return None
    scored = [s for _, s in rows if not s["unscored"]]

    def total(key: str, items=scored) -> float | None:
        values = [s[key] for s in items if s.get(key) is not None]
        return sum(values) if values else None

    def mean(key: str, items) -> float | None:
        values = [s[key] for s in items if s.get(key) is not None]
        return statistics.fmean(values) if values else None

    def site_average(key: str) -> float | None:
        """Mean over sites of each site's share of non-empty fields: every site counts the same."""
        sites_: dict[str, list[dict]] = {}
        for cid, s in rows:
            if not s["unscored"] and s.get("ne_fields"):
                sites_.setdefault(cid, []).append(s)
        shares = [sum(s[key] for s in v) / sum(s["ne_fields"] for s in v) for v in sites_.values()]
        return statistics.fmean(shares) if shares else None

    all_rows = [s for _, s in rows]
    per_site_training = {}
    for cid, s in rows:
        if s["training"] is not None:
            per_site_training.setdefault(cid, []).append(s["training"])
    depths = [s["depth"] for s in all_rows if s["depth"] is not None]
    return {
        "accuracy": _ratio(total("correct"), total("expected_fields")),
        **{k: total(k) for k in ("ne_fields", "ne_correct", "ne_strict", "empty_fields", "empty_filled")},
        "ne_site": site_average("ne_correct"), "ne_strict_site": site_average("ne_strict"),
        "match": _ratio(total("score_sum"), total("expected_fields")),
        "correct": total("correct"), "wrong": total("wrong"), "missing": total("missing"), "tagged": total("tagged"),
        "misattributed": total("misattributed"), "wrong_hallucinated": total("wrong_hallucinated"),
        "incomplete": total("incomplete"),
        "swapped": total("swapped"), "other_row": total("other_row"),
        "hallucination": _ratio(total("hall_bad", all_rows), total("hall_total", all_rows)),
        "pages_hallucinated": _ratio(total("hall_hit_runs", all_rows), total("hall_runs", all_rows)),
        "consistency": _consistency(total("unstable"), total("slots")),
        "row_recall": _ratio(total("rows_matched"), total("rows_expected")) if kind == "list" else None,
        "row_precision": _ratio(total("rows_matched"), total("rows_returned")) if kind == "list" else None,
        "expected_fields": total("expected_fields"),
        "failed": total("failed", all_rows), "runs": total("runs", all_rows),
        "depth_avg": statistics.fmean(depths) if depths else None, "depth_max": max(depths) if depths else None,
        "ms": mean("ms", all_rows), "ms_scored": mean("ms_scored", all_rows),
        "ms_clean": mean("ms_clean", all_rows), "minexa_elapsed": mean("minexa_elapsed", all_rows),
        "cost": mean("cost", all_rows), "credits": mean("credits", all_rows),
        "cost_nocache": mean("cost_nocache", all_rows),
        "tokens_in": mean("tokens_in", all_rows), "tokens_out": mean("tokens_out", all_rows),
        "training": statistics.fmean(statistics.fmean(v) for v in per_site_training.values())
        if per_site_training else None,
        "setup": mean("setup", all_rows),
    }


def url_metrics(s: Mapping[str, Any]) -> dict[str, Any]:
    return {**s, "hallucination": _ratio(s["hall_bad"], s["hall_total"]),
            "pages_hallucinated": _ratio(s.get("hall_hit_runs"), s.get("hall_runs")),
            "row_recall": _ratio(s["rows_matched"], s["rows_expected"]) if s["kind"] == "list" else None,
            "row_precision": _ratio(s["rows_matched"], s["rows_returned"]) if s["kind"] == "list" else None,
            "consistency": _consistency(s.get("unstable"), s.get("slots")),
            "depth_avg": s["depth"], "depth_max": s["depth"]}


def _pct(v: Any) -> str:
    return "—" if v is None else f"{v * 100:.1f}%"


def _num(v: Any, digits: int = 0) -> str:
    if v is None:
        return "—"
    return f"{v:,.{digits}f}"


TIME_PAGES = 10_000
TIME_LABEL = f"Time for 10k pages ({PARALLEL_RUNS} in parallel)"


def _duration(seconds: float | None) -> str:
    """Seconds as minutes under an hour, else hours."""
    if seconds is None:
        return "—"
    return f"{seconds / 60:,.0f} min" if seconds < 3600 else f"{seconds / 3600:,.1f} h"


def _count(v: Any) -> str:
    """A per-run count: whole numbers as is, averages over runs with one decimal."""
    return "—" if v is None else (f"{v:.0f}" if abs(v - round(v)) < 1e-9 else f"{v:.1f}")


def _rate(m: Mapping[str, Any], key: str) -> str:
    """A share of the expected fields, with its per-run count: "2.3% (4.6)"."""
    share = _ratio(m.get(key), m.get("expected_fields"))
    return "—" if share is None else f"{_pct(share)} ({_count(m[key])})"


def _share(m: Mapping[str, Any], key: str, of: str) -> str:
    share = _ratio(m.get(key), m.get(of))
    return "—" if share is None else f"{_pct(share)} ({_count(m[key])})"


METRICS = [
    ("Non-empty fields per run", lambda m: _count(m.get("ne_fields"))),
    ("Strict accuracy (non-empty)", lambda m: _share(m, "ne_strict", "ne_fields")),
    ("Accuracy with custom parsing (non-empty)", lambda m: _share(m, "ne_correct", "ne_fields")),
    ("Strict accuracy, site average (non-empty)", lambda m: _pct(m.get("ne_strict_site"))),
    ("Accuracy with custom parsing, site average (non-empty)", lambda m: _pct(m.get("ne_site"))),
    ("Empty fields wrongly filled", lambda m: _share(m, "empty_filled", "empty_fields")),
    ("Expected fields per run", lambda m: _count(m["expected_fields"])),
    ("Accuracy (all fields, with custom parsing)", lambda m: "—" if m["accuracy"] is None else f"{_pct(m['accuracy'])} ({_count(m['correct'])})"),
    ("Match score", lambda m: _pct(m["match"])),
    ("Omission rate", lambda m: _rate(m, "missing")),
    ("Incomplete rate", lambda m: _rate(m, "incomplete")),
    ("Misattribution rate", lambda m: _rate(m, "misattributed")),
    ("Needs custom parsing", lambda m: _rate(m, "tagged")),
    ("Values not found verbatim", lambda m: _pct(m["hallucination"])),
    ("Pages with a value not found verbatim", lambda m: _pct(m["pages_hallucinated"])),
    ("Consistency", lambda m: _pct(m["consistency"])),
    ("Row recall", lambda m: _pct(m["row_recall"])),
    ("Row precision", lambda m: _pct(m["row_precision"])),
    ("Failed runs", lambda m: "—" if m["runs"] is None else f"{m['failed']:.0f}/{m['runs']:.0f}"),
    ("ms per URL", lambda m: _num(m["ms"])),
    ("ms per URL (scored calls)", lambda m: _num(m["ms_scored"])),
    ("ms per URL (no failures or retries)", lambda m: _num(m["ms_clean"])),
    (TIME_LABEL, lambda m: _duration(None if m["ms"] is None else m["ms"] * TIME_PAGES / 1000)),
    ("LLM tokens per URL (input / output)", lambda m: "—" if m.get("tokens_in") is None
     else f"{_num(m['tokens_in'])} / {_num(m['tokens_out'])}"),
    *[(f"Cost for {sc['label']} (Minexa {MINEXA_PLANS[sc['plan']]['label']} Plan)",
       (lambda m, sc=sc: _scenario_cost(m, sc))) for sc in COST_SCENARIOS],
    ("Training per site (s, one-time)", lambda m: _num(m["training"], 1)),
]


def _metrics_for(kind: str) -> list:
    return [m for m in METRICS if kind == "list" or m[0] not in ("Row recall", "Row precision")]


def service_label(contender: str) -> str:
    return contender.split("/")[0]


def model_label(contender: str) -> str:
    parts = contender.split("/")
    return "/".join(parts[1:]) if len(parts) > 1 else "—"


def _header(name: str, summaries: Mapping[tuple, dict]) -> str:
    return name


def _service_header(contender: str) -> str:
    model = model_label(contender)
    return service_label(contender) if model == "—" else f"{service_label(contender)} ({model})"


def build_tables(summaries: Mapping[tuple, dict], services_: Sequence[str], cases: Sequence[Any]):
    """Per service: one table per page kind, one row per service, one column per metric.
    Per service and URL: one row per service and URL."""
    tables = []
    for kind in ("detail", "list"):
        metrics = _metrics_for(kind)
        rows = []
        for service in services_:
            m = per_service(summaries, service, kind)
            if m is not None:
                rows.append([service_label(service), model_label(service)]
                            + [("—" if name == "Needs custom parsing" and service != "minexa-only" else f(m))
                               for name, f in metrics])
        if rows:
            tables.append((f"Per service: {kind} pages", ["Service", "Model"] + [_header(n, summaries)
                                                                                 for n, _ in metrics], rows))
    url_rows = []
    for case in cases:
        metrics = _metrics_for("list")
        for service in services_:
            s = summaries.get((service, case.id, case.variant))
            if s is None:
                continue
            m = url_metrics(s)
            cells = [("—" if name == "Needs custom parsing" and service != "minexa-only" else f(m))
                     for name, f in metrics]
            if s["unscored"]:
                cells[0] = "unscored"
            url_rows.append([service_label(service), model_label(service), case.kind,
                             f"{case.id}/{case.variant}"] + cells)
    if url_rows:
        tables.append(("Per service and URL", ["Service", "Model", "Type", "URL"]
                       + [_header(n, summaries) for n, _ in _metrics_for("list")], url_rows))
    return tables


def markdown_table(headers: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    return "\n".join(lines + ["| " + " | ".join(cell.replace("|", "\\|") for cell in row) + " |" for row in rows])


NOTE = ("Every service is scored on exactly the fields the LLMs are asked for: the meaningful fields of the training pages. Fields found only while writing the expected records of the test pages are not scored. "
        "The main scores use non-empty fields (the page has a value); Strict accuracy counts Minexa fields found only in text_with_tags as wrong, Accuracy with custom parsing counts them as correct (the two are the same for LLMs). Site average = every site counts the same. Empty fields wrongly filled = expected empty, something returned. "
        "Each expected field (one key of one row, per test URL and run) gets a score from 0 to 100%: the F1 of its "
        "values, 2 x matched / (expected + returned). Values are compared one by one, shape ignored, after decoding "
        "entities and normalizing case, punctuation and whitespace (the same text packaged differently counts too: a "
        "list whose values, joined in order, equal one returned string, or the reverse); dates and numbers are NOT reinterpreted "
        "(2010-05 != May 2010, 1500 != 1,500). Missing and extra values both lower the score. Correct = 100%, "
        "Missing = nothing returned, Wrong = anything else. Accuracy = Correct / expected fields; Match score = mean "
        "field score; Omission rate = Missing / expected fields. "
        "Minexa only: when the key's normal column scores below 100%, the key's text_with_tags column is scored too, "
        "as the share of expected values it holds (a node, or consecutive nodes joined); the higher score is kept. "
        "Needs custom parsing = fields Correct that way / expected fields: the data is there, but only in a column you have "
        "to parse yourself. A Wrong field partly in text_with_tags is not counted (its data is not all there). A field "
        "whose expected values are all whole values of the key's home columns on that row (the normal columns that hold "
        "this key on more than half of the site's pages) is plain Correct, not custom parsing: you map those columns, no "
        "parsing; a value inside a longer text, or a generic value (N/A, yes, no, 1-2 characters), does not count. "
        "Every service's columns are paired with the expected keys using the same basic method, but some rules are "
        "different for Minexa (see Column matching). List rows are aligned with Hungarian matching. Rates are shares of the expected fields, with "
        "the count per run (averaged over runs) in parentheses. Training per site = the one-time time to build the "
        "site's Minexa scraper, as saved in sites.json (minexa_build_s; build_sites.py measures it from the first "
        "/scrapernew/ call to the scraper id), averaged over sites; "
        "LLMs need none (0); it is paid once per site, not per page, and is not included in Time for N pages. Both approaches also need manual setup, such as defining the fields to extract; it is not measured and not shown (the summary file's setup values are fixed, not measured, and not used in any result). Cost for N pages = the Minexa plan's "
        "monthly price (+ pay-as-you-go credit blocks if needed; the crawl uses 1 credit per page plus 100 credits "
        "once for creating the scraper) + N x the LLM tokens of one page, priced with no prompt caching (a crawl sends a new page each "
        "time). claude-haiku-5-5 bills a whole request at 5x its price (long-context surcharge) once the request is "
        "over 100k input tokens; Claude counts about 1.5x more tokens than OpenAI for the same HTML, so MAX_CHUNK_TOKENS "
        "(counted with OpenAI's tokenizer) must be 60,000 or less for haiku's chunks to stay under that line. "
        "LLM tokens per URL = mean input / output tokens the model was billed for one page (all chunks; input "
        "includes the prompt and the page HTML, output includes any reasoning tokens); Minexa uses no tokens (—). "
        "ms per URL = the measured start-to-finish time of a group (one service, site and run) / its URLs, PARALLEL_RUNS "
        "URLs at a time, one group at a time for every service. It includes failed URLs, retries and the waits between "
        "them; LLM times also include downloading and preparing the pages and saving answers and download records to "
        "disk (Minexa's don't include saving its answers), and chunks that run in parallel are not added "
        "together. For Minexa, ms per URL is a second call for only the matched columns, made after all the groups. "
        "ms per URL (scored calls) is the time of the calls whose answers are scored, which ran in the same mixed "
        "order for every service. For Minexa that is the top_500 call for every column, which a client does not need, "
        "so its main speed is ms per URL. ms per URL (no failures or retries) covers only the groups without any, so its pages can differ between services. "
        "Time for 10k pages = 10,000 x ms per URL. "
        "Incomplete rate = Wrong fields scoring above 0% (part of the values right) / expected fields. Misattribution "
        "rate = Wrong fields scoring 0% whose returned value is real page data (right page, wrong field) / expected "
        "fields. "
        "Values not found verbatim = returned values not on the page exactly as written (case-sensitive; any change counts: made "
        "up, reformatted, shortened or joined; only whitespace runs, HTML entities, text split across tags and percent-encoding in links (tel:0117%20463 = "
        "tel:0117 463) are forgiven). "
        "Pages with a value not found verbatim = share of page runs (test URL x run) with at least one such value, out of "
        "the page runs that returned values; counted per run, so it does not grow with the number of runs. "
        "Consistency = share of fields (key x test URL) that returned the same values on every successful run: the "
        "shape is ignored (\"1500\" = 1500 = [\"1500\"]; an object's sub-key names and key order are ignored), but "
        "the values, their order and their characters must match (needs 2+ runs). "
        "Container depth = levels walked up from container_xpath (0 = found as is). "
        "Every LLM gets the same prompt and the same input; only the way JSON is enforced differs, because each API "
        "offers a different mechanism: OpenAI uses JSON mode (json_object), Gemini uses JSON output "
        "(response_mime_type application/json), and Claude, whose API has no JSON mode, is forced to answer through "
        "one tool call whose input is the JSON. All LLMs run with their most deterministic settings: temperature 0 "
        "for OpenAI (no reasoning) and Gemini; Claude's API no longer accepts temperature or top_k, so Claude runs at "
        "its default sampling, without thinking.")


def _scenario_cost(m: Mapping[str, Any], scenario: Mapping[str, Any]) -> str:
    """Total cost of crawling scenario["pages"] pages: the Minexa plan (monthly price + any extra credit blocks) plus
    the LLM tokens of every page, priced without prompt caching (a crawl sends a new page each time)."""
    llm = m.get("cost_nocache") if m.get("cost_nocache") is not None else m.get("cost")
    if llm is None and not m.get("credits"):
        return "—"
    pages = scenario["pages"]
    total = (llm or 0.0) * pages + minexa_url_cost(pages, scenario["plan"], m.get("credits") or 0.0) * pages
    return f"${total:,.2f}"


def _pricing_label(contender: str) -> str:
    if contender == "minexa-only":
        return "Minexa plans (" + ", ".join(f"{sc['label']}: {MINEXA_PLANS[sc['plan']]['label']}"
                                            for sc in COST_SCENARIOS) + ")"
    parts = contender.split("/")
    return f"{parts[1]}/{parts[2]}" if len(parts) == 3 and parts[2] in PRICES.get(parts[1], {}) else contender


def error_breakdown(summaries: Mapping[tuple, dict], services_: Sequence[str]) -> list[str]:
    out: list[str] = []
    for kind in ("detail", "list"):
        rows = []
        for service in services_:
            m = per_service(summaries, service, kind)
            if m is None or not m["expected_fields"]:
                continue
            n = m["expected_fields"]
            pct = lambda key: f"{100 * (m[key] or 0) / n:.1f}%"
            rows.append([service_label(service), model_label(service), pct("correct"), pct("tagged"),
                         pct("incomplete"),
                         pct("misattributed"),
                         pct("swapped"), pct("other_row") if kind == "list" else "—", pct("wrong_hallucinated"),
                         pct("missing")])
        if rows:
            out += [f"### {kind} pages", "", markdown_table(
                ["Service", "Model", "Correct", "…via text_with_tags", "Incomplete", "Misattributed", "…swapped",
                 "…other row",
                 "Hallucinated",
                 "Missing"], rows), ""]
    return out


def column_breakdown(score_map: Mapping[tuple, list[dict]], services_: Sequence[str], cases: Sequence[Any]
                     ) -> list[str]:
    """Per site: for every expected column, the share of expected fields that are Correct / Wrong / Missing for each
    service (over all URLs and runs of that site)."""
    out: list[str] = []
    for site in dict.fromkeys(c.id for c in cases if not c.unscored):
        columns = next(c.columns for c in cases if c.id == site)
        counts: dict[tuple[str, str], Counter] = {}
        for (service, case_id, _), scores in score_map.items():
            if case_id != site:
                continue
            for score in scores:
                for f in score["fields"]:
                    counts.setdefault((service, f["field"]), Counter())[f["result"]] += 1
        present = [s for s in services_ if any((s, c) in counts for c in columns)]
        if not present:
            continue
        rows = []
        for column in columns:
            cells = []
            for service in present:
                c = counts.get((service, column), Counter())
                n = sum(c.values())
                cells.append("—" if not n else
                             f"{100 * (c[CORRECT] + c[TAGGED]) / n:.0f} / {100 * c[WRONG] / n:.0f} / "
                             f"{100 * c[MISSING] / n:.0f}")
            rows.append([column] + cells)
        out += [f"### {site}", "", markdown_table(["Column"] + present, rows), ""]
    return out


def render_results(summaries, services_, cases, runs, failures, depth_log, column_maps, replay_note,
                   score_map=None) -> str:
    out = ["# Scraping services comparison", "",
           f"{runs} run(s) per service and URL. {replay_note}", "",
           "Cost based on: " + ", ".join(sorted({_pricing_label(s) for s in services_})) + ".", "", NOTE, ""]
    for title, headers, rows in build_tables(summaries, services_, cases):
        out += [f"## {title}", "", markdown_table(headers, rows), ""]
    breakdown = error_breakdown(summaries, services_)
    if breakdown:
        out += ["## How fields fail (share of expected fields)", "",
                "Every expected field is exactly one of: Correct (*via text_with_tags* = Minexa, only a "
                "text_with_tags column has it: needs custom parsing), Incomplete (Wrong, the right field partly extracted: "
                "some expected values returned, others not), Misattributed (Wrong, the returned value is real page "
                "data but none of this field's values: the right page, the wrong field), Hallucinated (Wrong, and the returned value is not on "
                "the page exactly as written) or Missing. The five add up to 100%. Of the misattributed fields: *swapped* = "
                "the value of another column of the same record; *other row* = (list pages) this column's value of "
                "another item.", ""] + breakdown
    if score_map:
        out += ["## Per column: Correct % / Wrong % / Missing %", "",
                "Share of the expected fields of each column (all URLs and runs of the site). Always counted from the "
                "expected records: Missing = expected non-empty and nothing returned, plus every field of an errored "
                "run or of an expected row with no matching returned row.", ""]
        out += column_breakdown(score_map, services_, cases)
    if depth_log:
        out += ["## Container depth per page", "",
                "Levels walked up from `container_xpath` (0 = found as is) and the XPath actually used. "
                "Pages that climb close to `/html/body` make the container services full-page runs.", "",
                markdown_table(["Services", "URL", "container_xpath", "Depth", "XPath used"],
                               [[svc, url, f"`{conf}`", str(depth), f"`{used}`"]
                                for (svc, url, conf), (depth, used) in sorted(depth_log.items())]), ""]
    if column_maps:
        out += ["## Column matching", "",
                "For every service, each expected key is paired with the normal column (text / attribute / object / "
                "list) that has the highest mean match score over all scored pages and runs of the site; ties go to "
                "the closer name. Every key picks its own column, so two keys may share one. A list-of-objects key "
                "may instead be built from one column per subfield, item i of each column being object i "
                "(`sub ← column`). A key with no column above 0 keeps the column of the same name if there is one, "
                "else it is Missing. Minexa returns every column and the client requests the useful ones, so for "
                "Minexa a column is paired only if it scores above pairing nothing (the key's empty rows count as "
                "right), and the same-name rule does not apply. text_with_tags columns are never normal columns. Minexa: each key also gets the text_with_tags column holding the most of its "
                "values (`tags: column`), used when the normal column is not 100%.", ""]
        for site in dict.fromkeys(site for _, site in column_maps):
            services_here = [svc for svc in services_ if (svc, site) in column_maps]
            first = column_maps[(services_here[0], site)]
            out += [f"### {site}", ""]

            def cell(svc: str, key: str) -> str:
                mapping, details, _, tag_map = column_maps[(svc, site)]
                text = f"{describe_target(mapping.get(key))} ({100 * details[key]['score']:.0f}%)"
                if key in tag_map:
                    text += f"; tags: `{tag_map[key]}` ({100 * details[key]['text_with_tags_score']:.0f}%)"
                return text

            out += [markdown_table(["Expected key"] + services_here,
                                   [[key] + [cell(svc, key) for svc in services_here] for key in first[0]]), ""]
    out += ["## URLs", "", *[f"- `{c.id}/{c.variant}` ({c.kind}): {c.original_url} (snapshot {c.url})" for c in cases],
            ""]
    if failures:
        out += ["## Failed runs (every field Missing)", "", *[f"- {f}" for f in failures], ""]
    return "\n".join(out)


def print_results(summaries, services_, cases) -> None:
    console.print(NOTE)
    for title, headers, rows in build_tables(summaries, services_, cases):
        table = Table(title=title)
        for i, column in enumerate(headers):
            first_right = 4 if "URL" in headers else 2
            table.add_column(column, justify="left" if i < first_right else "right")
        for row in rows:
            table.add_row(*row)
        console.print(table)


def _why(f: Mapping[str, Any]) -> str:
    if f.get("home_columns"):
        return f"whole values in normal column(s) {', '.join(f['home_columns'])} (not the paired column)"
    if f.get("tagged_column"):
        if f.get("result") == TAGGED:
            return f"only in text_with_tags column {f['tagged_column']} (needs custom parsing)"
        return f"partly in text_with_tags column {f['tagged_column']}"
    if not f.get("wrong_type"):
        return ""
    details = []
    if f.get("swapped_with"):
        details.append(f"value of {f['swapped_with']}")
    if f.get("from_row") is not None:
        details.append(f"value of row {f['from_row']}")
    return f["wrong_type"] + (f" ({', '.join(details)})" if details else "")


def value_to_cell(value: Any) -> str:
    if value is None:
        return "—"
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(text.split())
    return (text[:300] + "…") if len(text) > 300 else text


def write_comparison(path, result_map, cases, score_map) -> None:
    """render_comparison written to path one run at a time: as one string it took hundreds of megabytes."""
    with open(path, "w", encoding="utf-8") as out:
        for chunk in iter_comparison(result_map, cases, score_map):
            out.write(chunk)


def render_comparison(result_map, cases, score_map) -> str:
    return "".join(iter_comparison(result_map, cases, score_map))


def iter_comparison(result_map, cases, score_map):
    """The comparison report in chunks (one per run); "".join of them is the whole report."""
    by_key = {(c.id, c.variant): c for c in cases}
    parts = ["# Expected vs extracted", ""]
    pending: str | None = None  # chunks are "\n".join(parts) of one run; the last one is rstripped
    for (contender, case_id, variant), runs in result_map.items():
        case = by_key[(case_id, variant)]
        for index, (result, score) in enumerate(zip(runs, score_map[(contender, case_id, variant)]), start=1):
            parts += [f"## {contender} / {case_id}/{variant} / run {index}", "",
                      f"- URL: {case.original_url} (snapshot {case.url})", f"- type: {case.kind}",
                      f"- ms: {_num(result.ms)}" + (" (replayed)" if result.replayed else "")]
            if result.minexa_elapsed_s is not None:
                parts.append(f"- Minexa meta.elapsed_time_seconds: {result.minexa_elapsed_s:.2f}")
            if result.container_used is not None:
                parts.append(f"- container: depth {result.container_depth}, XPath used `{result.container_used}`")
            if result.training_s is not None:
                parts.append(f"- training: {result.training_s:,.1f} s")
            if result.error:
                parts.append(f"- error: {result.error}")
            if result.cost_parts:
                cp = result.cost_parts
                parts.append(f"- tokens: in={cp['input_tokens']} cached={cp['cached_input_tokens']} "
                             f"write={cp['cache_write_tokens']} out={cp['output_tokens']} "
                             f"think={cp['thinking_tokens']} long-context requests={cp['long_context_requests']}; "
                             f"cost ${cp['total_cost']:.6f}")
            if score["hall_total"]:
                parts.append(f"- hallucinated values (not on the page exactly as written): "
                             f"{score['hall_bad']}/{score['hall_total']}")
                for example in score["hall_examples"]:
                    parts.append(f"  - `{value_to_cell(example)}`")
            if not case.unscored:
                parts.append(f"- Correct {score['correct']} (of which via text_with_tags {score['tagged']}) / Wrong "
                             f"{score['wrong']} (incomplete "
                             f"{score['incomplete']}, misattributed {score['misattributed']}, hallucinated "
                             f"{score['wrong_hallucinated']}) / Missing "
                             f"{score['missing']} of {score['expected_fields']}")
                if case.kind == "list":
                    parts.append(f"- rows: {score['rows_matched']} matched, {score['rows_expected']} expected, "
                                 f"{score['rows_returned']} returned")
                parts += ["", markdown_table(
                    ["Row", "Returned row", "Field", "Expected", "Returned", "Score", "Result", "Why"],
                    [[str(f["record"]), "—" if f["returned_record"] is None else str(f["returned_record"]),
                      f["field"], value_to_cell(f["expected"]), value_to_cell(f["returned"]),
                      f"{100 * f['score']:.0f}%", f["result"], _why(f)]
                     for f in score["fields"]])]
            parts += ["", "### Extracted", "", "```json",
                      json.dumps(result.data, indent=2, ensure_ascii=False, default=str), "```", ""]
            if pending is not None:
                yield pending + "\n"
            pending, parts = "\n".join(parts), []
    if parts:
        pending = (pending + "\n" if pending is not None else "") + "\n".join(parts)
    yield (pending or "").rstrip() + "\n"
