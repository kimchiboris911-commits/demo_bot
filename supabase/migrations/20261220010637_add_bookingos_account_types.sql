ALTER TABLE public.businesses
  ADD COLUMN IF NOT EXISTS account_type text NOT NULL DEFAULT 'business';

ALTER TABLE public.bookingos_payment_orders
  ADD COLUMN IF NOT EXISTS account_type text NOT NULL DEFAULT 'business';

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conname = 'businesses_account_type_check'
      AND conrelid = 'public.businesses'::regclass
  ) THEN
    ALTER TABLE public.businesses
      ADD CONSTRAINT businesses_account_type_check
      CHECK (account_type IN ('seller', 'business')) NOT VALID;
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conname = 'bookingos_payment_orders_account_type_check'
      AND conrelid = 'public.bookingos_payment_orders'::regclass
  ) THEN
    ALTER TABLE public.bookingos_payment_orders
      ADD CONSTRAINT bookingos_payment_orders_account_type_check
      CHECK (account_type IN ('seller', 'business')) NOT VALID;
  END IF;
END $$;

ALTER TABLE public.businesses
  VALIDATE CONSTRAINT businesses_account_type_check;

ALTER TABLE public.bookingos_payment_orders
  VALIDATE CONSTRAINT bookingos_payment_orders_account_type_check;

COMMENT ON COLUMN public.businesses.account_type IS
  'BookingOS product mode: seller for goods sellers, business for larger service businesses.';
COMMENT ON COLUMN public.bookingos_payment_orders.account_type IS
  'Requested BookingOS product mode: seller or business.';
