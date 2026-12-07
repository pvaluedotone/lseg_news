# LSEG Workspace News Downloader

A Windows desktop application for collecting LSEG Workspace news for multiple company RICs.

## Features

- Multiple RICs, entered one per line or comma-separated
- Date range limited to one year per run
- Cursor-based headline pagination (100 headlines per page)
- Full story text retrieval for each unique story ID, when available under the user's entitlement
- Preserves headline response fields and metadata returned by LSEG
- Exports separate headline and article CSV files
- Runs retrieval in a background thread so the interface remains responsive

## Requirements

- Windows 10/11
- LSEG Workspace installed, running, and logged in on the same computer
- Active LSEG/Refinitiv Workspace subscription with access to the required news content
- Your Workspace account must be entitled to the relevant News API content and story text
- Python 3.10 or later (use a version supported by the installed LSEG Data Library)

## Installation (PowerShell)

```powershell
mkdir lseg-news-downloader
cd LSEG_News_Downloader

py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1

python -m pip install --upgrade pip
pip install -r requirements.txt
```

If PowerShell blocks activation:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
```

## LSEG Workspace configuration

1. Open LSEG Workspace Desktop and sign in with your Workspace account credentials.
2. Run this downloader on the same Windows computer.
3. The application calls `ld.open_session()` and uses the existing desktop login. For the Workspace Desktop session, LSEG's Quick Start says no additional login credentials are required.
4. You do not need to put a username, password, or App Key into this project for the normal desktop-session workflow.

If your account is not entitled to the selected feeds/sources, headlines or story text may be empty or unavailable even when the app runs successfully.

If your organisation has a customised LSEG configuration, follow its local Workspace/Data Library setup instructions. Do not put passwords or secrets into the Python source code.

## Run

```powershell
python news_downloader.py
```

Enter RICs such as:

```text
NVDA.O
MSFT.O
AAPL.O
```

Set the date range, optionally enter source codes (comma-separated, e.g. `NS:RTRS, NS:PRN`), optionally enter keywords, optionally tick content type checkboxes, choose an output folder, and click **Connect and download news**.

## Output

The app creates two timestamped files:

- `*_headlines.csv`
- `*_articles.csv`

Headline columns are whatever LSEG returns, plus `searched_ric`. The app also creates a normalised `headline` column if a headline/text field is present.

The headline export includes explicit `published_date`, `published_time`, and `source` columns.

If source codes are provided in the UI, the app filters headlines to those `sourceCode` values after retrieval.

If keywords are provided in the UI, the app builds one combined query across all entered RICs plus keywords.

If content types are selected in the UI, the app applies additional filtering using headline fields (`sourceCode`, `storyId`, `headline`). This mapping is heuristic and can be tuned in `CONTENT_TYPE_SOURCE_HINTS` inside `news_downloader.py`.

Article file columns:

- `storyId`
- `searched_ric`
- `article_text`
- `story_status`
- `story_error`

A story error is retained rather than silently dropping a headline. Empty or restricted stories may be unavailable even when their headline is returned.

## Important limitations and research notes

- The standard LSEG Workspace news headlines service is documented as having approximately 15 months of headline history, so a one-year window is within that documented window. Actual availability remains entitlement- and service-dependent.
- The news endpoint can cap responses at around 100 headlines per request window. The application uses adaptive sub-chunking (split windows when a window reaches the cap) to reduce truncation risk across the selected date range.
- Full story retrieval is one story per request and can take time for large news collections. Requests are deliberately paced.
- A story body may be unavailable because of source restrictions, entitlement, or missing content. Check `story_status` and `story_error`.
- News Monitor and API query syntax should match. The current default builds a combined query of all entered `R:<RIC>` values (plus optional keywords) and applies `Language:LEN`.
- The application does not bypass LSEG access controls. Check your LSEG agreement before using, storing, or sharing retrieved news. LSEG describes Workspace news access as intended for individual users and subject to restrictions on redistribution and server-side use.
- Test with one RIC and a short date range first. Compare a few results against News Monitor before running a large collection.

## Troubleshooting

**Session cannot open**
- Confirm Workspace is running and logged in on the same computer.
- Confirm your App Key and desktop-session configuration are correct.
- Check LSEG's current Data Library Quick Start and installed package compatibility.

**No headlines returned**
- Check the RIC in News Monitor.
- Try removing `AND Language:LEN` in `fetch_company_news()` if you need all languages.
- Confirm your date range and news entitlements.

**Headline export exists but article text is empty**
- Check `story_status` and `story_error`.
- Some sources provide headline metadata without retrievable full text.
- Ask your LSEG account representative whether full story text is included in your subscription.

## Official documentation

- LSEG Data Library for Python Quick Start:
  https://developers.lseg.com/en/api-catalog/lseg-data-platform/lseg-data-library-for-python/quick-start
- LSEG news pagination article:
  https://developers.lseg.com/en/article-catalog/article/lseg-data-library-for-python--news-pagination
- LSEG news sentiment example (headline and story retrieval):
  https://developers.lseg.com/en/article-catalog/article/introduction-to-news-sentiment-analysis-with-data-library
