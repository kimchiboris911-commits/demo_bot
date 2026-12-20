-- Seller catalog and customer orders. Keep the existing services/bookings model unchanged.
create table public.listings (
  id uuid primary key default gen_random_uuid(),
  business_id text not null references public.businesses(id) on delete cascade,
  title text not null check (char_length(btrim(title)) between 2 and 120),
  description text not null default '' check (char_length(description) <= 2000),
  price numeric(12,2) not null check (price >= 0),
  stock integer not null default 0 check (stock >= 0),
  image_url text,
  is_active boolean not null default true,
  sort_order integer not null default 0,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index listings_business_active_sort_idx on public.listings (business_id, is_active, sort_order, created_at desc);

create table public.orders (
  id uuid primary key default gen_random_uuid(),
  business_id text not null references public.businesses(id) on delete cascade,
  listing_id uuid references public.listings(id) on delete set null,
  listing_title text not null,
  unit_price numeric(12,2) not null check (unit_price >= 0),
  quantity integer not null check (quantity between 1 and 99),
  total_amount numeric(12,2) not null check (total_amount >= 0),
  customer_name text not null check (char_length(btrim(customer_name)) between 2 and 120),
  customer_phone text not null check (char_length(customer_phone) between 6 and 40),
  customer_username text,
  customer_comment text not null default '' check (char_length(customer_comment) <= 1000),
  fulfillment_method text not null default 'pickup' check (fulfillment_method in ('pickup','delivery')),
  pickup_date date,
  pickup_time time,
  status text not null default 'new' check (status in ('new','confirmed','rejected','completed','cancelled')),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index orders_business_created_idx on public.orders (business_id, created_at desc);
create index orders_business_status_idx on public.orders (business_id, status, created_at desc);

alter table public.listings enable row level security;
alter table public.orders enable row level security;

create policy listings_read_member on public.listings for select to authenticated
  using (public.is_business_member(business_id));
create policy listings_manage_admin on public.listings for all to authenticated
  using (
    public.is_business_admin(business_id)
    and private.is_business_license_active(business_id)
    and exists (select 1 from public.businesses b where b.id = listings.business_id and b.account_type = 'seller')
  )
  with check (
    public.is_business_admin(business_id)
    and private.is_business_license_active(business_id)
    and exists (select 1 from public.businesses b where b.id = listings.business_id and b.account_type = 'seller')
  );
create policy orders_read_member on public.orders for select to authenticated
  using (public.is_business_member(business_id));
create policy orders_update_admin on public.orders for update to authenticated
  using (
    public.is_business_admin(business_id)
    and private.is_business_license_active(business_id)
    and exists (select 1 from public.businesses b where b.id = orders.business_id and b.account_type = 'seller')
  )
  with check (
    public.is_business_admin(business_id)
    and private.is_business_license_active(business_id)
    and exists (select 1 from public.businesses b where b.id = orders.business_id and b.account_type = 'seller')
  );

grant select, insert, update, delete on public.listings to authenticated;
grant select on public.orders to authenticated;
grant update (status, updated_at) on public.orders to authenticated;
grant all on public.listings, public.orders to service_role;

create or replace function public.create_seller_order(
  p_business_id text,
  p_listing_id uuid,
  p_quantity integer,
  p_customer_name text,
  p_customer_phone text,
  p_customer_username text default null,
  p_customer_comment text default '',
  p_fulfillment_method text default 'pickup',
  p_pickup_date date default null,
  p_pickup_time time default null
)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_business public.businesses%rowtype;
  v_listing public.listings%rowtype;
  v_order public.orders%rowtype;
  v_name text;
  v_phone text;
  v_comment text;
  v_method text;
begin
  v_name := btrim(coalesce(p_customer_name, ''));
  v_phone := btrim(coalesce(p_customer_phone, ''));
  v_comment := left(coalesce(p_customer_comment, ''), 1000);
  v_method := coalesce(p_fulfillment_method, 'pickup');

  if p_quantity is null or p_quantity < 1 or p_quantity > 99
     or char_length(v_name) < 2 or char_length(v_name) > 120
     or char_length(v_phone) < 6 or char_length(v_phone) > 40
     or v_method not in ('pickup','delivery')
     or (p_pickup_date is not null and p_pickup_date < current_date) then
    raise exception using errcode = 'P0001', message = 'invalid_seller_order';
  end if;

  select * into v_business from public.businesses where id = p_business_id;
  if not found or v_business.account_type <> 'seller'
     or v_business.license_status <> 'active'
     or (v_business.license_expires_at is not null and v_business.license_expires_at <= now()) then
    raise exception using errcode = 'P0001', message = 'seller_unavailable';
  end if;

  select * into v_listing from public.listings
  where id = p_listing_id and business_id = p_business_id and is_active = true
  for update;
  if not found then raise exception using errcode = 'P0001', message = 'listing_unavailable'; end if;
  if v_listing.stock < p_quantity then raise exception using errcode = 'P0001', message = 'insufficient_stock'; end if;

  update public.listings set stock = stock - p_quantity, updated_at = now() where id = v_listing.id;

  insert into public.orders (
    business_id, listing_id, listing_title, unit_price, quantity, total_amount,
    customer_name, customer_phone, customer_username, customer_comment,
    fulfillment_method, pickup_date, pickup_time, status
  ) values (
    p_business_id, v_listing.id, v_listing.title, v_listing.price,
    p_quantity, v_listing.price * p_quantity, v_name, v_phone,
    nullif(left(coalesce(p_customer_username, ''), 64), ''),
    v_comment, v_method, p_pickup_date, p_pickup_time, 'new'
  ) returning * into v_order;

  return jsonb_build_object(
    'id', v_order.id, 'business_id', v_order.business_id, 'listing_id', v_order.listing_id,
    'listing_title', v_order.listing_title, 'unit_price', v_order.unit_price,
    'quantity', v_order.quantity, 'total_amount', v_order.total_amount,
    'customer_name', v_order.customer_name, 'customer_phone', v_order.customer_phone,
    'customer_comment', v_order.customer_comment, 'fulfillment_method', v_order.fulfillment_method,
    'pickup_date', v_order.pickup_date, 'pickup_time', v_order.pickup_time,
    'status', v_order.status, 'created_at', v_order.created_at
  );
end;
$$;

revoke all on function public.create_seller_order(text, uuid, integer, text, text, text, text, text, date, time) from public, anon, authenticated;
grant execute on function public.create_seller_order(text, uuid, integer, text, text, text, text, text, date, time) to service_role;

create or replace function public.restore_seller_stock_on_order_status()
returns trigger language plpgsql security definer set search_path = '' as $$
begin
  if old.status not in ('rejected','cancelled')
     and new.status in ('rejected','cancelled')
     and old.listing_id is not null then
    update public.listings set stock = stock + old.quantity, updated_at = now()
    where id = old.listing_id and business_id = old.business_id;
  elsif old.status in ('rejected','cancelled')
     and new.status not in ('rejected','cancelled')
     and old.listing_id is not null then
    update public.listings set stock = stock - new.quantity, updated_at = now()
    where id = old.listing_id and business_id = old.business_id and stock >= new.quantity;
    if not found then raise exception using errcode = 'P0001', message = 'insufficient_stock_to_reopen_order'; end if;
  end if;
  new.updated_at := now();
  return new;
end;
$$;
revoke all on function public.restore_seller_stock_on_order_status() from public, anon, authenticated;

drop trigger if exists orders_restore_seller_stock on public.orders;
create trigger orders_restore_seller_stock before update of status on public.orders
  for each row execute function public.restore_seller_stock_on_order_status();

insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('bookingos-listing-images', 'bookingos-listing-images', true, 5242880,
        array['image/jpeg','image/png','image/webp','image/avif']::text[])
on conflict (id) do update set public = excluded.public,
  file_size_limit = excluded.file_size_limit, allowed_mime_types = excluded.allowed_mime_types;

create policy seller_listing_images_insert_admin on storage.objects for insert to authenticated
  with check (
    bucket_id = 'bookingos-listing-images'
    and (storage.foldername(name))[1] is not null
    and public.is_business_admin((storage.foldername(name))[1])
    and private.is_business_license_active((storage.foldername(name))[1])
    and exists (select 1 from public.businesses b where b.id = (storage.foldername(name))[1] and b.account_type = 'seller')
  );
create policy seller_listing_images_delete_admin on storage.objects for delete to authenticated
  using (
    bucket_id = 'bookingos-listing-images'
    and (storage.foldername(name))[1] is not null
    and public.is_business_admin((storage.foldername(name))[1])
    and private.is_business_license_active((storage.foldername(name))[1])
    and exists (select 1 from public.businesses b where b.id = (storage.foldername(name))[1] and b.account_type = 'seller')
  );
