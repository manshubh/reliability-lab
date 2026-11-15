# The alert sink's image. tools/alert-sink/image.sh builds it, with tools/ as
# the build context: the uv workspace, and its one lockfile, start there.
# Dockerfile.dockerignore lets in only the files this image needs, so a change
# to another tool's code doesn't rebuild it.

# Both stages start from the same image, because a virtual environment only
# works with the Python it was made for. The version is the one in .mise.toml.
FROM docker.io/library/python:3.14.6-slim-trixie@sha256:7bec7ddcddeff7975d6ba9b4be7dd6f6b2f55e7491539145e2978f7f97ce9144 AS build
# What changes least comes first, so that a change to the source reuses the
# layers above it. uv's version is the one in .mise.toml too.
COPY --from=ghcr.io/astral-sh/uv:0.12.9@sha256:8b940d3a9d65bed080436972241af2e21c84b5e8c9193f7014ed71479ee795ff /uv /usr/local/bin/uv
WORKDIR /tools
COPY pyproject.toml uv.lock ./
COPY alert-sink ./alert-sink
# --frozen installs what uv.lock says. --locked would also check that the
# lockfile is up to date, which takes every other tool's pyproject.toml, and
# `make lint` does that already. The sink has no dependencies and uv builds
# it with its own backend, so nothing is downloaded: --network=none makes
# sure of it.
RUN --network=none UV_PROJECT_ENVIRONMENT=/app uv sync --frozen --no-dev --no-editable --package alert-sink

# Only the virtual environment moves on: no uv, no lockfile, no cache.
FROM docker.io/library/python:3.14.6-slim-trixie@sha256:7bec7ddcddeff7975d6ba9b4be7dd6f6b2f55e7491539145e2978f7f97ce9144
COPY --from=build /app /app
# By number, so that Kubernetes can tell it isn't root (runAsNonRoot).
USER 65532:65532
ENTRYPOINT ["/app/bin/alert-sink"]
