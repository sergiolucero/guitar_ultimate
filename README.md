# UG songbook

A local web app that takes a band, finds their most popular songs on
[Ultimate Guitar](https://www.ultimate-guitar.com), grabs the **first version**
of each one and packs everything into a Word document you can print or read on
a tablet.

## Run it

Double-click **`run_app.bat`**, or:

```bash
python -m pip install -r requirements.txt
python -m streamlit run streamlit_app.py
```

The browser opens on <http://localhost:8501>.

## What it does

1. You type a band name (`Nirvana`, `Björk`, `the beatles` …). The app resolves
   it against Ultimate Guitar's artist search and shows the alternatives if the
   match looks wrong.
2. It walks Ultimate Guitar's "title" search results, which are ordered by
   relevance/popularity, and keeps the songs that belong to that artist (covers
   by other artists are skipped).
3. For every song it picks the **earliest public version** — `Chords v1` when
   available, otherwise `Tabs v1`, `Bass Tabs v1`, … Pro/offical paywalled tabs
   are never used. You can override the choice per song.
4. It renders the tabs into a `.docx`: cover page, contents, one song per page,
   monospaced so the chords stay over the right syllable, plus key, capo, tuning,
   rating and the source link.

## Options in the app

| Option | Effect |
| --- | --- |
| Songs | how many songs to fetch (Ultimate Guitar's public search exposes ~10 per artist) |
| Preferred tab type | `Chords` (default), `Tabs`, `Bass`, `Ukulele` or `Any` |
| Songs to include | untick anything you do not want in the document |
| Change version for a song | pick a later version instead of v1 |
| Document options | cover, contents, page break per song, meta line, source links, font size |

## Command line

The scraper also works headless:

```bash
python ug_core.py "Nirvana" -n 10 -o nirvana.docx
python ug_core.py "Radiohead" -n 5 -t Tabs --list     # only show what it found
```

## Files

| File | Purpose |
| --- | --- |
| `streamlit_app.py` | the web UI |
| `ug_core.py` | Ultimate Guitar scraping, markup parser, `.docx` writer, CLI |
| `.ugcache/` | cached Ultimate Guitar pages (created on first use, 6 h TTL) |

## Notes

- Ultimate Guitar serves its data inside the HTML (a `js-store` JSON blob), so
  the app needs no API key. Requests impersonate a normal Chrome browser through
  `curl_cffi`, and pages are cached on disk so rebuilding a document does not
  re-hit the site.
- If the site ever answers with an empty page, wait a moment and retry; that is
  a rate-limit page rather than a bug.
- Chords and tabs belong to their Ultimate Guitar contributors. Use this for
  personal practice, not for redistribution.
