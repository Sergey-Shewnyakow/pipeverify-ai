CREATE TABLE public.orders (
    order_id BIGINT PRIMARY KEY,
    customer_id BIGINT NOT NULL,
    status TEXT NOT NULL
);

CREATE TABLE public.order_items (
    order_id BIGINT NOT NULL REFERENCES public.orders(order_id),
    product TEXT NOT NULL,
    quantity BIGINT NOT NULL,
    unit_price NUMERIC(18, 2) NOT NULL
);

INSERT INTO public.orders (order_id, customer_id, status) VALUES
    (101, 1, 'paid'),
    (102, 2, 'cancelled'),
    (103, 1, 'paid');

INSERT INTO public.order_items (order_id, product, quantity, unit_price) VALUES
    (101, 'phone', 1, 50000.00),
    (101, 'case', 2, 1000.00),
    (102, 'headphones', 1, 5000.00),
    (103, 'keyboard', 1, 3000.00);

CREATE ROLE pipeverify_reader LOGIN PASSWORD 'pipeverify_readonly';
GRANT CONNECT ON DATABASE pipeverify TO pipeverify_reader;
GRANT USAGE ON SCHEMA public TO pipeverify_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO pipeverify_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO pipeverify_reader;
