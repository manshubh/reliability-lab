-- Orders. A client may send the same order more than once (a retry after a
-- timeout, say), so each carries the client's idempotency key, unique, and
-- a hash of what was asked for: a repeat with the same key and the same
-- request gets the order that already exists, and the same key with a
-- different request is refused.
--
-- status is text with a CHECK rather than an enum type: adding a state is
-- then a matter of replacing the constraint, which, unlike adding a value to
-- an enum, can be undone by a down migration.

-- +goose Up
CREATE TABLE orders (
    -- Version 7 UUIDs start with a timestamp, so new orders are added at the
    -- end of the primary key's index rather than all over it.
    id uuid PRIMARY KEY DEFAULT uuidv7(),
    -- A UUID, the usual key, takes 36 characters; 255 leaves room for any
    -- scheme a client uses, and bounds what one header can make the
    -- database store and index.
    idempotency_key text NOT NULL UNIQUE
        CONSTRAINT idempotency_key_length CHECK (char_length(idempotency_key) BETWEEN 1 AND 255),
    -- SHA-256 of the request's item and quantity.
    request_hash bytea NOT NULL CONSTRAINT request_hash_is_sha256 CHECK (length(request_hash) = 32),
    -- No index on item_id: no query finds orders by item, and catalog items
    -- are never deleted, which is when Postgres would need one.
    item_id int NOT NULL REFERENCES catalog_items (id),
    -- A bound, so a mistake can't order millions: 100 of the dearest item
    -- comes to under 10,000.00.
    quantity int NOT NULL CONSTRAINT quantity_in_range CHECK (quantity BETWEEN 1 AND 100),
    -- The item's price times the quantity when the order was placed, so a
    -- later price change doesn't change what the customer owes.
    amount_cents bigint NOT NULL CONSTRAINT amount_is_positive CHECK (amount_cents > 0),
    status text NOT NULL DEFAULT 'pending' CONSTRAINT status_is_known CHECK (status IN ('pending', 'completed')),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    CONSTRAINT completed_when_completed CHECK ((status = 'completed') = (completed_at IS NOT NULL))
);

-- +goose Down
DROP TABLE orders;
