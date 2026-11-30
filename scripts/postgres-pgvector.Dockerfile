# syntax=docker/dockerfile:1@sha256:bde3983e9c939224420ddaf6b784cc30e09b035a4dea01f581230c50809f372e
#
# Test tooling only: the integration tier's engine, the official postgres:19-alpine
# image (PostgreSQL 19.0) plus pgvector. The Justfile's test-integration recipe is
# the only caller. The image is built and consumed locally and in CI; it is never
# pushed to any registry.
#
# The base digest, the pgvector tag and commit, and the build steps are those of
# groovemap-music/postgres v19.0.0, the image GrooveMap runs. That release is
# published for linux/amd64 only, so the tier builds from the same sources to run
# natively on amd64 and arm64 alike. The commit check fails the build if the tag
# moves. The compiler toolchain is a throwaway virtual package removed within the
# same layer. pgvector is distributed under the PostgreSQL License.
ARG POSTGRES_BASE_IMAGE=postgres:19-alpine@sha256:cac45fb483caee3668946088a1c0532db89d5285c28dbfeac889b4068296e06f

FROM ${POSTGRES_BASE_IMAGE}

ARG PGVECTOR_VERSION=v0.8.7
ARG PGVECTOR_COMMIT=f37c13f68b57d2c3472b2214fbcff699d6d34876

RUN apk add --no-cache --virtual .build-deps git build-base clang21 llvm21 \
    && git clone --depth 1 --branch "${PGVECTOR_VERSION}" https://github.com/pgvector/pgvector.git /tmp/pgvector \
    && test "$(git -C /tmp/pgvector rev-parse HEAD)" = "${PGVECTOR_COMMIT}" \
    && make -C /tmp/pgvector OPTFLAGS="" \
    && make -C /tmp/pgvector install \
    && rm -rf /tmp/pgvector \
    && apk del .build-deps
