# syntax=docker/dockerfile:1.6

ARG RQLITE_VERSION=10.11.1

# ---- Builder stage: boot rqlite, seed via /boot, cleanly shut down ----
#
# Pinned to $BUILDPLATFORM so the bake ALWAYS runs on the native build host,
# never under QEMU. rqlited is a full Go server (raft, BoltDB mmap, HTTP); under
# QEMU user-mode emulation it reports ready but then fails to serve queries
# after /boot, so an emulated arm64 bake times out (gh#8 was this failure,
# silently shipped empty by the old `|| true`). The baked data dir is
# architecture-independent — db.sqlite and the raft snapshots are SQLite, and
# raft.db is a little-endian/4K-page BoltDB file readable by both amd64 and
# arm64 — so we bake once here and COPY it into every target image below.
FROM --platform=$BUILDPLATFORM rqlite/rqlite:${RQLITE_VERSION} AS builder

# Cache-bust marker. Bumping this string forces every downstream layer
# to rebuild even when BuildKit's per-instruction hashing matches an
# older cache entry (which happened to v10.0.1 — see commit history).
LABEL build.cachebust="v10.11.1-2026-12-28"

USER root
RUN apk add --no-cache curl

COPY sakila.db /staging/sakila.db
COPY auth.json /staging/auth.json
COPY tools/bake.sh /staging/bake.sh

# Bake into /staging/sakila-data, NOT /rqlite/file/data. The base
# image declares VOLUME /rqlite/file, which means:
#   (a) RUN writes under that path are discarded from the layer
#       (BuildKit/buildx semantics, especially multi-arch); and
#   (b) COPY into a SUBDIR of a VOLUME path is also discarded by
#       BuildKit (verified empirically — produced a 0-byte layer).
# The sibling postgres image works because it COPYs to *exactly*
# the VOLUME path. For us, the cleanest fix is to bypass the
# inherited VOLUME entirely: the final stage COPYs into a brand
# new non-VOLUME path (/var/lib/sakiladb/data) and sets
# DATA_DIR so rqlited reads from there. The /rqlite/file VOLUME
# inherited from the base image is left unused (harmless).
#
# bake.sh seeds the data, then restarts a fresh node from the
# persisted dir and re-verifies (exactly 16 tables + 7 views, and
# row counts) — so an empty/incomplete bake (gh#8) fails the
# build instead of being published. `set -eu`
# inside makes every step fatal.
RUN sh /staging/bake.sh

# ---- Final stage: ship the baked data dir + auth config ----
FROM rqlite/rqlite:${RQLITE_VERSION}

# /var/lib/sakiladb is outside the inherited VOLUME /rqlite/file, so
# the COPY layer persists. DATA_DIR points rqlited (via the base
# image's docker-entrypoint.sh) at the baked location.
COPY --chown=rqlite:rqlite --from=builder /staging/sakila-data /var/lib/sakiladb/data
COPY --chown=rqlite:rqlite --from=builder /staging/auth.json /rqlite/auth.json

# Last line of defence, run once per target platform: the builder verified the
# data, this checks the COPY actually landed it in THIS image (gh#8 shipped an
# empty dir). A file test only — rqlited itself can't be trusted under QEMU.
RUN [ -s /var/lib/sakiladb/data/db.sqlite ] || { echo "ERROR: baked data dir has no Sakila database" >&2; exit 1; }

ENV DATA_DIR=/var/lib/sakiladb/data

EXPOSE 4001 4002

# Family convention: every sakiladb image declares a HEALTHCHECK using its
# engine's native readiness probe. rqlite serves an unauthenticated /readyz (the
# "*" user in auth.json holds the "ready" perm), and busybox wget ships in the
# base image. wget exits non-zero on a non-2xx response, so the container only
# reports healthy once the node is ready to serve.
HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=5 \
    CMD wget -q -O /dev/null http://localhost:4001/readyz || exit 1

CMD ["-auth=/rqlite/auth.json", \
     "-node-id=1", \
     "-http-adv-addr=rqlite1:4001", \
     "-raft-adv-addr=rqlite1:4002"]
