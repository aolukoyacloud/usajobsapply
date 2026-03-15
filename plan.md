# Implementation Plan

- [x] ~~Phase 1: Baseline and safety checks~~
- [x] ~~Phase 2: Harden ignore policy~~
- [x] ~~Phase 3: Add public-safe config examples~~
- [x] ~~Phase 4: Upgrade README for end-user onboarding~~
- [x] ~~Phase 5: Validate release-ready state~~

## Notes

- Git has not been initialized in this folder yet, so release validation used file-based checks rather than staged-diff checks.

## Active Chunk: Parallel Browser Workers

- [x] ~~Add configurable browser concurrency option in runtime config.~~
- [x] ~~Implement parallel job processing with isolated browser workers.~~
- [x] ~~Keep terminal prompts safe when multiple workers are active.~~
- [x] ~~Update docs and config example for new option.~~
- [x] ~~Run syntax/error checks and finalize.~~

## Active Chunk: Tracking and Summary Improvements

- [x] ~~Auto-skip pages where all jobs are already seen, with clear skip notice.~~
- [x] ~~Dedup log entries to latest-per-URL canonical model.~~
- [x] ~~Apply document selection by `document_keywords` with fallback-to-all when no matches.~~
- [x] ~~Add end-of-run summary metrics: seen, queued, applied, remaining-to-apply, skipped breakdown, errors.~~
- [x] ~~Update README and run validation checks.~~
