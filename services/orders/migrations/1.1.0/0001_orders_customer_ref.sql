-- orders 1.1.0: customers are referenced by an opaque customer_ref (step 1: rename).
alter table orders rename column customer_id to customer_ref;
