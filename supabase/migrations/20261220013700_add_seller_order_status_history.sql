create table public.order_status_history (
  id bigint generated always as identity primary key,
  business_id text not null references public.businesses(id) on delete cascade,
  order_id uuid not null references public.orders(id) on delete cascade,
  from_status text check (from_status is null or from_status in ('new','confirmed','rejected','completed','cancelled')),
  to_status text not null check (to_status in ('new','confirmed','rejected','completed','cancelled')),
  actor_user_id uuid,
  changed_at timestamptz not null default now()
);
create index order_status_history_order_idx on public.order_status_history (business_id, order_id, changed_at asc);
alter table public.order_status_history enable row level security;
create policy order_status_history_read_member on public.order_status_history
  for select to authenticated using (public.is_business_member(business_id));
grant select on public.order_status_history to authenticated;
grant all on public.order_status_history to service_role;
grant usage, select on sequence public.order_status_history_id_seq to service_role;

create or replace function public.log_seller_order_status()
returns trigger language plpgsql security definer set search_path = '' as $$
declare
  v_from_status text;
begin
  if tg_op = 'INSERT' then
    v_from_status := null;
  else
    if old.status is not distinct from new.status then return new; end if;
    v_from_status := old.status;
  end if;
  insert into public.order_status_history (
    business_id, order_id, from_status, to_status, actor_user_id
  ) values (
    new.business_id, new.id, v_from_status, new.status, auth.uid()
  );
  return new;
end;
$$;
revoke all on function public.log_seller_order_status() from public, anon, authenticated;
drop trigger if exists orders_log_status_history on public.orders;
create trigger orders_log_status_history
  after insert or update of status on public.orders
  for each row execute function public.log_seller_order_status();