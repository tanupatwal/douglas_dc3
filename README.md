# Telegram Media & Text Downloader

Downloads **images** (photos & image files), **PDFs**, **text messages**, and **quiz polls** from one or more Telegram channels/groups into local folders using Telethon. Resumable via `manifest.json` so re-running skips already saved items.

## 1. Install dependencies

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## 2. Configure `.env`

1. Get `api_id` and `api_hash` from https://my.telegram.org → **API development tools**.
2. Copy `.env.example` to `.env` and fill in `TELEGRAM_API_ID` and `TELEGRAM_API_HASH`.

## 3. Run

### Interactive mode (arrow-key selector)
Simply run:

```powershell
python download_media.py
```

This lets you:
1. Navigate all joined channels/groups with **Up/Down arrows**, press **Space** to select one or more, and press **Enter** to confirm.
2. Choose what to save (**Images**, **PDFs**, **Text messages & quiz polls**).
3. Enter a **Start date** and **End date** (`YYYY-MM-DD`, local timezone).
4. Pick the exact **output folder** (and whether to create a channel subfolder inside it).

### Direct CLI mode
*(In PowerShell, wrap `@channel` names in quotes so `@` isn't treated as a PowerShell operator.)*
```powershell
# Download images, PDFs, and text from a channel starting 17 Dec 2026
python download_media.py --channel '@Insightssbafcat' --from-date 2026-12-17

# Specify a date range and custom output folder
python download_media.py --channel '@Insightssbafcat' --from-date 2026-12-17 --to-date 2026-12-27 --output output/afcat_dec2026 --flat

# Multiple channels in one run
python download_media.py --channel '@channel1' --channel '@channel2' --from-date 2026-12-17

# Choose specific content types
python download_media.py --channel '@Insightssbafcat' --include image,pdf
python download_media.py --channel '@Insightssbafcat' --only text

# Print all joined channels/groups and exit
python download_media.py --list-dialogs

# Run non-interactively using TELEGRAM_CHANNEL from .env
python download_media.py --use-env
```

## Output layout

```text
output/
  <channel_name>/
    images/         # 000042_2026-12-17_photo.jpg, ...
    pdfs/           # 000105_2026-12-17_notes.pdf, ...
    text/
      messages.md   # readable text, captions, and quiz polls grouped by date
      messages.json # structured JSON for downstream processing
    manifest.json   # index of every saved message for resumability
```
