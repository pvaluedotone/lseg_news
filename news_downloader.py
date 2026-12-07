"""
LSEG Workspace News Downloader
- Multiple RICs
- Up to one year of headlines (cursor pagination)
- Full story text where entitled/available
- CSV and Excel exports
- Uses the logged-in LSEG Workspace desktop session
"""

from __future__ import annotations

import threading
import time
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import pandas as pd
import lseg.data as ld
from lseg.data.content import news
from bs4 import BeautifulSoup


CONTENT_TYPE_OPTIONS = [
    "News Feeds",
    "Breaking News Alerts",
    "Research",
    "Video",
    "Filings",
    "Transcripts",
    "Press Releases",
    "Web News",
    "X Posts",
]

# Heuristic mapping against fields available in headline responses (`sourceCode`, `storyId`, `headline`).
# Tune these values for your organisation's specific feed taxonomy if needed.
CONTENT_TYPE_SOURCE_HINTS = {
    "Breaking News Alerts": ["ALERT"],
    "Research": ["RES"],
    "Video": ["VID"],
    "Filings": ["FIL"],
    "Transcripts": ["TRN"],
    "Press Releases": ["PRN", "BW", "GNW"],
    "Web News": ["WEB"],
    "X Posts": ["NS:X", "X"],
}


def normalise_story(story) -> str:
    """Convert an LSEG story response to readable text without assuming its type."""
    if story is None:
        return ""
    if isinstance(story, bytes):
        story = story.decode("utf-8", errors="replace")
    value = str(story)
    # Some entitlements/versions return HTML even when TEXT was requested.
    if "<" in value and ">" in value:
        return BeautifulSoup(value, "html.parser").get_text(" ", strip=True)
    return value.strip()


