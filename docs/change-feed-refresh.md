# Change-feed refresh notes

Each refresh builds to a unique staged database. A builder holds a per-run lease before creating that file; the next refresh can reclaim a leased orphan only after the builder releases its lease. Files from older, unleased builds require operator inspection before removal. Cleanup errors are logged without changing a completed publication outcome.

Before retrieval gates, the staged database is checkpointed and held in a SQLite read transaction in rollback mode. After the gates pass, the same locked snapshot is copied into the live database using SQLite's transactional backup API. Each retrieval engine holds one read transaction for its lifetime, so a request sees one index revision. If publication returns an uncertain result, the pending journal is retained and recovery checks the live run marker before recording an outcome.

The live database may have SQLite WAL or rollback sidecars while in use. To export a consistent copy of an active index, use SQLite's backup API; copying the main `.db` file alone can omit committed changes. The refresh command runs in its own process and must not be embedded in a process concurrently accessing the destination through another SQLite connection.

Detailed monetary changes are withheld until both historical and current source revisions can be independently identified and checked. A changed URL or an unchanged URL alone cannot establish that historical evidence is still available.
