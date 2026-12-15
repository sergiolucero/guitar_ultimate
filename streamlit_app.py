#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Local web app: first Ultimate Guitar version of a band's top songs -> .docx.

Run with:
    streamlit run streamlit_app.py
"""

from __future__ import annotations

import pandas as pd
import streamlit as st

import ug_core

st.set_page_config(
    page_title="UG songbook",
    page_icon=":material/library_music:",
    layout="centered",
)

MAX_SONGS = 20
TYPES = ["Chords", "Tabs", "Bass", "Ukulele", "Any"]


# --------------------------------------------------------------------------
# cached data access
# --------------------------------------------------------------------------
@st.cache_resource(show_spinner=False)
def get_client() -> ug_core.UltimateGuitar:
    return ug_core.UltimateGuitar()


@st.cache_data(
    ttl="1h", max_entries=64, show_spinner="Looking up the artist on Ultimate Guitar …"
)
def search_artists(query: str) -> list[ug_core.Artist]:
    return get_client().search_artists(query)


@st.cache_data(
    ttl="1h", max_entries=64, show_spinner="Reading the artist's song list …"
)
def list_songs(artist_name: str, limit: int) -> list[ug_core.Song]:
    return get_client().list_songs(artist_name, limit=limit)


@st.cache_data(ttl="6h", max_entries=256, show_spinner=False)
def load_tab(ref: ug_core.TabRef) -> ug_core.Tab:
    return get_client().fetch_tab(ref)


def init_state() -> None:
    st.session_state.setdefault("query", "")
    st.session_state.setdefault("count", MAX_SONGS)
    st.session_state.setdefault("prefer", "Chords")
    st.session_state.setdefault("artist_name", "")
    st.session_state.setdefault("docx", None)
    st.session_state.setdefault("docx_name", "")
    st.session_state.setdefault("preview", [])



def pick_ref(song: ug_core.Song, prefer: str | None, key: str) -> ug_core.TabRef | None:
    """First version of ``song``, honouring a manual override in session state."""
    override = st.session_state.get(key)
    if override:
        for ref in song.public_refs():
            if ref.url == override:
                return ref
    return song.first_version(prefer)


def reset_document() -> None:
    st.session_state.docx = None
    st.session_state.docx_name = ""
    st.session_state.preview = []


init_state()


def render_sidebar() -> None:
    with st.sidebar:
        st.subheader("Songbook", divider="gray")
        st.caption(
            "Source: [ultimate-guitar.com](https://www.ultimate-guitar.com). Tabs are "
            "the work of their contributors; this tool is for personal use."
        )
        st.caption(
            "Pages are cached locally in `.ugcache/` for 6 hours, so rebuilding a "
            "document does not hit the site again."
        )
        if st.button("Clear cache and start over", icon=":material/refresh:"):
            get_client().cache.clear()
            st.cache_data.clear()
            st.session_state.clear()
            st.rerun()


render_sidebar()

# --------------------------------------------------------------------------
# header
# --------------------------------------------------------------------------
st.title("UG songbook")
st.caption(
    "Find a band, take the **first version** of their most popular songs on "
    "Ultimate Guitar and export them to a Word document."
)

with st.form("find", border=True):
    band = st.text_input(
        "Band",
        value=st.session_state.query,
        placeholder="e.g. Nirvana, Radiohead, Björk …",
        help="Any spelling is fine — the closest match on Ultimate Guitar is used.",
    )
    col_count, col_type = st.columns([1, 2], vertical_alignment="bottom")
    count = col_count.number_input(
        "Songs", min_value=1, max_value=MAX_SONGS, value=st.session_state.count, step=1
    )
    prefer = col_type.segmented_control(
        "Preferred tab type",
        TYPES,
        default=st.session_state.prefer,
        help="Chords is what most songbooks use. 'Any' takes whatever type has "
        "the lowest version number.",
    )
    submitted = st.form_submit_button(
        "Find songs", type="primary", icon=":material/search:", width="stretch"
    )

if submitted:
    st.session_state.query = band.strip()
    st.session_state.count = int(count)
    st.session_state.prefer = prefer or "Chords"
    st.session_state.artist_name = ""
    reset_document()

if not st.session_state.query:
    with st.container(border=True):
        st.markdown("**How it works**")
        st.markdown(
            "1. Type a band name and press *Find songs*.\n"
            "2. The app looks up the band's songs in Ultimate Guitar popularity order.\n"
            "3. For each song it takes the earliest public version "
            "(`Chords v1`, `Tabs v1`, …).\n"
            "4. Untick anything you do not want, then build and download the .docx."
        )
    st.stop()

# --------------------------------------------------------------------------
# resolve artist
# --------------------------------------------------------------------------
try:
    artists = search_artists(st.session_state.query)
except ug_core.UGError as exc:
    st.error(f"Could not reach Ultimate Guitar: {exc}")
    st.stop()

if not artists:
    st.warning(
        f"No artist found for “{st.session_state.query}”. Try a different spelling.",
        icon=":material/search_off:",
    )
    st.stop()

wanted = ug_core.normalize(st.session_state.query)
default_index = next(
    (i for i, a in enumerate(artists) if ug_core.normalize(a.name) == wanted), 0
)
labels = [f"{a.name} — {a.tab_count:,} tabs" for a in artists]
chosen_label = st.selectbox(
    "Artist",
    labels,
    index=default_index,
    help="Ultimate Guitar matched these artists. Pick the right one if the first guess is off.",
)
artist = artists[labels.index(chosen_label)]

if st.session_state.artist_name != artist.name:
    st.session_state.artist_name = artist.name
    reset_document()

# --------------------------------------------------------------------------
# songs
# --------------------------------------------------------------------------
prefer_value = None if st.session_state.prefer == "Any" else st.session_state.prefer
requested = int(st.session_state.count)

with st.container():
    try:
        songs = list_songs(artist.name, requested)
    except ug_core.UGError as exc:
        st.error(f"Could not load songs: {exc}")
        st.stop()

if not songs:
    st.warning("No public tabs found for this artist.", icon=":material/music_off:")
    st.stop()

st.subheader(f"{artist.name} — {len(songs)} songs", divider="gray")
if len(songs) < requested:
    st.caption(
        f"Ultimate Guitar's public search only exposes about {MAX_SONGS} songs per "
        f"artist, so {len(songs)} is what could be read."
    )

names = [song.name for song in songs]
picked_names = st.multiselect(
    "Songs to include",
    names,
    default=names,
    key=f"picks::{artist.name}::{len(songs)}",
    on_change=reset_document,
    help="Everything is selected by default. Remove a song to leave it out.",
    placeholder="Choose songs",
)
picked = [song for song in songs if song.name in picked_names]

# -- version overrides ------------------------------------------------------
with st.expander("Change version for a song", icon=":material/tune:"):
    if not picked:
        st.caption("Nothing selected yet.")
    else:
        st.caption(
            "By default the earliest public version is used. Pick another one here "
            "if a later version is better."
        )
        for song in picked:
            refs = sorted(song.public_refs(), key=lambda r: (r.version, -r.votes))
            if not refs:
                continue
            default_ref = song.first_version(prefer_value)
            key = f"ver::{artist.name}::{song.name}"
            options = [ref.url for ref in refs]
            option_labels = [
                f"{ref.type} v{ref.version} — {ref.rating:.2f}★ ({ref.votes:,} votes) "
                f"· {ref.url.rsplit('-', 1)[-1]}"
                for ref in refs
            ]
            index = (
                options.index(default_ref.url)
                if default_ref and default_ref.url in options
                else 0
            )
            st.selectbox(
                song.name,
                options,
                index=index,
                format_func=lambda url, labels=dict(
                    zip(options, option_labels)
                ): labels.get(url, url),
                key=key,
                on_change=reset_document,
            )

# -- table of what will be exported ----------------------------------------
chosen: list[tuple[ug_core.Song, ug_core.TabRef]] = []
for song in picked:
    ref = pick_ref(song, prefer_value, f"ver::{artist.name}::{song.name}")
    if ref is not None:
        chosen.append((song, ref))

rows = [
    {
        "#": position,
        "Song": song.name,
        "Version": f"{ref.type} v{ref.version}",
        "Rating": ref.rating,
        # "Votes": ref.votes,
        "Link": ref.url,
    }
    for position, (song, ref) in enumerate(chosen, start=1)
]

if not rows:
    st.caption("No songs selected — pick at least one above.")
else:
    st.dataframe(
        pd.DataFrame(rows),
        hide_index=True,
        width="stretch",
        alt="Songs that will be written to the document, with the tab version used for each",
        column_config={
            "Rating": st.column_config.NumberColumn(format="%.2f ★", width="small"),
            "Votes": st.column_config.NumberColumn(format="%d", width="small"),
            "Link": st.column_config.LinkColumn(display_text="open", width="small"),
            "#": st.column_config.NumberColumn(width="small"),
        },
    )

# --------------------------------------------------------------------------
# document options + build
# --------------------------------------------------------------------------
with st.expander("Document options", icon=":material/description:"):
    doc_title = st.text_input(
        "Cover title", value=artist.name, key=f"title::{artist.name}"
    )
    left, right = st.columns(2)
    include_cover = left.checkbox("Cover page", value=True)
    include_contents = right.checkbox("Contents page", value=True)
    page_break = left.checkbox("New page per song", value=True)
    include_meta = right.checkbox("Key, capo, rating line", value=True)
    include_source = left.checkbox("Source link per song", value=True)
    font_size = right.slider(
        "Tab font size", 7.0, 11.0, 8.5, 0.5, help="Shrinks automatically if a line is too wide."
    )

can_build = bool(rows)
failures: list[str] = []
build = st.button(
    "Build Word document",
    type="primary",
    icon=":material/music_note:",
    disabled=not can_build,
    width="stretch",
)

if build and can_build:
    reset_document()
    fetched: list[ug_core.Tab] = []
    with st.status("Fetching tabs from Ultimate Guitar …", expanded=True) as status:
        for position, (song, ref) in enumerate(chosen, start=1):
            status.write(f"{position}/{len(chosen)} · {song.name} ({ref.label})")
            try:
                fetched.append(load_tab(ref))
            except Exception as exc:  # keep going if a single tab fails
                failures.append(f"{song.name}: {exc}")
        if not fetched:
            status.update(label="Nothing could be fetched", state="error")
        else:
            status.write("Rendering the document …")
            st.session_state.docx = ug_core.build_docx(
                artist.name,
                fetched,
                title=doc_title or artist.name,
                include_cover=include_cover,
                include_contents=include_contents,
                page_break_per_song=page_break,
                include_meta=include_meta,
                include_source=include_source,
                font_size=font_size,
            )
            st.session_state.docx_name = ug_core.docx_filename(
                artist.name, len(fetched)
            )
            st.session_state.preview = fetched
            status.update(
                label=f"Document ready — {len(fetched)} songs",
                state="complete",
                expanded=False,
            )

for message in failures:
    st.warning(message, icon=":material/error:")

if st.session_state.docx:
    st.download_button(
        "Download .docx",
        data=st.session_state.docx,
        file_name=st.session_state.docx_name,
        mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        icon=":material/download:",
        type="primary",
        width="stretch",
    )
    size_kb = len(st.session_state.docx) / 1024
    st.caption(
        f"{len(st.session_state.preview)} songs · {size_kb:.0f} KB · "
        f"{st.session_state.docx_name}"
    )

    with st.expander("Preview the tabs", icon=":material/visibility:"):
        for tab in st.session_state.preview:
            st.markdown(f"**{tab.title}** · {tab.ref.label}")
            plain = "\n".join(line.text for line in ug_core.parse_markup(tab.content))
            st.code(plain, language=None, wrap_lines=False)
            st.caption(tab.ref.url)
