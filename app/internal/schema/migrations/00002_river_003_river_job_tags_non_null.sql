-- River's migration 3, from River v0.50.0, as its CLI prints it (see package
-- schema). Generated: don't edit it, regenerate it.
--   go run github.com/riverqueue/river/cmd/river@v0.50.0 migrate-get --version 3 --up
--   go run github.com/riverqueue/river/cmd/river@v0.50.0 migrate-get --version 3 --down

-- +goose Up
-- +goose StatementBegin
-- River main migration 003 [up]
ALTER TABLE river_job ALTER COLUMN tags SET DEFAULT '{}';
UPDATE river_job SET tags = '{}' WHERE tags IS NULL;
ALTER TABLE river_job ALTER COLUMN tags SET NOT NULL;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
-- River main migration 003 [down]
ALTER TABLE river_job
    ALTER COLUMN tags DROP NOT NULL,
    ALTER COLUMN tags DROP DEFAULT;
-- +goose StatementEnd
