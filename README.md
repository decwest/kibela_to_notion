# kibela_to_notion

Stateful CLI for migrating a Kibela markdown export into Notion.

## What It Does

- Reads a Kibela export ZIP that contains `notes/` and `attachments/`
- Creates a page tree under a Notion parent page
- Rebuilds folder hierarchy from the first Kibela folder when available
- Rewrites Kibela internal note links to the newly created Notion pages
- Uploads local images, videos, PDFs, and files through Notion's File Upload API
- Stores progress in `.kibela_to_notion_state.json` so reruns can resume safely

## Requirements

- Python 3.12+
- A Notion internal integration token with:
  - `insert_content`
  - `update_content`
  - `read_content`
- The target parent page must be shared with that integration

## Install

This repository uses `uv`.

```bash
uv sync
```

## Dry Run

Use dry run first to inspect the export without calling Notion:

```bash
uv run python scripts/kibela_to_notion.py \
  --zip data/kibela-keio-takahashi-lab-0.zip \
  --dry-run
```

## Migrate

```bash
export NOTION_TOKEN=ntn_your_token_here

uv run python scripts/kibela_to_notion.py \
  --zip data/kibela-keio-takahashi-lab-0.zip \
  --parent-page-id YOUR_NOTION_PARENT_PAGE_ID
```

Useful flags:

- `--note-limit 10` to test on a subset
- `--flat` to skip folder-page creation and import all notes directly under the parent page
- `--skip-attachments` to import text only
- `--state-file /path/to/state.json` to override the default resume file

## Notes

- Kibela group permissions are not migrated. Only page content and folder organization are reproduced.
- When a note belongs to multiple Kibela folders, the first folder is used as the Notion location. All folders are still recorded in the imported metadata section.
- The script uses Notion API version `2026-03-11`.
