-- Add a dedicated expert/creator account mode without changing the existing business booking flow.
ALTER TABLE public.businesses
  DROP CONSTRAINT IF EXISTS businesses_account_type_check;
ALTER TABLE public.businesses
  ADD CONSTRAINT businesses_account_type_check
  CHECK (account_type IN ('seller', 'business', 'creator')) NOT VALID;
ALTER TABLE public.businesses
  VALIDATE CONSTRAINT businesses_account_type_check;

ALTER TABLE public.bookingos_payment_orders
  DROP CONSTRAINT IF EXISTS bookingos_payment_orders_account_type_check;
ALTER TABLE public.bookingos_payment_orders
  ADD CONSTRAINT bookingos_payment_orders_account_type_check
  CHECK (account_type IN ('seller', 'business', 'creator')) NOT VALID;
ALTER TABLE public.bookingos_payment_orders
  VALIDATE CONSTRAINT bookingos_payment_orders_account_type_check;

COMMENT ON COLUMN public.businesses.account_type IS
  'BookingOS product mode: business for service businesses, creator for independent experts/bloggers, seller retained for legacy records.';
COMMENT ON COLUMN public.bookingos_payment_orders.account_type IS
  'Requested BookingOS product mode: business, creator, or seller for legacy records.';
