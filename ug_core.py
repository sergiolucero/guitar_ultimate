#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Scrape the *first* (earliest) version of a band's top songs on Ultimate Guitar
and render them into a .docx songbook.

The public UG pages embed their data in a ``<div class="js-store" data-content="...">``
blob (HTML-escaped JSON).  Everything below reads that blob, so no brittle DOM
scraping and no API key is involved.

Public API
----------
``UltimateGuitar``
    :meth:`search_artists`, :meth:`resolve_artist`, :meth:`list_songs`,
    :meth:`fetch_tab`, :meth:`collect`.
``build_docx``
    Turn collected :class:`Tab` objects into .docx bytes.
``parse_markup``
    Convert UG tab markup (``[ch]Am[/ch]``, ``[tab]``, ``[Verse 1]``) into
    renderable lines.

CLI
---
    python ug_core.py "Nirvana" -n 10 -o nirvana.docx
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as _dt
import hashlib
import html as _html
import io
import json
import re
import sys
import time
import unicodedata
from pathlib import Path
from typing import Iterable, Sequence

from curl_cffi import requests

BASE = "https://www.ultimate-guitar.com"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# Tab types in the order we prefer them when several are available.
TYPE_PRIORITY = ("Chords", "Tabs", "Bass", "Ukulele", "Power", "Drums", "Other")
# Types that live behind a paywall / are official backings - never "first version".
_HIDDEN_TYPES = {"pro", "official", "tabpro", "chord pro"}

_CACHE_DIR = Path(__file__).resolve().parent / ".ugcache"


class UGError(RuntimeError):
    """Something went wrong while talking to Ultimate Guitar."""


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class Artist:
    name: str
    url: str
    tab_count: int = 0


@dataclasses.dataclass(frozen=True)
class TabRef:
    """One version of one song as listed by a search result."""

    artist: str
    song: str
    type: str
    version: int
    votes: int
    rating: float
    url: str
    tab_id: int

    @property
    def label(self) -> str:
        return f"{self.type} v{self.version}"


def match_type(ref_type: str, wanted: str) -> bool:
    """True when a UG tab type matches a coarse name ("Bass" ~ "Bass Tabs")."""
    a, b = (ref_type or "").strip().lower(), (wanted or "").strip().lower()
    if not a or not b:
        return False
    return a == b or a.startswith(b + " ") or b.startswith(a + " ")


@dataclasses.dataclass
class Song:
    name: str
    refs: list[TabRef]

    def public_refs(self) -> list[TabRef]:
        return [r for r in self.refs if r.type.lower() not in _HIDDEN_TYPES]

    def first_version(self, prefer: str | None = None) -> TabRef | None:
        """Lowest version number, breaking ties by most votes.

        ``prefer`` is a tab type name ("Chords", "Tabs", ...).  When it is
        ``None`` the module level :data:`TYPE_PRIORITY` order is used and the
        first type that has any version wins.
        """
        pool = self.public_refs()
        if not pool:
            return None
        if prefer:
            wanted = [r for r in pool if match_type(r.type, prefer)]
            pool = wanted or pool
        else:
            for t in TYPE_PRIORITY:
                wanted = [r for r in pool if match_type(r.type, t)]
                if wanted:
                    pool = wanted
                    break
        return sorted(pool, key=lambda r: (r.version, -r.votes, r.url))[0]


