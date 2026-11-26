-- 0008: let the ledger store a target-hit announcement.
--
-- The pipeline now recognises "Tp 1 hit, +50 pip" as an exit announcement for a
-- trade it is already managing, instead of discarding it as a recap. Without
-- this status in the CHECK constraint, Postgres would reject the row with a
-- 400, the event would never be claimed, and the listener would retry it below
-- the cursor forever - the same silent hole that 0006 closed for 'stale'.
--
-- The full constraint is restated rather than patched: 0001 used
-- "create table if not exists", so a database that predates it may carry a
-- different version of the constraint. Dropping by name first makes this
-- correct in both cases.

alter table public.mirror_events
    drop constraint if exists mirror_events_status_valid;

alter table public.mirror_events
    add constraint mirror_events_status_valid check (
        status in (
            'paper_intent',
            'ignored',
            'manual_review',
            'blocked',
            'stale',
            'skipped_minimum_lot',
            'duplicate',
            'conflict',
            'exit_announcement'
        )
    );
