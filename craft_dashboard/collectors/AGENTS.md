# collectors/

Fetches issues, pull requests, releases, and forum activity from GitHub,
Launchpad, and Discourse into the database. Runs from cron, never from a
request.

## Contract

- Public API: `collect_*` coroutines called by `scripts/collect_data.py`.
- May import: `models`, `repositories`, `http_retry`, `config`, `settings`.
- Must not import: `routes`, `services`, `templates`. Enforced by import-linter.

## GitHub module layout

`github.py` holds `GitHubCollector` and orchestrates a collection pass. The
concerns it coordinates live in sibling modules:

- `github_graphql.py` — GraphQL queries and pagination.
- `github_rate_limit.py` — API budget checks (`check_rate_limit`) and the
  sleep-or-raise wait policy (`wait_for_rate_limit`).
- `github_reconcile.py` — closing stored open items that left GitHub's open
  set, including the bounded NOT_FOUND lifecycle.
- `github_rest.py` — REST fetches for comments, PR details, closing
  references, and tag comparison.
- `github_adapters.py` — GraphQL nodes presented with the PyGithub read
  interface.
- `github_mapping.py` — API payloads mapped onto `Issue` column values.
- `github_issue_store.py`, `github_release_store.py` — database reads and
  writes. These stage work on the session; only `GitHubCollector` commits.
- `github_releases.py` — release tag and branch selection.

## Invariants

- **A partial run must not advance a watermark.** Watermarks live in
  `collection_watermarks` and are written only on full success, with an
  overlap window subtracted on read. Deriving a watermark from already-stored
  rows loses data silently and permanently.
- **Paginate every connection.** A GraphQL `first: N` without `pageInfo` and a
  cursor silently truncates. Repos exceed 100 tags.
- **Record activity only on real change.** Compare the content hash before
  writing an `IssueActivity` row, or an over-fetch becomes a fake activity
  spike.
- **Reconcile re-checks the standing open set on purpose.** The open pass
  fetches only recently-updated items, so every older open item looks
  "dropped" and is re-queried each pass — that re-check is what delivers the
  10-minute open→closed/merged transition detection. A recurring "reconciling
  N dropped open items" log line with a large N is expected, not a new bug.
  Numbers GitHub cannot resolve (deleted or transferred) have a bounded
  lifecycle: `reconcile_not_found_count` in `metadata_` closes the row after
  three consecutive passes.
- **Never mark work permanently done on a heuristic.** Forum categories are
  persisted as `done`; requiring a streak of confirmations and revalidating
  periodically is what makes a wrong guess recoverable.
- All outbound HTTP retry behaviour comes from `craft_dashboard.http_retry`.

## Tests

```bash
uv run pytest tests/unit/collectors -q
```
