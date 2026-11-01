-- The catalog: what an order can be for. Prices are in cents, as integers, so
-- no amount is ever rounded.

-- +goose Up
CREATE TABLE catalog_items (
    id int PRIMARY KEY,
    sku text NOT NULL UNIQUE,
    name text NOT NULL,
    price_cents int NOT NULL CONSTRAINT price_is_positive CHECK (price_cents > 0)
);

-- +goose Down
DROP TABLE catalog_items;
