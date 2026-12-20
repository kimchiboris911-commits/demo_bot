create or replace function public.restore_seller_stock_on_order_status()
returns trigger language plpgsql security definer set search_path = '' as $$
begin
  if old.status = 'completed' and new.status <> 'completed' then
    raise exception using errcode = 'P0001', message = 'completed_order_is_final';
  end if;

  if old.status not in ('rejected','cancelled')
     and new.status in ('rejected','cancelled')
     and old.listing_id is not null then
    update public.listings
    set stock = stock + old.quantity, updated_at = now()
    where id = old.listing_id and business_id = old.business_id;
  elsif old.status in ('rejected','cancelled')
     and new.status not in ('rejected','cancelled')
     and old.listing_id is not null then
    update public.listings
    set stock = stock - new.quantity, updated_at = now()
    where id = old.listing_id
      and business_id = old.business_id
      and stock >= new.quantity;
    if not found then
      raise exception using errcode = 'P0001', message = 'insufficient_stock_to_reopen_order';
    end if;
  end if;
  new.updated_at := now();
  return new;
end;
$$;