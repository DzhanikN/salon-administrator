-- Только изолированная восстановленная БД 0020–0021, до открытия доступа.
BEGIN;
ALTER POLICY lookup ON public.bot_connection TO CURRENT_USER;
ALTER POLICY purge_expired ON public.contact_delivery TO CURRENT_USER;
ALTER POLICY purge_expired ON public.login_session TO CURRENT_USER;
ALTER POLICY purge_expired ON public.guest_session TO CURRENT_USER;
ALTER POLICY purge_expired ON public.account_session TO CURRENT_USER;

-- Даже ready могло уйти после снимка. Не воспроизводим пропущенные сроки.
INSERT INTO public.recovery_boundary VALUES (1,clock_timestamp())
ON CONFLICT (id) DO UPDATE SET restored_at=excluded.restored_at;
UPDATE public.contact_delivery SET state='uncertain',payload=NULL
WHERE state IN ('ready','sending');
ALTER TABLE public.bot_reply NO FORCE ROW LEVEL SECURITY;
UPDATE public.bot_reply SET phase=CASE WHEN sent THEN 'sent' ELSE 'uncertain' END,
    lease=NULL, error='restore'
WHERE phase IN ('ready','leased','sending');
ALTER TABLE public.bot_reply FORCE ROW LEVEL SECURITY;
COMMIT;
