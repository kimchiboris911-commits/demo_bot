alter table public.bookingos_payment_orders
  add column if not exists telegram_first_name text,
  add column if not exists telegram_last_name text,
  add column if not exists manager_notified_at timestamptz,
  add column if not exists manager_decided_by bigint;

create index if not exists bookingos_payment_orders_pending_created_idx
  on public.bookingos_payment_orders (created_at desc)
  where status = 'pending';

-- Expire legacy transfer/receipt orders before using pending for manager-reviewed applications.
update public.bookingos_payment_orders
set status = 'expired'
where status = 'pending';