@dataclasses.dataclass
class Tab:
    """A fetched tab: its identity, raw UG markup and page metadata."""

    ref: TabRef
    content: str
    tuning: str = "Standard"
    tuning_notes: str = ""
    capo: int = 0
    key: str = ""
    difficulty: str = ""
    author: str = ""
    updated: int = 0

    @property
    def title(self) -> str:
        return self.ref.song

    @property
    def fetched_on(self) -> str:
        if not self.updated:
            return ""
        try:
            return _dt.datetime.fromtimestamp(self.updated).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            return ""


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def normalize(text: str) -> str:
    """Loose comparison key: case/accents/punctuation insensitive."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text.lower())
    return text.strip()


def _slug(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_")
    return text or "songbook"


def _fmt_votes(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def _fmt_rating(r: float) -> str:
    return f"{r:.2f}".rstrip("0").rstrip(".") if r else ""


_JS_STORE_RE = re.compile(
    r'<div class="js-store" data-content="(.*?)"></div>', re.S
)


class _DiskCache:
    """Tiny HTML cache so re-building a document does not re-hit UG."""

    def __init__(self, root: Path, ttl: float = 6 * 3600):
        self.root = root
        self.ttl = ttl

    def _paths(self, url: str) -> tuple[Path, Path]:
        key = hashlib.sha1(url.encode("utf-8")).hexdigest()[:20]
        return self.root / f"{key}.html", self.root / f"{key}.json"

    def get(self, url: str) -> str | None:
        html_path, meta_path = self._paths(url)
        try:
            meta = json.loads(meta_path.read_text("utf-8"))
            if meta.get("url") != url:
                return None
            if self.ttl and time.time() - meta.get("ts", 0) > self.ttl:
                return None
            return html_path.read_text("utf-8")
        except (OSError, ValueError):
            return None

    def put(self, url: str, text: str) -> None:
        html_path, meta_path = self._paths(url)
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            html_path.write_text(text, "utf-8")
            meta_path.write_text(
                json.dumps({"url": url, "ts": time.time()}), "utf-8"
            )
        except OSError:
            pass

    def clear(self) -> int:
        n = 0
        for p in self.root.glob("*.html"):
            try:
                p.unlink()
                n += 1
            except OSError:
                pass
        return n


# --------------------------------------------------------------------------
# Ultimate Guitar client
# --------------------------------------------------------------------------
class UltimateGuitar:
    """Thin, polite wrapper around the public UG pages."""

    def __init__(
        self,
        delay: float = 0.6,
        cache_ttl: float = 6 * 3600,
        cache_dir: Path | str | None = None,
        proxy: str | None = None,
    ) -> None:
        self.delay = delay
        self._last_request = 0.0
        self._session = requests.Session(
            impersonate="chrome",
            headers={
                "Accept-Language": "en-US,en;q=0.9",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        )
        if proxy:
            self._session.proxies = {"http": proxy, "https": proxy}
        self.cache = _DiskCache(Path(cache_dir or _CACHE_DIR), ttl=cache_ttl)

    # -- low level ---------------------------------------------------------
    def _sleep(self) -> None:
        wait = self.delay - (time.time() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.time()

    def _get_html(self, url: str, retries: int = 3) -> str:
        cached = self.cache.get(url)
        if cached is not None:
            return cached
        last_error = ""
        for attempt in range(retries):
            self._sleep()
            try:
                resp = self._session.get(url, timeout=30)
            except Exception as exc:  # network hiccup
                last_error = f"{type(exc).__name__}: {exc}"
                time.sleep(1.5 * (attempt + 1))
                continue
            if resp.status_code == 200:
                self.cache.put(url, resp.text)
                return resp.text
            last_error = f"HTTP {resp.status_code}"
            if resp.status_code not in (403, 429, 500, 502, 503, 504):
                break
            time.sleep(2.0 * (attempt + 1))
        raise UGError(f"Could not load {url} ({last_error})")

    def _page_data(self, url: str) -> dict:
        text = self._get_html(url)
        match = _JS_STORE_RE.search(text)
        if not match:
            raise UGError(
                "Ultimate Guitar returned a page without data (probably a "
                "challenge page). Retry in a moment."
            )
        try:
            payload = json.loads(_html.unescape(match.group(1)))
        except ValueError as exc:
            raise UGError(f"Could not decode page data: {exc}") from exc
        return payload.get("store", {}).get("page", {}).get("data", {}) or {}

    # -- search ------------------------------------------------------------
    def search_artists(self, query: str) -> list[Artist]:
        """Bands matching ``query``, most tabs first."""
        url = f"{BASE}/search.php?search_type=band&value={requests.utils.quote(query)}"
        data = self._page_data(url)
        artists = [
            Artist(
                name=row.get("artist_name") or "",
                url=BASE + (row.get("artist_url") or ""),
                tab_count=int(row.get("tabs_cnt") or 0),
            )
            for row in data.get("results") or []
            if row.get("artist_name")
        ]
        artists.sort(key=lambda a: -a.tab_count)
        return artists

    def resolve_artist(self, query: str) -> Artist:
        """Best guess for ``query``: exact name match, else the biggest artist."""
        artists = self.search_artists(query)
        if not artists:
            raise UGError(f"No artist found for {query!r} on Ultimate Guitar.")
        wanted = normalize(query)
        for artist in artists:
            if normalize(artist.name) == wanted:
                return artist
        return artists[0]

    def _search_song_page(self, query: str, page: int) -> dict:
        url = (
            f"{BASE}/search.php?search_type=title"
            f"&value={requests.utils.quote(query)}&page={page}"
        )
        return self._page_data(url)

    @staticmethod
    def _refs_from_results(results: Iterable[dict]) -> list[TabRef]:
        refs: list[TabRef] = []
        for row in results or []:
            tab_type = (row.get("type") or "").strip()
            url = row.get("tab_url") or ""
            if not tab_type or row.get("marketing_type") in ("official", "TabPro"):
                continue
            if tab_type.lower() in _HIDDEN_TYPES or "/pro/" in url:
                continue
            if not url.startswith("http"):
                continue
            refs.append(
                TabRef(
                    artist=(row.get("artist_name") or "").strip(),
                    song=(row.get("song_name") or "").strip(),
                    type=tab_type,
                    version=int(row.get("version") or 0),
                    votes=int(row.get("votes") or 0),
                    rating=float(row.get("rating") or 0.0),
                    url=url,
                    tab_id=int(row.get("tab_id") or 0),
                )
            )
        return refs

    def list_songs(
        self,
        artist: Artist | str,
        limit: int = 10,
        max_pages: int = 10,
        progress=None,
    ) -> list[Song]:
        """The artist's songs in UG relevance (= popularity) order.

        UG caps this search at 10 result pages, one song per page for well known
        artists, so ~10 songs is the practical maximum.
        """
        name = artist.name if isinstance(artist, Artist) else str(artist)
        wanted = normalize(name)
        songs: dict[str, Song] = {}
        empty_pages = 0
        for page in range(1, max_pages + 1):
            data = self._search_song_page(name, page)
            results = data.get("results") or []
            if not results:
                break
            found_new = False
            for ref in self._refs_from_results(results):
                if normalize(ref.artist) != wanted:
                    continue  # cover by another artist
                key = normalize(ref.song)
                song = songs.get(key)
                if song is None:
                    song = songs[key] = Song(name=ref.song, refs=[])
                if any(
                    r.url == ref.url and r.type == ref.type for r in song.refs
                ):
                    continue
                song.refs.append(ref)
                found_new = True
            if progress:
                progress(page, len(songs))
            empty_pages = 0 if found_new else empty_pages + 1
            if empty_pages >= 2:
                break
            total_pages = (data.get("pagination") or {}).get("total") or 1
            if page >= int(total_pages):
                break
        # dict insertion order == UG relevance order
        usable = [s for s in songs.values() if s.first_version() is not None]
        return usable[:limit]

    # -- tab pages ---------------------------------------------------------
    def fetch_tab(self, ref: TabRef) -> Tab:
        data = self._page_data(ref.url)
        tab_view = data.get("tab_view") or {}
        wiki = tab_view.get("wiki_tab") or {}
        content = wiki.get("content") or ""
        if not content.strip():
            raise UGError(f"No tab content for {ref.song} ({ref.label}).")
        meta = tab_view.get("meta") or {}
        tuning = meta.get("tuning") or {}
        info = data.get("tab") or {}
        difficulty = (
            meta.get("difficulty")
            or info.get("ug_difficulty")
            or info.get("difficulty")
            or ""
        )
        return Tab(
            ref=ref,
            content=content,
            tuning=(tuning.get("name") or "Standard"),
            tuning_notes=(tuning.get("value") or ""),
            capo=int(meta.get("capo") or 0),
            key=(meta.get("tonality") or info.get("tonality_name") or ""),
            difficulty=str(difficulty).strip(),
            author=(wiki.get("username") or ""),
            updated=int(wiki.get("date") or 0),
        )

    def collect(
        self,
        query: str,
        limit: int = 10,
        prefer: str | None = None,
        progress=None,
        artist: Artist | None = None,
    ) -> tuple[Artist, list[Tab]]:
        """Convenience: query -> (artist, first-version tabs)."""
        artist = artist or self.resolve_artist(query)
        songs = self.list_songs(artist, limit=limit)
        tabs: list[Tab] = []
        for index, song in enumerate(songs, start=1):
            ref = song.first_version(prefer)
            if ref is None:
                continue
            try:
                tabs.append(self.fetch_tab(ref))
            except UGError:
                continue
            if progress:
                progress(index, len(songs), song.name)
        return artist, tabs


# --------------------------------------------------------------------------
# UG markup -> renderable lines
# --------------------------------------------------------------------------
SECTION_WORDS = (
    "intro|verse|pre[- ]?chorus|chorus|bridge|solo|interlude|outro|riff|"
    "breakdown|hook|refrain|instrumental|ending|tag|coda|part|section|"
    "guitar solo|drum"
)
_SECTION_RE = re.compile(
    rf"^\[(?P<label>(?:{SECTION_WORDS})\b[^\]\n]*)\](?P<rest>.*)$", re.I
)
_TAB_TOKEN_RE = re.compile(r"\[/?tab\]", re.I)
_TAG_RE = re.compile(r"\[(/?[A-Za-z][^\]\n]{0,40})\]")
_CH_TOKEN_RE = re.compile(r"\[ch\](.*?)\[/ch\]", re.I | re.S)
_CHORD_RE = re.compile(
    r"^[A-G](#|b)?(maj|min|m|dim|aug|sus|add|no|M)?[0-9]*(sus[24]|add[0-9]+|/[A-G][#b]?)?"
    r"(\([^)]*\))?(/[A-G][#b]?)?$"
)


@dataclasses.dataclass(frozen=True)
class Line:
    """One output line: a section label, text, a tab line or a blank."""

    kind: str  # "section" | "text" | "tab" | "blank"
    segments: tuple[tuple[str, str], ...] = ()  # ((text, "plain"|"chord"), ...)

    @property
    def text(self) -> str:
        return "".join(t for t, _ in self.segments)


def _looks_like_chord(token: str) -> bool:
    token = token.strip()
    return bool(token) and bool(_CHORD_RE.match(token))


def _split_line(raw: str) -> list[tuple[str, str]]:
    """Split a line into plain/chord segments, dropping UG inline markup."""
    segments: list[tuple[str, str]] = []
    pos = 0
    for match in _CH_TOKEN_RE.finditer(raw):
        before = raw[pos : match.start()]
        if before:
            segments.append((_strip_tags(before), "plain"))
        segments.append((match.group(1).strip(), "chord"))
        pos = match.end()
    tail = raw[pos:]
    if tail:
        segments.append((_strip_tags(tail), "plain"))
    merged: list[tuple[str, str]] = []
    for text, kind in segments:
        if not text:
            continue
        if merged and merged[-1][1] == kind:
            merged[-1] = (merged[-1][0] + text, kind)
        else:
            merged.append((text, kind))
    return merged


def _strip_tags(chunk: str) -> str:
    def repl(match: re.Match) -> str:
        inner = match.group(1)
        if inner.startswith("/"):
            return ""
        if _looks_like_chord(inner):
            return inner  # bracketed inline chord such as [Am]
        return ""

    return _TAG_RE.sub(repl, chunk)


def _rstrip_segments(segments: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Drop trailing whitespace of a line without touching alignment inside it."""
    out = list(segments)
    while out:
        text, kind = out[-1]
        text = text.rstrip()
        if text:
            out[-1] = (text, kind)
            break
        out.pop()
    return out


