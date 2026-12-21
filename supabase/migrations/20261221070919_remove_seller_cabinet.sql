begin;

-- Keep existing users and billing history, but consolidate all accounts to the
-- single BookingOS business mode before removing the mode discriminator.
update public.businesses
set account_type = 'business',
    welcome_text = 'Выберите услугу, дату и удобное время — мы будем рады вас видеть.'
where account_type = 'seller';

update public.bookingos_payment_orders
set account_type = 'business'
where account_type = 'seller';

-- Remove seller-only tables from realtime before dropping them.
do $$
begin
  if exists (
    select 1 from pg_publication_tables
    where pubname = 'supabase_realtime' and schemaname = 'public' and tablename = 'listings'
  ) then
    execute 'alter publication supabase_realtime drop table public.listings';
  end if;
  if exists (
    select 1 from pg_publication_tables
    where pubname = 'supabase_realtime' and schemaname = 'public' and tablename = 'orders'
  ) then
    execute 'alter publication supabase_realtime drop table public.orders';
  end if;
end $$;

-- Remove the seller-only image upload policies and empty storage bucket.
drop policy if exists seller_listing_images_insert_admin on storage.objects;
drop policy if exists seller_listing_images_delete_admin on storage.objects;
-- The legacy image bucket was verified empty. Leave the empty bucket in place:
-- Supabase requires bucket removal through the Storage API, not direct SQL.

-- All seller catalog/order tables were verified empty before this migration.
drop table if exists public.order_status_history cascade;
drop table if exists public.orders cascade;
drop table if exists public.listings cascade;

drop function if exists public.create_seller_order(text, uuid, integer, text, text, text, text, text, date, time) cascade;
drop function if exists public.restore_seller_stock_on_order_status() cascade;
drop function if exists public.log_seller_order_status() cascade;

-- The product-mode columns are no longer used by the business-only flow.
alter table public.businesses drop constraint if exists businesses_account_type_check;
alter table public.bookingos_payment_orders drop constraint if exists bookingos_payment_orders_account_type_check;
alter table public.businesses drop column if exists account_type;
alter table public.bookingos_payment_orders drop column if exists account_type;

commit;