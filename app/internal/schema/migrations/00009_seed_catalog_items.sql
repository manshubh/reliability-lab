-- The demo's catalog: exactly 1,000 items, every value computed from the id,
-- so that every database gets the same catalog, byte for byte, and a test
-- can check it with a checksum. Names join one word from each of three lists
-- of ten, picked by the id's digits, so no two items share a name. Prices
-- lie between 1.99 and 99.99: multiplying the id by a prime and taking the
-- remainder scatters them over that range instead of making them rise with
-- the id, and no two items share a price either.

-- +goose Up
INSERT INTO catalog_items (id, sku, name, price_cents)
SELECT id,
    'SKU-' || lpad(id::text, 4, '0'),
    (ARRAY['Small', 'Large', 'Light', 'Heavy', 'Quiet', 'Bright', 'Smooth', 'Rugged', 'Compact', 'Classic'])[(id - 1) % 10 + 1]
        || ' ' || (ARRAY['steel', 'oak', 'glass', 'linen', 'copper', 'wool', 'bamboo', 'leather', 'ceramic', 'cotton'])[(id - 1) / 10 % 10 + 1]
        || ' ' || (ARRAY['lamp', 'chair', 'mug', 'scarf', 'kettle', 'basket', 'clock', 'bowl', 'notebook', 'bag'])[(id - 1) / 100 + 1],
    199 + id * 7919 % 9801
FROM generate_series(1, 1000) AS id;

-- +goose Down
DELETE FROM catalog_items;