def parse_markup(content: str) -> list[Line]:
    """Turn raw UG markup into a flat list of :class:`Line` objects.

    ``[tab]``/``[/tab]`` may sit on their own line or hug the first/last line of
    the block (UG does both), so the markers are consumed token by token.
    """
    content = (content or "").replace("\r\n", "\n").replace("\r", "\n")
    lines: list[Line] = []
    in_tab = False
    for raw in content.split("\n"):
        if not raw.strip():
            if lines and lines[-1].kind != "blank":
                lines.append(Line("blank"))
            continue

        kind: str | None = None
        cursor = 0
        state = in_tab
        for marker in _TAB_TOKEN_RE.finditer(raw):
            if kind is None and raw[cursor : marker.start()].strip():
                kind = "tab" if state else "text"
            state = not marker.group(0).startswith("[/")
            cursor = marker.end()
        had_marker = cursor > 0

        text = _TAB_TOKEN_RE.sub("", raw)
        if kind is None and text.strip():
            kind = "tab" if state else "text"
        in_tab = state
        if kind is None:
            continue

        if kind == "text" and not had_marker:
            heading = _SECTION_RE.match(text.strip())
            if heading:  # [Verse 1] on its own line or followed by chords
                label = re.sub(r"\s+", " ", heading.group("label").strip())
                lines.append(Line("section", ((label, "plain"),)))
                text = heading.group("rest").strip()
                if not text:
                    continue

        segments = _rstrip_segments(_split_line(text))
        if not segments:
            continue
        lines.append(Line(kind, tuple(segments)))

    while lines and lines[-1].kind == "blank":
        lines.pop()
    return lines


