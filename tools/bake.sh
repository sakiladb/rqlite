#!/bin/sh
# bake.sh — seed Sakila into an rqlite data dir at image-build time, then
# PROVE the persisted artifact is real before the build is allowed to proceed.
#
# Why a script instead of an inline Dockerfile RUN: the previous inline
# version chained ~15 steps with `&&` and ended with `... wait "$PID" || true`.
# Because `&&`/`||` are equal-precedence and left-associative, that trailing
# `|| true` swallowed failures of the ENTIRE chain before it — including the
# row-count verification. A boot or verify failure under QEMU/CI therefore
# still exited 0, and an empty data dir got COPYed into the published image
# (gh#8). `set -eu` here makes every step fatal, full stop.
#
# Two phases:
#   1. Seed   — boot sakila.db into a fresh node, verify the RUNNING node.
#   2. Gate   — restart a brand-new rqlited from the SAME on-disk dir (exactly
#               what the shipped image does) and verify it serves from the
#               PERSISTED state. This is the check the old build never had:
#               it validates the artifact that actually gets shipped, so an
#               empty/incomplete bake fails the build instead of publishing.

set -eu

DATA_DIR=/staging/sakila-data
SRC=/staging/sakila.db

# Node identity must match the final image's runtime CMD so the baked raft
# state is consistent with how the container starts (-node-id=1, rqlite1).
start_node() {
    rqlited -node-id 1 \
        -http-addr 0.0.0.0:4001 -raft-addr 0.0.0.0:4002 \
        -http-adv-addr rqlite1:4001 -raft-adv-addr rqlite1:4002 \
        "$DATA_DIR" >/tmp/rqlited.log 2>&1 &
    NODE_PID=$!
}

wait_ready() {
    for i in $(seq 1 60); do
        if curl -sf http://localhost:4001/readyz >/dev/null 2>&1; then
            echo "  rqlite ready after ${i}s"
            return 0
        fi
        sleep 1
    done
    echo "ERROR: rqlite did not become ready within 60s" >&2
    cat /tmp/rqlited.log >&2 || true
    return 1
}

# Run one SQL query and fail unless it returns exactly the expected row.
# Strong-consistency read so the result reflects committed raft state, not a
# stale local copy. A failed request leaves $got empty, which fails the match.
assert_query() {
    label=$1
    sql=$2
    want=$3
    got=$(curl -sf -G "http://localhost:4001/db/query?level=strong" --data-urlencode "q=$sql" || true)
    if ! echo "$got" | grep -qF "\"values\":[[$want]]"; then
        echo "ERROR: $label: expected $want, got: ${got:-<no response>}" >&2
        return 1
    fi
    echo "  $label = $want OK"
}

assert_count() {
    assert_query "$1 rows" "SELECT count(*) FROM $1" "$2"
}

# The family contract: exactly 16 tables + 7 views, with data in them. SQLite
# has no schemas, so the namespace is the whole database; sqlite_% names are
# SQLite's own bookkeeping (e.g. sqlite_sequence), not Sakila objects.
verify_all() {
    assert_query "sakila tables,views" \
        "SELECT (SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'), (SELECT count(*) FROM sqlite_master WHERE type = 'view')" \
        16,7
    assert_count actor 200
    assert_count film 1000
    assert_count film_text 1000
    assert_count rental 16044
}

# Poll until the data is queryable, or fail after a bounded wait. Replaces a
# fixed `sleep` after /boot and after each restart: the boot/commit (and, on
# restart, leadership + raft replay) can take longer than a couple of seconds
# under QEMU/CI, so we retry on the actor count rather than guess a duration.
wait_for_data() {
    for i in $(seq 1 30); do
        got=$(curl -sf "http://localhost:4001/db/query?level=strong&q=SELECT+count(*)+FROM+actor" || true)
        if echo "$got" | grep -q '"values":\[\[200\]\]'; then
            return 0
        fi
        sleep 1
    done
    echo "ERROR: actor data not queryable within 30s (last response: ${got:-<none>})" >&2
    return 1
}

stop_node() {
    kill -TERM "$NODE_PID"
    # A TERM'd process exits non-zero; tolerate ONLY the wait, nothing else.
    wait "$NODE_PID" 2>/dev/null || true
    sync
}

mkdir -p "$DATA_DIR"

# ---- Phase 1: seed ----
echo "Phase 1: seeding Sakila from $SRC"
start_node
wait_ready
echo "  booting $SRC..."
curl -sf -XPOST -H 'Transfer-Encoding: chunked' \
    --upload-file "$SRC" \
    http://localhost:4001/boot
echo "  waiting for booted data to be queryable..."
wait_for_data
echo "  verifying running node..."
verify_all
stop_node

# ---- Phase 2: gate — verify the PERSISTED artifact, fresh process ----
# Restart a brand-new rqlited from the baked dir (exactly what the shipped
# image does) and re-assert the object + row counts. Serving the correct counts
# from a cold start IS the proof that the bake persisted: an empty or incomplete dir
# (gh#8) bootstraps a fresh node, verify_all then fails on the missing tables,
# and the build aborts. We deliberately gate on this observable behaviour
# rather than grepping rqlited's startup log for "preexisting node state" —
# that check was redundant with verify_all and brittle across rqlite versions.
echo "Phase 2: verifying persisted artifact (the dir that gets shipped)"
if [ ! -s "$DATA_DIR/db.sqlite" ]; then
    echo "ERROR: $DATA_DIR/db.sqlite is missing or empty after seed" >&2
    ls -la "$DATA_DIR" >&2 || true
    exit 1
fi
start_node
wait_ready
echo "  restarted from baked dir; verifying served data..."
wait_for_data
verify_all
stop_node

chown -R 1000:1000 "$DATA_DIR"
echo "Sakila baked and verified (seeded + persisted-restart)."
ls -la "$DATA_DIR"
