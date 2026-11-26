-- 0009: store a shadow outcome on each mirrored call.
--
-- Phase 4 watches every signal while live copying continues. It records the
-- fill we would have got, the drift from the trader's published entry, and the
-- simulated P&L under three exit policies once his target-hit announcement
-- arrives. The data lives on the event the call came from, so no new table is
-- needed and a call that was never executed is still measured.

alter table public.mirror_events
    add column if not exists shadow_json jsonb;
