# V1.0 synchronization

- Push to main changing images.txt: incremental against a verified successful full/incremental snapshot.
- Run workflow on main: full (default), incremental, or selected. For selected, supply comma-separated exact entries from images.txt, including architecture options.
- First use or missing/expired/untrusted history: full sync. Each attempted plan is uploaded before registry writes. Intervening failed, cancelled or selected runs with known plans cause conservative reprocessing of affected targets. Unknown intervening history triggers full sync. Selected runs never advance the global baseline.
- No automatic deletion from Aliyun. latest tags only refresh when selected, full, or otherwise pending.
- Serial copies; one active sync job, up to 100 waiting. Stale queued/re-run commits are skipped. Do not re-run pre-V1 workflows after migration: they do not share the lock.
- 30-minute pull and push timeouts, configurable on manual dispatch (1-120 minutes). Temporary errors retry twice after 10/30 seconds; the whole job is capped at 180 minutes. Permanent per-image failures continue; global auth/storage/daemon/cleanup problems stop; any failure fails the run.
- Root/Docker storage must have at least 8 GiB and 10,000 free inodes before/after each image. Existing conditional disk expansion is retained. Cleanup is limited to newly created local references.
- Actions Summary shows plan, image results and elapsed seconds. Artifacts contain public source/relative destination mappings and a SHA-256 destination identity, not credentials. Keep artifacts for baseline and recovery (up to 90 days).
- Validate without touching registries: python3 -m unittest discover -s tests -v. Pull request runs only tests. After migration, first manually run full to establish a baseline; selected is useful for a small live smoke test beforehand.
