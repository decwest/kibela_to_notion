# kibela_to_notion

![alt text](image.png)

Stateful CLI for migrating a Kibela markdown export into a Notion database.

## What It Does

- Reads a Kibela export ZIP that contains `notes/` and `attachments/`
- Creates a new Notion database under a parent page, or imports into an existing data source
- Stores each Kibela note as one database row and imports the note body into that row's page content
- Writes filterable/sortable page properties into database columns
- Rewrites Kibela internal note links to the newly created Notion pages
- Uploads local images, videos, PDFs, and files through Notion's File Upload API
- Stores progress in `.kibela_to_notion_state.json` so reruns can resume safely

## Imported Columns

The script creates or updates these Notion properties:

- `Title`
- `Tags`
- `Groups`
- `Author`
- `Contributors`
- `Created At`
- `Updated At`
- `Imported At`

`Tags` uses Kibela folders, and `Groups` uses Kibela groups. `Created At` comes from Kibela's original `published_at`, so you can sort the imported notes by their original creation time in Notion.

## Requirements

- Python 3.12+
- A Notion internal integration token with:
  - `insert content`
  - `update content`
  - `read content`
- The target parent page or existing database/data source must be shared with that integration

## Install

This repository uses `uv`.

```bash
uv sync
```

## Dry Run

Use dry run first to inspect the export without calling the Notion API:

```bash
uv run python scripts/kibela_to_notion.py \
  --zip data/kibela-keio-takahashi-lab-0.zip \
  --dry-run
```

## Create a New Database and Import

```bash
export NOTION_TOKEN=ntn_your_token_here

uv run python scripts/kibela_to_notion.py \
  --zip data/kibela-keio-takahashi-lab-0.zip \
  --parent-page-id YOUR_NOTION_PARENT_PAGE_ID \
  --database-title "Kibela Import"
```

This creates a new database under the parent page, creates one row per Kibela note, then imports each note body and attachment into the row page.

## Import into an Existing Data Source

```bash
export NOTION_TOKEN=ntn_your_token_here

uv run python scripts/kibela_to_notion.py \
  --zip data/kibela-keio-takahashi-lab-0.zip \
  --data-source-id YOUR_NOTION_DATA_SOURCE_ID
```

Use a dedicated or empty data source if possible. The script updates the schema to include the columns above.

## Useful Flags

- `--note-limit 10` to test on a subset
- `--skip-attachments` to import text only
- `--state-file /path/to/state.json` to override the default resume file
- `--database-description "Imported from Kibela"` to customize the created database description

## Notes

- Kibela group permissions are not migrated. The script imports content and metadata only.
- The importer now expects database/data-source mode. If you have an older state file from the folder-page importer, remove it before rerunning.
- The script uses Notion API version `2026-03-11`.
