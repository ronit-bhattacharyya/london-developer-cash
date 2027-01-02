# Change-feed API and refresh semantics

`GET /api/changes` returns the recent records stored in `data/daily_changelog.json`, newest first. If the file is absent, the endpoint returns `{"runs": []}`. Each existing record describes a successful refresh that passed the stage two validation and retrieval gates before publication.

The current diff compares the published index with the previous index. It reports pot coverage additions and removals, plus changes to an authority's compliance status. These are index-level observations: a pot ID does not identify a stable source document revision, and a changed or unchanged URL does not prove what evidence was available in a prior run. Consumers should use the feed to find records that may need review, then check the cited source material before treating a change as a verified historical event.

`remote_events` are populated only when the refresh runs with `--check-remote`. They report HTTP header observations for configured source URLs; they do not fetch or verify a document revision and do not replace the citations and page references stored with indexed records.

The API validates the retrieval database before serving index-backed routes and uses a read-only SQLite transaction for the duration of each request. This keeps one response on one index revision while a refresh publishes a replacement database.
