# sweep-mac

Reclaim disk space on macOS. Finds the big, regenerable things (package caches, Docker build
cache, Xcode artifacts, large app caches, and `node_modules`/`.venv`/`target`/`.terraform` in
projects you haven't touched lately), shows what each would free, and clears what you pick.

```bash
uvx --from sweep-mac sweep            # scan: what's reclaimable
uvx --from sweep-mac sweep clean      # pick interactively
```

Or install it: `uv tool install sweep-mac` / `pipx install sweep-mac`, then run `sweep`.

## Usage

```bash
sweep                         # scan
sweep clean                   # choose interactively
sweep clean --safe            # every "safe" cache, one y/N prompt
sweep clean uv npm docker     # by id (prefix match: `docker` = all docker-*)
sweep clean 1 3 5-7           # by row number from the scan table
sweep clean --safe --projects # also remove deps from idle projects
sweep clean --safe -n         # dry run
```

Options: `--root DIR` (repeatable, default `~/Code`), `--days N` (project idle threshold, default 30),
`--min-mb N` (hide anything smaller, default 100).

## Tiers

| tier   | meaning                                                               |
| ------ | --------------------------------------------------------------------- |
| safe   | regenerates on demand (package caches, build caches, logs)            |
| review | fine to clear, but costs a big re-download or loses something small   |
| danger | can destroy data (Docker volumes); cleared only when named explicitly |

Sizes are upper bounds: hardlinked/cloned files (uv, pnpm) can free less. After a real run the
summary reports actual free space before and after.

Where a tool has its own clean command (`uv cache clean`, `brew cleanup`, `pnpm store prune`, ...)
that is used; otherwise the cache directory's contents are removed. Project dependency folders are
deleted outright (no Trash). If Logs/Trash can't be cleared, give your terminal Full Disk Access.
