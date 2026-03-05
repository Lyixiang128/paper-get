# RSS Keyword Scanner (No Zotero Plugin)

## Files
- `scan_feeds.py`: Pulls RSS feeds, scores new article titles by keyword weights, writes a daily report.
- `config.yaml`: Feed list and keyword rules.
- `run_scan.bat`: Runs the scanner from this folder (safe for Task Scheduler).
- `state.json`: Auto-generated dedup state (new item tracking across runs).
- `title_translation_cache.json`: Auto-generated title translation cache.
- `today_hits.md`: Auto-generated report for the latest run.
- `today_hits.html`: Auto-generated Chinese web report with clickable links.
  - Includes both matched entries and all fetched entries from this scan (including already recorded items).

## Setup
```powershell
pip install feedparser pyyaml
```

## Run
```powershell
python scan_feeds.py
```

You can run from any working directory. If `--config` is not provided, the script will auto-fallback to `config.yaml` in the script folder.

Use a custom config path:
```powershell
python scan_feeds.py --config my_config.yaml
```

## Windows daily schedule (08:30)
```powershell
schtasks /Create /SC DAILY /TN "paper-scan" /TR "\"G:\yan2_study\lyx_project\mianshang\feed_scanner\run_scan.bat\"" /ST 08:30 /F
```

Delete the scheduled task:
```powershell
schtasks /Delete /TN "paper-scan" /F
```

## Config notes
- `feeds`: RSS URLs to scan.
- `feed_labels`: Optional mapping from feed URL to custom journal display name.
- `keywords`: Weighted keyword map. Higher weight means higher interest score.
- `exclude_keywords`: Title contains any of these => ignored.
- `threshold`: Minimum score to include in report.
- `max_items_per_feed`: Pull this many recent items per feed each run.
- `html_output_file`: HTML report path.
- `open_html_after_scan`: Whether to auto-open HTML in your browser after each scan.
- `enable_title_translation`: Whether to translate titles to Chinese.
- `translation_source_lang`: Source language code (`auto` recommended).
- `translation_target_lang`: Target language code (`zh-CN` for simplified Chinese).
- `translation_timeout_sec`: Timeout for each translation request.
- `translation_cache_file`: Translation cache file path.
- `max_translation_cache_items`: Max cached title translations.
- `max_state_items`: Max stored IDs in dedup state.
- `arxiv_use_api_full_scan`: For `rss.arxiv.org` feeds, use arXiv API instead of RSS window.
- `arxiv_max_items`: Max items to pull from arXiv API per run.
- `arxiv_api_batch_size`: Page size per arXiv API request (1-1000).

## Typical tuning
- Increase `threshold` to reduce noise.
- Add or adjust `keywords` weights as your interests evolve.
- Remove `state.json` if you want to rescan all recent feed items from scratch.
- RSS feeds are rolling windows, not full journal archives. The report now includes per-feed returned counts so you can see this directly.
