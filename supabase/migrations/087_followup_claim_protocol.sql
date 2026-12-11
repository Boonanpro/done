-- Old Dan installations can still see the same queue. They may enqueue work,
-- but must not take it away from the active scheduler. During a rolling upgrade
-- the gate closes on the shared poller's first successful versioned claim.
CREATE SCHEMA IF NOT EXISTS private;
CREATE TABLE IF NOT EXISTS private.followup_claim_cutover (
    enabled boolean PRIMARY KEY CHECK (enabled)
);
REVOKE ALL ON private.followup_claim_cutover FROM PUBLIC, anon, authenticated;

ALTER TABLE public.pending_followups ADD COLUMN IF NOT EXISTS claim_source text;

CREATE OR REPLACE FUNCTION private.require_followup_claim_source()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
    IF OLD.status = 'pending' AND NEW.status = 'firing' THEN
        IF NEW.claim_source = 'shared_poller' THEN
            INSERT INTO private.followup_claim_cutover VALUES (true) ON CONFLICT DO NOTHING;
        ELSIF NEW.claim_source IS DISTINCT FROM 'direct'
              AND EXISTS (SELECT FROM private.followup_claim_cutover WHERE enabled) THEN
            RAISE EXCEPTION 'This worker cannot claim scheduled work';
        END IF;
        IF NEW.claim_source IN ('shared_poller', 'direct') THEN
            NEW.claim_source := 'owned';
        END IF;
    ELSIF NEW.status = 'pending' THEN
        -- A legacy poller's stale-work sweep must not release a live primary claim.
        IF OLD.status = 'firing' AND OLD.claim_source = 'owned'
              AND NEW.claim_source IS DISTINCT FROM 'direct' THEN
            RAISE EXCEPTION 'This worker cannot release scheduled work';
        END IF;
        NEW.claim_source := NULL;
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION private.require_followup_claim_source() FROM PUBLIC, anon, authenticated;

DROP TRIGGER IF EXISTS followup_claim_source ON public.pending_followups;
CREATE TRIGGER followup_claim_source
BEFORE UPDATE OF status ON public.pending_followups
FOR EACH ROW
EXECUTE FUNCTION private.require_followup_claim_source();
NOTIFY pgrst, 'reload schema';