# --------------------------------------------------------------------------
# .docx rendering
# --------------------------------------------------------------------------
def _set_font(run, name: str, size: float | None = None, bold=None, color=None):
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor

    run.font.name = name
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = rpr.makeelement(qn("w:rFonts"), {})
        rpr.append(rfonts)
    for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
        rfonts.set(qn(attr), name)
    if size:
        run.font.size = Pt(size)
    if bold is not None:
        run.font.bold = bold
    if color:
        run.font.color.rgb = RGBColor.from_string(color)


def _add_page_number(paragraph, prefix: str = "") -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    if prefix:
        paragraph.add_run(prefix)
    run = paragraph.add_run("")
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = "PAGE"
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    run._r.append(begin)
    run._r.append(instr)
    run._r.append(end)


def _meta_line(tab: Tab) -> str:
    bits = [tab.ref.label]
    if tab.key:
        bits.append(f"key {tab.key}")
    bits.append(f"capo {tab.capo}" if tab.capo else "no capo")
    tuning = tab.tuning or "Standard"
    if tab.tuning_notes and tuning.lower() != "standard":
        tuning = f"{tuning} ({tab.tuning_notes})"
    bits.append(f"tuning {tuning}")
    if tab.ref.rating:
        bits.append(f"{_fmt_rating(tab.ref.rating)}/5 from {_fmt_votes(tab.ref.votes)} votes")
    elif tab.ref.votes:
        bits.append(f"{_fmt_votes(tab.ref.votes)} votes")
    if tab.difficulty:
        bits.append(f"difficulty {tab.difficulty}")
    return "  ·  ".join(bits)