def _format_api_datetime(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S.000")


def _iter_raw_headline_items(raw):
    raw_seq = raw if isinstance(raw, list) else [raw]
    for raw_page in raw_seq:
        if not isinstance(raw_page, dict):
            continue
        page_data = raw_page.get("data", [])
        if isinstance(page_data, list):
            for item in page_data:
                if isinstance(item, dict):
                    yield item


def _headline_metadata_from_raw(raw):
    metadata = {}
    for item in _iter_raw_headline_items(raw):
        story_id = str(item.get("storyId", "")).strip()
        if not story_id:
            continue
        news_item = item.get("newsItem", {})
        item_meta = news_item.get("itemMeta", {})
        content_meta = news_item.get("contentMeta", {})

        first_created = item_meta.get("firstCreated", {})
        version_created = item_meta.get("versionCreated", {})
        published_value = first_created.get("$") if isinstance(first_created, dict) else first_created
        if published_value is None:
            published_value = version_created.get("$") if isinstance(version_created, dict) else version_created

        source_code = None
        info_sources = content_meta.get("infoSource", [])
        if isinstance(info_sources, list):
            for source in info_sources:
                if not isinstance(source, dict):
                    continue
                if source.get("_role") == "sRole:source":
                    source_code = source.get("_qcode")
                    break

        metadata[story_id] = {
            "published_at": published_value,
            "source": source_code,
        }
    return metadata


def _enrich_headlines_from_response(page_df: pd.DataFrame, raw) -> pd.DataFrame:
    page_df = page_df.copy().reset_index(drop=False)
    story_col = "storyId" if "storyId" in page_df.columns else None
    if story_col is None:
        story_col = next((c for c in page_df.columns if str(c).lower() == "storyid"), None)

    metadata = _headline_metadata_from_raw(raw)
    published_map = {}
    source_map = {}
    for story_id, values in metadata.items():
        published_map[story_id] = values.get("published_at")
        source_map[story_id] = values.get("source")

    if story_col:
        story_ids = page_df[story_col].astype(str)
        page_df["published_at"] = pd.to_datetime(story_ids.map(published_map), errors="coerce")
        page_df["source"] = story_ids.map(source_map)
    else:
        page_df["published_at"] = pd.NaT
        page_df["source"] = None

    if "versionCreated" in page_df.columns:
        version_ts = pd.to_datetime(page_df["versionCreated"], errors="coerce")
        page_df["published_at"] = page_df["published_at"].where(~page_df["published_at"].isna(), version_ts)

    source_col = next((c for c in page_df.columns if str(c).lower() == "sourcecode"), None)
    if source_col:
        page_df["source"] = page_df["source"].where(page_df["source"].notna(), page_df[source_col])

    page_df["published_date"] = page_df["published_at"].dt.strftime("%Y-%m-%d")
    page_df["published_time"] = page_df["published_at"].dt.strftime("%H:%M:%S")
    page_df["published_date"] = page_df["published_date"].fillna("")
    page_df["published_time"] = page_df["published_time"].fillna("")
    if "index" in page_df.columns:
        page_df = page_df.drop(columns=["index"])
    return page_df.reset_index(drop=True)


def _fetch_headlines_window(
    query: str,
    window_start: datetime,
    window_end_exclusive: datetime,
    log,
    session,
    depth: int,
    min_split_minutes: int,
) -> pd.DataFrame:
    window_start_label = window_start.strftime("%Y-%m-%d %H:%M")
    window_end_label = (window_end_exclusive - timedelta(milliseconds=1)).strftime("%Y-%m-%d %H:%M")

    try:
        definition = news.headlines.Definition(
            query=query,
            date_from=_format_api_datetime(window_start),
            date_to=_format_api_datetime(window_end_exclusive - timedelta(milliseconds=1)),
            count=100,
        )
        response = definition.get_data(session=session)
    except Exception as e:
        log(f"ERROR retrieving window {window_start_label} to {window_end_label}: {repr(e)}")
        if hasattr(e, "response"):
            r = e.response
            log(f"HTTP status: {getattr(r, 'status_code', 'Unknown')}")
            log(f"Response headers: {getattr(r, 'headers', 'Unknown')}")
            try:
                log(f"Response body: {r.text[:3000]}")
            except Exception:
                log("Could not read response body")
        raise

    page_df = response.data.df
    if page_df is None or page_df.empty:
        return pd.DataFrame()

    enriched = _enrich_headlines_from_response(page_df, response.data.raw)
    row_count = len(enriched)
    window_minutes = (window_end_exclusive - window_start).total_seconds() / 60

    should_split = row_count >= 100 and window_minutes > float(min_split_minutes)
    if should_split:
        midpoint = window_start + (window_end_exclusive - window_start) / 2
        midpoint = midpoint.replace(second=0, microsecond=0)
        if midpoint <= window_start or midpoint >= window_end_exclusive:
            return enriched
        log(
            f"  Window {window_start_label} to {window_end_label} hit {row_count} rows; "
            f"splitting into finer sub-windows"
        )
        left_df = _fetch_headlines_window(
            query,
            window_start,
            midpoint,
            log,
            session,
            depth + 1,
            min_split_minutes,
        )
        right_df = _fetch_headlines_window(
            query,
            midpoint,
            window_end_exclusive,
            log,
            session,
            depth + 1,
            min_split_minutes,
        )
        if left_df.empty:
            return right_df
        if right_df.empty:
            return left_df
        merged = pd.concat([left_df, right_df], ignore_index=True)
        story_col = next((c for c in merged.columns if str(c).lower() == "storyid"), None)
        if story_col:
            merged = merged.drop_duplicates(subset=[story_col], keep="first")
        return merged.reset_index(drop=True)

    return enriched


def get_all_headlines(query: str, start: str, end: str, log, session):
    """
    Retrieve headlines across the selected date range with precise non-overlapping daily
    windows and adaptive sub-chunking when the 100-row service cap is hit.
    """
    start_date = date.fromisoformat(start)
    end_date = date.fromisoformat(end)
    start_dt = datetime.combine(start_date, datetime.min.time())
    end_exclusive = datetime.combine(end_date + timedelta(days=1), datetime.min.time())
    all_frames = []

    log(f"Chunking date range {start} to {end} using precise day windows with adaptive sub-chunking.")

    current = start_dt
    while current < end_exclusive:
        day_end = min(current + timedelta(days=1), end_exclusive)
        chunk_start_label = current.strftime("%Y-%m-%d")
        chunk_end_label = (day_end - timedelta(milliseconds=1)).strftime("%Y-%m-%d")

        day_df = _fetch_headlines_window(
            query=query,
            window_start=current,
            window_end_exclusive=day_end,
            log=log,
            session=session,
            depth=0,
            min_split_minutes=60,
        )

        if not day_df.empty:
            all_frames.append(day_df)
            log(f"  Day {chunk_start_label}: {len(day_df):,} headlines")
        else:
            log(f"  Day {chunk_start_label}: no headlines")

        current = day_end

    if not all_frames:
        return pd.DataFrame()

    combined = pd.concat(all_frames, ignore_index=True)
    story_col = next((c for c in combined.columns if str(c).lower() == "storyid"), None)
    if story_col:
        combined = combined.drop_duplicates(subset=[story_col], keep="first")
    log(f"Retrieved {len(combined):,} headlines across the full date range.")
    return combined.reset_index(drop=True)


def find_column(df: pd.DataFrame, candidates: list[str]):
    lookup = {str(c).lower(): c for c in df.columns}
    for candidate in candidates:
        if candidate.lower() in lookup:
            return lookup[candidate.lower()]
    return None


def log_top_source_codes(headlines: pd.DataFrame, log, limit: int = 10):
    source_col = find_column(headlines, ["sourceCode", "sourcecode", "source"])
    if not source_col:
        log("  Source summary unavailable: no source code column in headline response.")
        return

    source_values = headlines[source_col].fillna("").astype(str).str.strip().str.upper()
    source_values = source_values[source_values != ""]
    if source_values.empty:
        log("  Source summary unavailable: no non-empty source codes in headline response.")
        return

    counts = source_values.value_counts().head(limit)
    summary = ", ".join(f"{code} ({count:,})" for code, count in counts.items())
    log(f"  Top source codes: {summary}")


def apply_content_type_filter(headlines: pd.DataFrame, selected_types: list[str], log) -> pd.DataFrame:
    if not selected_types:
        return headlines

    source_col = find_column(headlines, ["sourceCode", "sourcecode", "source"])
    story_col = find_column(headlines, ["storyId", "storyID", "story_id"])
    headline_col = find_column(headlines, ["headline", "text", "title"])

    if not source_col and not story_col and not headline_col:
        log("  Content type filter skipped: no source/story/headline columns available.")
        return headlines

    source_series = (
        headlines[source_col].fillna("").astype(str).str.upper().str.strip()
        if source_col
        else pd.Series("", index=headlines.index, dtype="object")
    )
    story_series = (
        headlines[story_col].fillna("").astype(str).str.lower()
        if story_col
        else pd.Series("", index=headlines.index, dtype="object")
    )
    title_series = (
        headlines[headline_col].fillna("").astype(str).str.lower()
        if headline_col
        else pd.Series("", index=headlines.index, dtype="object")
    )

    keep_mask = pd.Series(False, index=headlines.index)
    unsupported = []

    for item in selected_types:
        selected = item.strip()
        if selected == "News Feeds":
            non_feed_mask = pd.Series(False, index=headlines.index)
            for content_name, hints in CONTENT_TYPE_SOURCE_HINTS.items():
                if content_name == "News Feeds":
                    continue
                hint_mask = pd.Series(False, index=headlines.index)
                for hint in hints:
                    hint_upper = hint.upper()
                    hint_lower = hint.lower()
                    hint_mask = hint_mask | source_series.str.contains(hint_upper, regex=False)
                    hint_mask = hint_mask | story_series.str.contains(hint_lower, regex=False)
                    hint_mask = hint_mask | title_series.str.contains(hint_lower, regex=False)
                non_feed_mask = non_feed_mask | hint_mask
            keep_mask = keep_mask | (~non_feed_mask)
            continue

        if selected in CONTENT_TYPE_SOURCE_HINTS:
            type_mask = pd.Series(False, index=headlines.index)
            for hint in CONTENT_TYPE_SOURCE_HINTS[selected]:
                hint_upper = hint.upper()
                hint_lower = hint.lower()
                type_mask = type_mask | source_series.str.contains(hint_upper, regex=False)
                type_mask = type_mask | story_series.str.contains(hint_lower, regex=False)
                type_mask = type_mask | title_series.str.contains(hint_lower, regex=False)
            keep_mask = keep_mask | type_mask
        else:
            unsupported.append(selected)

    if unsupported:
        log(f"  Unsupported content type filters ignored: {', '.join(unsupported)}")

    filtered = headlines[keep_mask].reset_index(drop=True)
    log(
        f"  Content type filter applied ({len(selected_types)} selected): "
        f"{len(filtered):,}/{len(headlines):,} headlines kept"
    )
    log("  Note: content type mapping is heuristic and may require tuning for your feed taxonomy.")
    return filtered


def build_combined_query(rics: list[str], keywords: list[str], english_only: bool = True) -> str:
    ric_clause = " OR ".join(f"R:{ric}" for ric in rics)
    query_parts = [f"({ric_clause})"]

    if keywords:
        keyword_terms = []
        for keyword in keywords:
            term = keyword.strip()
            if not term:
                continue
            if term.startswith('"') and term.endswith('"'):
                keyword_terms.append(term)
            elif ":" in term:
                keyword_terms.append(term)
            elif " " in term:
                keyword_terms.append(f'"{term}"')
            else:
                keyword_terms.append(term)
        if keyword_terms:
            query_parts.append(f"({' OR '.join(keyword_terms)})")

    full_query = f"({' OR '.join(query_parts)})"
    if english_only:
        full_query = f"{full_query} AND Language:LEN"
    return full_query


def ensure_headline_export_columns(headlines: pd.DataFrame) -> pd.DataFrame:
    if headlines.empty:
        return headlines

    headlines = headlines.copy()
    source_col = find_column(headlines, ["source", "sourceCode", "sourcecode"])
    if source_col and source_col != "source":
        headlines["source"] = headlines[source_col]
    elif "source" not in headlines.columns:
        headlines["source"] = ""

    if "published_at" not in headlines.columns:
        headlines["published_at"] = pd.NaT
    headlines["published_at"] = pd.to_datetime(headlines["published_at"], errors="coerce")
    headlines["published_date"] = headlines["published_at"].dt.strftime("%Y-%m-%d").fillna("")
    headlines["published_time"] = headlines["published_at"].dt.strftime("%H:%M:%S").fillna("")
    return headlines


def fetch_news_for_query(
    query: str,
    search_label: str,
    start: str,
    end: str,
    fetch_stories: bool,
    log,
    session,
    source_codes: list[str] | None = None,
    content_types: list[str] | None = None,
):
    log(f"Searching: {query}")
    headlines = get_all_headlines(query, start, end, log, session)

    if headlines.empty:
        return headlines, pd.DataFrame()

    log_top_source_codes(headlines, log)

    if source_codes:
        source_col = find_column(headlines, ["sourceCode", "sourcecode", "source"])
        if source_col:
            selected_sources = {code.strip().upper() for code in source_codes if code and code.strip()}
            before_count = len(headlines)
            headlines = headlines[
                headlines[source_col].astype(str).str.upper().isin(selected_sources)
            ].reset_index(drop=True)
            log(
                f"  Source filter applied ({len(selected_sources)} codes): "
                f"{len(headlines):,}/{before_count:,} headlines kept"
            )
        else:
            log("  Source filter requested but no source column returned by API.")

    if content_types:
        headlines = apply_content_type_filter(headlines, content_types, log)

    headlines["searched_ric"] = search_label
    headlines = ensure_headline_export_columns(headlines)
    story_col = find_column(headlines, ["storyId", "storyID", "story_id"])
    headline_col = find_column(headlines, ["text", "headline", "title"])
    if headline_col and "headline" not in headlines.columns:
        headlines["headline"] = headlines[headline_col].astype(str)

    stories = []
    if fetch_stories and story_col:
        ids = headlines[story_col].dropna().astype(str).drop_duplicates().tolist()
        log(f"  Retrieving {len(ids):,} unique story texts...")
        for i, story_id in enumerate(ids, start=1):
            try:
                story_response = news.story.Definition(story_id).get_data(session=session)
                story_content = story_response.data.story.content
                story_text = story_content.text if story_content and story_content.text else ""
                if not story_text and story_content and story_content.html:
                    story_text = story_content.html
                stories.append({
                    "storyId": story_id,
                    "searched_ric": search_label,
                    "article_text": normalise_story(story_text),
                    "story_status": "retrieved" if story_text else "empty_response",
                    "story_error": "",
                })
            except Exception as exc:
                stories.append({
                    "storyId": story_id,
                    "searched_ric": search_label,
                    "article_text": "",
                    "story_status": "unavailable_or_not_entitled",
                    "story_error": str(exc)[:1000],
                })
            if i % 25 == 0:
                log(f"    Story requests: {i:,}/{len(ids):,}")
            # Conservative pacing; LSEG's Workspace session limits are shared.
            time.sleep(0.25)
    elif fetch_stories:
        log("  No story ID column was returned; article retrieval skipped.")

    return headlines, pd.DataFrame(stories)


class DownloaderApp:
    def __init__(self, root):
        self.root = root
        self.root.title("LSEG Workspace News Downloader")
        self.root.geometry("900x700")
        self.root.minsize(760, 580)
        self.output_dir = tk.StringVar(value=str(Path.cwd() / "output"))
        self.start_date = tk.StringVar(value=(date.today() - timedelta(days=365)).isoformat())
        self.end_date = tk.StringVar(value=date.today().isoformat())
        self.keywords = tk.StringVar(value="")
        self.source_codes = tk.StringVar(value="")
        self.content_type_vars = {
            option: tk.BooleanVar(value=False)
            for option in CONTENT_TYPE_OPTIONS
        }
        self.fetch_stories = tk.BooleanVar(value=True)
        self.status = tk.StringVar(value="Ready. Start LSEG Workspace and sign in before downloading.")
        self._build()

    def _build(self):
        frame = ttk.Frame(self.root, padding=14)
        frame.pack(fill="both", expand=True)

        ttk.Label(frame, text="LSEG Workspace News Downloader",
                  font=("Segoe UI", 17, "bold")).pack(anchor="w")
        ttk.Label(frame, text="Retrieve English headlines and available story text for multiple RICs.",
                  foreground="#555").pack(anchor="w", pady=(2, 12))

        ttk.Label(frame, text="Company RICs (one per line or comma-separated)").pack(anchor="w")
        self.ric_text = tk.Text(frame, height=5, wrap="word")
        self.ric_text.pack(fill="x", pady=(4, 10))
        self.ric_text.insert("1.0", "NVDA.O\nMSFT.O\nAAPL.O")

        dates = ttk.Frame(frame)
        dates.pack(fill="x", pady=3)
        ttk.Label(dates, text="Start date (YYYY-MM-DD)").pack(side="left")
        ttk.Entry(dates, textvariable=self.start_date, width=14).pack(side="left", padx=(6, 18))
        ttk.Label(dates, text="End date (YYYY-MM-DD)").pack(side="left")
        ttk.Entry(dates, textvariable=self.end_date, width=14).pack(side="left", padx=6)

        ttk.Label(
            frame,
            text="Source codes (optional, comma-separated, e.g. NS:RTRS, NS:PRN)",
        ).pack(anchor="w", pady=(8, 0))
        ttk.Entry(frame, textvariable=self.source_codes).pack(fill="x", pady=(4, 2))

        ttk.Label(
            frame,
            text="Keywords (optional, comma-separated, supports phrases)",
        ).pack(anchor="w", pady=(8, 0))
        ttk.Entry(frame, textvariable=self.keywords).pack(fill="x", pady=(4, 2))

        ttk.Label(frame, text="Content types (optional)").pack(anchor="w", pady=(8, 0))
        content_frame = ttk.Frame(frame)
        content_frame.pack(fill="x", pady=(4, 4))
        for idx, option in enumerate(CONTENT_TYPE_OPTIONS):
            row = idx // 3
            col = idx % 3
            ttk.Checkbutton(
                content_frame,
                text=option,
                variable=self.content_type_vars[option],
            ).grid(row=row, column=col, sticky="w", padx=(0, 18), pady=2)

        ttk.Checkbutton(frame, text="Retrieve full article text where available",
                        variable=self.fetch_stories).pack(anchor="w", pady=8)

        out = ttk.Frame(frame)
        out.pack(fill="x", pady=4)
        ttk.Label(out, text="Output folder").pack(side="left")
        ttk.Entry(out, textvariable=self.output_dir).pack(side="left", fill="x", expand=True, padx=8)
        ttk.Button(out, text="Browse...", command=self.choose_folder).pack(side="left")

        self.run_button = ttk.Button(frame, text="Connect and download news", command=self.start)
        self.run_button.pack(anchor="w", pady=(12, 8))

        ttk.Label(frame, text="Progress log").pack(anchor="w")
        self.log_box = tk.Text(frame, height=19, state="disabled", wrap="word")
        self.log_box.pack(fill="both", expand=True, pady=(4, 8))
        ttk.Label(frame, textvariable=self.status, foreground="#245").pack(anchor="w")

    def choose_folder(self):
        folder = filedialog.askdirectory()
        if folder:
            self.output_dir.set(folder)

    def log(self, message):
        def append():
            self.log_box.configure(state="normal")
            self.log_box.insert("end", message + "\n")
            self.log_box.see("end")
            self.log_box.configure(state="disabled")
        self.root.after(0, append)

    def start(self):
        rics = [x.strip().upper() for x in self.ric_text.get("1.0", "end").replace(",", "\n").splitlines() if x.strip()]
        rics = list(dict.fromkeys(rics))
        if not rics:
            messagebox.showerror("Missing RICs", "Enter at least one company RIC.")
            return
        try:
            start = date.fromisoformat(self.start_date.get().strip())
            end = date.fromisoformat(self.end_date.get().strip())
        except ValueError:
            messagebox.showerror("Invalid dates", "Use YYYY-MM-DD for both dates.")
            return
        if start > end:
            messagebox.showerror("Invalid dates", "Start date must be on or before end date.")
            return
        if (end - start).days > 366:
            messagebox.showerror("Date range too long", "This version limits each run to one year (366 days).")
            return

        source_codes = [
            token.strip().upper()
            for token in self.source_codes.get().replace(";", ",").split(",")
            if token.strip()
        ]
        selected_content_types = [
            option for option, var in self.content_type_vars.items() if bool(var.get())
        ]
        keywords = [
            token.strip()
            for token in self.keywords.get().replace(";", ",").replace("\n", ",").split(",")
            if token.strip()
        ]

        fetch_stories = bool(self.fetch_stories.get())
        self.run_button.configure(state="disabled")
        self.status.set("Downloading...")
        threading.Thread(
            target=self.worker,
            args=(
                rics,
                start.isoformat(),
                end.isoformat(),
                fetch_stories,
                source_codes,
                selected_content_types,
                keywords,
            ),
            daemon=True,
        ).start()

    def worker(self, rics, start, end, fetch_stories, source_codes, selected_content_types, keywords):
        try:
            outdir = Path(self.output_dir.get()).expanduser()
            outdir.mkdir(parents=True, exist_ok=True)

            self.log("Opening LSEG Workspace desktop session...")
            session = ld.open_session()

            headline_frames = []
            story_frames = []
            if source_codes:
                self.log(f"Source codes filter enabled: {', '.join(source_codes)}")
            if selected_content_types:
                self.log(f"Content types selected: {', '.join(selected_content_types)}")
            if keywords:
                self.log(f"Keyword expansion enabled: {', '.join(keywords)}")

            combined_query = build_combined_query(rics, keywords, english_only=True)
            search_label = ", ".join(rics)

            for attempt in range(2):
                try:
                    h, s = fetch_news_for_query(
                        combined_query,
                        search_label,
                        start,
                        end,
                        fetch_stories,
                        self.log,
                        session,
                        source_codes,
                        selected_content_types,
                    )
                    if not h.empty:
                        headline_frames.append(h)
                    if not s.empty:
                        story_frames.append(s)
                    break
                except ValueError as exc:
                    if "Session is not opened" in str(exc) and attempt == 0:
                        self.log("Session closed unexpectedly. Reopening LSEG session and retrying...")
                        session = ld.open_session()
                        continue
                    self.log(f"ERROR for combined query: {exc}")
                    self.log(traceback.format_exc())
                    break
                except Exception as exc:
                    self.log(f"ERROR for combined query: {exc}")
                    self.log(traceback.format_exc())
                    break

            headlines = pd.concat(headline_frames, ignore_index=True) if headline_frames else pd.DataFrame()
            stories = pd.concat(story_frames, ignore_index=True) if story_frames else pd.DataFrame()

            # Remove duplicate story records where the same story matched multiple RICs,
            # but preserve the combined list of RICs that matched it.
            story_col = find_column(headlines, ["storyId", "storyID", "story_id"]) if not headlines.empty else None
            if story_col:
                headlines = headlines.drop_duplicates(subset=[story_col], keep="first")
                if not stories.empty:
                    stories = stories.drop_duplicates(subset=["storyId"], keep="first")

            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            stem = f"lseg_news_{start}_{end}_{stamp}"

            headlines_csv = outdir / f"{stem}_headlines.csv"
            stories_csv = outdir / f"{stem}_articles.csv"

            headlines.to_csv(headlines_csv, index=False, encoding="utf-8-sig")
            stories.to_csv(stories_csv, index=False, encoding="utf-8-sig")

            self.log(f"Completed. Headlines: {len(headlines):,}; story records: {len(stories):,}")
            self.log(f"Saved: {headlines_csv}")
            self.log(f"Saved: {stories_csv}")
            self.root.after(0, lambda: self.status.set("Completed. Check the output folder."))
        except Exception as exc:
            self.log(f"FATAL ERROR: {exc}")
            self.log(traceback.format_exc())
            error_message = str(exc)
            self.root.after(0, lambda: self.status.set("Stopped with an error. See progress log."))
            self.root.after(0, lambda msg=error_message: messagebox.showerror("Download failed", msg))
        finally:
            try:
                ld.close_session()
            except Exception:
                pass
            self.root.after(0, lambda: self.run_button.configure(state="normal"))


if __name__ == "__main__":
    root = tk.Tk()
    app = DownloaderApp(root)
    root.mainloop()
