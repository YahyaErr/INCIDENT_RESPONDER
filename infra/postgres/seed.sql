-- Idempotent seed: 200 products, each with 100000 units in stock.
insert into products (id, name, price)
select i, 'Product ' || i, (5 + (i % 50))::numeric(12, 2)
from generate_series(1, 200) as i
on conflict (id) do nothing;

insert into stock (product_id, quantity)
select id, 100000 from products
on conflict (product_id) do nothing;