def build_docx(
    artist: str,
    tabs: Sequence[Tab],
    *,
    title: str | None = None,
    subtitle: str = "first versions from Ultimate Guitar",
    include_cover: bool = True,
    include_contents: bool = True,
    page_break_per_song: bool = True,
    include_meta: bool = True,
    include_source: bool = True,
    font_size: float = 8.5,
    monospace: str = "Consolas",
) -> bytes:
    """Render the collected tabs into a .docx and return its bytes."""
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Cm, Emu, Pt, RGBColor

    doc = Document()
    rendered = [(tab, parse_markup(tab.content)) for tab in tabs]

    # -- page setup
    section = doc.sections[0]
    section.page_width = Cm(21.0)
    section.page_height = Cm(29.7)
    section.left_margin = Cm(1.6)
    section.right_margin = Cm(1.6)
    section.top_margin = Cm(1.5)
    section.bottom_margin = Cm(1.4)

    text_width_pt = Emu(
        section.page_width - section.left_margin - section.right_margin
    ).pt
    longest = max(
        (len(line.text.replace("\t", "    ")) for _, lines in rendered for line in lines),
        default=0,
    )
    if longest:  # Consolas advances 0.55 em per glyph
        fit = text_width_pt / (longest * 0.55)
        font_size = max(6.0, min(font_size, round(fit, 2)))

    normal = doc.styles["Normal"]
    normal.font.name = monospace
    normal.font.size = Pt(font_size)
    normal.paragraph_format.space_after = Pt(0)
    normal.paragraph_format.space_before = Pt(0)
    normal.paragraph_format.line_spacing = 1.0

    heading_font = "Calibri"
    for style_name, size, color in (
        ("Title", 34, "1F2933"),
        ("Heading 1", 20, "111827"),
        ("Heading 2", 13, "374151"),
    ):
        style = doc.styles[style_name]
        style.font.name = heading_font
        style.font.size = Pt(size)
        style.font.bold = True
        style.font.color.rgb = RGBColor.from_string(color)

    # -- footer with page numbers
    footer_p = section.footer.paragraphs[0]
    footer_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    _set_font(footer_p.add_run(f"{artist} — songbook — page "), heading_font, 8, color="8A8F98")
    _add_page_number(footer_p)
    for run in footer_p.runs:
        _set_font(run, heading_font, 8, color="8A8F98")

    # -- cover
    if include_cover:
        for _ in range(7):
            doc.add_paragraph()
        title_p = doc.add_paragraph()
        title_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _set_font(
            title_p.add_run(title or artist),
            heading_font,
            36,
            bold=True,
            color="111827",
        )
        sub_p = doc.add_paragraph()
        sub_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _set_font(sub_p.add_run(subtitle), heading_font, 14, color="6B7280")

        doc.add_paragraph()
        if tabs:
            info = doc.add_paragraph()
            info.alignment = WD_ALIGN_PARAGRAPH.CENTER
            today = _dt.date.today()
            stamp = f"{today.day} {today:%B %Y}"
            _set_font(
                info.add_run(f"{len(tabs)} songs  ·  {stamp}"),
                heading_font,
                11,
                color="6B7280",
            )
        note = doc.add_paragraph()
        note.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _set_font(
            note.add_run("Chords & tabs by the Ultimate Guitar community"),
            heading_font,
            10,
            color="9CA3AF",
        )
        doc.add_page_break()

    # -- contents
    if include_contents and tabs:
        h = doc.add_heading("Contents", level=1)
        h.paragraph_format.space_after = Pt(10)
        for index, tab in enumerate(tabs, start=1):
            line = doc.add_paragraph()
            line.paragraph_format.space_after = Pt(2)
            _set_font(line.add_run(f"{index:>2}.  "), heading_font, 10, color="9CA3AF")
            _set_font(line.add_run(tab.title), heading_font, 11, bold=True)
            _set_font(
                line.add_run(f"   {tab.ref.label}"),
                heading_font,
                9,
                color="6B7280",
            )
        doc.add_page_break()

    # -- songs
    for index, (tab, lines) in enumerate(rendered):
        if index and page_break_per_song:
            doc.add_page_break()
        heading = doc.add_heading(level=1)
        heading.paragraph_format.space_before = Pt(0 if index else 0)
        heading.paragraph_format.space_after = Pt(2)
        _set_font(heading.add_run(f"{index + 1}. {tab.title}"), heading_font, 18, bold=True)
        _set_font(heading.add_run(f"  {artist}"), heading_font, 12, bold=False, color="9CA3AF")

        if include_meta:
            meta_p = doc.add_paragraph()
            meta_p.paragraph_format.space_after = Pt(6)
            _set_font(meta_p.add_run(_meta_line(tab)), heading_font, 8.5, color="6B7280")

        if include_source:
            src_p = doc.add_paragraph()
            src_p.paragraph_format.space_after = Pt(8)
            _set_font(src_p.add_run("source: "), heading_font, 7.5, color="9CA3AF")
            _set_font(src_p.add_run(tab.ref.url), heading_font, 7.5, color="4B5563")
            credit = tab.author or ""
            if credit and tab.fetched_on:
                credit = f"{credit}, updated {tab.fetched_on}"
            elif tab.fetched_on:
                credit = f"updated {tab.fetched_on}"
            if credit:
                _set_font(src_p.add_run(f"  ·  {credit}"), heading_font, 7.5, color="9CA3AF")

        for line in lines:
            if line.kind == "blank":
                spacer = doc.add_paragraph()
                spacer.paragraph_format.space_after = Pt(0)
                spacer.paragraph_format.space_before = Pt(0)
                _set_font(spacer.add_run(""), monospace, font_size * 0.6)
                continue
            if line.kind == "section":
                para = doc.add_paragraph()
                para.paragraph_format.space_before = Pt(9)
                para.paragraph_format.space_after = Pt(1)
                para.paragraph_format.keep_with_next = True
                _set_font(
                    para.add_run(line.text.upper()), monospace, font_size + 0.5,
                    bold=True, color="B45309",
                )
                continue
            para = doc.add_paragraph()
            fmt = para.paragraph_format
            fmt.space_before = Pt(0)
            fmt.space_after = Pt(0)
            fmt.line_spacing = 1.0
            fmt.left_indent = Cm(0)
            for text, kind in line.segments:
                run = para.add_run(text.replace("\t", "    "))
                if kind == "chord":
                    _set_font(run, monospace, font_size, bold=True, color="1D4ED8")
                else:
                    _set_font(run, monospace, font_size)

    # -- closing note
    if include_source:
        doc.add_page_break()
        end_p = doc.add_paragraph()
        end_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _set_font(
            end_p.add_run("Tabs and chords are the work of Ultimate Guitar contributors."),
            heading_font,
            9,
            color="6B7280",
        )
        if tabs:
            link_p = doc.add_paragraph()
            link_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            _set_font(link_p.add_run("ultimate-guitar.com"), heading_font, 9, color="4B5563")

    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def docx_filename(artist: str, count: int | None = None) -> str:
    name = _slug(artist)
    if count:
        return f"{name}_first_versions_{count}_songs.docx"
    return f"{name}_first_versions.docx"


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build a .docx of the first Ultimate Guitar version of a "
        "band's top songs.",
    )
    parser.add_argument("band", help="band / artist name, e.g. \"Nirvana\"")
    parser.add_argument("-n", "--songs", type=int, default=10, help="how many songs (max ~10)")
    parser.add_argument("-o", "--out", help="output .docx path")
    parser.add_argument(
        "-t", "--type", dest="tab_type", default=None,
        help="prefer this tab type: Chords (default), Tabs, Bass, Ukulele …",
    )
    parser.add_argument("--list", action="store_true", help="only list songs, do not build")
    parser.add_argument("--no-cache", action="store_true", help="ignore the local page cache")
    args = parser.parse_args(argv)

    client = UltimateGuitar(cache_ttl=0 if args.no_cache else 6 * 3600)

    def on_song(index: int, total: int, name: str) -> None:
        print(f"  [{index}/{total}] {name}", flush=True)

    print(f"Resolving artist {args.band!r} ...")
    artist = client.resolve_artist(args.band)
    print(f"Matched: {artist.name} ({artist.tab_count} tabs)")

    songs = client.list_songs(artist, limit=args.songs)
    print(f"Found {len(songs)} songs:")
    for i, song in enumerate(songs, 1):
        ref = song.first_version(args.tab_type)
        print(f"  {i:>2}. {song.name}  ->  {ref.label if ref else 'no public version'}")
    if args.list:
        return 0

    tabs: list[Tab] = []
    for i, song in enumerate(songs, 1):
        ref = song.first_version(args.tab_type)
        if not ref:
            continue
        on_song(i, len(songs), song.name)
        try:
            tabs.append(client.fetch_tab(ref))
        except UGError as exc:
            print(f"      ! {exc}")

    out = Path(args.out or docx_filename(artist.name, len(tabs)))
    out.write_bytes(build_docx(artist.name, tabs))
    print(f"Wrote {out}  ({out.stat().st_size / 1024:.0f} KB, {len(tabs)} songs)")
    return 0


if __name__ == "__main__":
    sys.exit(_cli())
