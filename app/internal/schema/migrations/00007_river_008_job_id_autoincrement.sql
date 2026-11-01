-- River's migration 8, from River v0.50.0, as its CLI prints it (see package
-- schema). Generated: don't edit it, regenerate it.
--   go run github.com/riverqueue/river/cmd/river@v0.50.0 migrate-get --version 8 --up
--   go run github.com/riverqueue/river/cmd/river@v0.50.0 migrate-get --version 8 --down

-- +goose Up
-- +goose StatementBegin
-- River main migration 008 [up]
-- No-op. Postgres sequences already prevent automatically generated job IDs
-- from being reused.
SELECT 1;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
-- River main migration 008 [down]
-- No-op. Postgres sequences already prevent automatically generated job IDs
-- from being reused.
SELECT 1;
-- +goose StatementEnd
