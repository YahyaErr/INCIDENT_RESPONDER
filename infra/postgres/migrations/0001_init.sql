create table products (
    id    int primary key,
    name  text not null,
    price numeric(12, 2) not null check (price >= 0)
);

create table stock (
    product_id int primary key references products (id),
    quantity   int not null check (quantity >= 0)
);

create table orders (
    id          bigserial primary key,
    customer_id int not null,
    product_id  int not null references products (id),
    qty         int not null check (qty > 0),
    amount      numeric(12, 2) not null,
    status      text not null check (status in ('pending', 'paid', 'payment_failed')),
    created_at  timestamptz not null default now()
);
create index orders_customer_idx on orders (customer_id);

create table payments (
    id           bigserial primary key,
    order_id     bigint not null references orders (id),
    amount       numeric(12, 2) not null,
    status       text not null check (status in ('paid', 'failed', 'refunded')),
    provider_ref text,
    created_at   timestamptz not null default now()
);
create index payments_order_idx on payments (order_id);

create table notifications (
    id         bigserial primary key,
    order_id   bigint not null references orders (id),
    status     text not null check (status in ('sent')),
    created_at timestamptz not null default now()
);
create index notifications_order_idx on notifications (order_id);
