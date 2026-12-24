"""Native identity (ADR 0009): catalog items, artifacts, owned copies, provider aliases and their history."""

from __future__ import annotations


_IDENTITY_TABLES: list[tuple[str, str]] = [
    # ------------------------------------------------------------------
    # Native identity (ADR 0009)
    #
    # GrooveMap mints its own UUID version 7 identifiers for five entities and
    # demotes every provider identifier to evidence in `provider_aliases`.
    # PostgreSQL 18 or newer is required, so `uuidv7()` is a standard facility and no
    # application-side identifier library is introduced.  These tables are
    # declared after `users`, `user_collections`, and `user_wantlists` because
    # they reference them.
    # ------------------------------------------------------------------
    (
        "catalog_items table",
        """
        CREATE TABLE IF NOT EXISTS catalog_items (
            id         UUID PRIMARY KEY DEFAULT uuidv7(),
            kind       TEXT NOT NULL CHECK (kind IN ('release', 'master', 'artist', 'label')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
    ),
    (
        "artifacts table",
        """
        CREATE TABLE IF NOT EXISTS artifacts (
            id         UUID PRIMARY KEY DEFAULT uuidv7(),
            item_id    UUID NOT NULL REFERENCES catalog_items(id),
            created_by UUID REFERENCES users(id),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
    ),
    # Every artifact on one catalog item.  The native-id merge (ADR 0009's
    # 2026-09-25 amendment) re-points an artifact on a superseded item to its
    # survivor, and catalog-api's dependents guard probes for one first, so the
    # reverse walk from an item must not be a sequential scan.
    (
        "idx_artifacts_item_id",
        "CREATE INDEX IF NOT EXISTS idx_artifacts_item_id ON artifacts (item_id)",
    ),
    # owned_copies makes the physical copy first class: it exists because a user
    # says it does, not because a provider listed it.  `collection_row_id` is the
    # optional back-link to the provider-keyed collection row, set to NULL rather
    # than cascading so the copy survives a collection resync.
    (
        "owned_copies table",
        """
        CREATE TABLE IF NOT EXISTS owned_copies (
            id                UUID PRIMARY KEY DEFAULT uuidv7(),
            user_id           UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            artifact_id       UUID REFERENCES artifacts(id),
            item_id           UUID NOT NULL REFERENCES catalog_items(id),
            collection_row_id UUID REFERENCES user_collections(id) ON DELETE SET NULL,
            acquired_at       TIMESTAMPTZ,
            created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
    ),
    (
        "idx_owned_copies_user_id",
        "CREATE INDEX IF NOT EXISTS idx_owned_copies_user_id ON owned_copies (user_id)",
    ),
    # At most one owned copy per collection row.  `collection_row_id` is nullable
    # and NULLs must stay distinct, so the uniqueness is a partial index rather
    # than a table constraint.
    (
        "idx_owned_copies_collection_row_id",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_owned_copies_collection_row_id ON owned_copies (collection_row_id) WHERE collection_row_id IS NOT NULL",
    ),
    # The same reverse walk as idx_artifacts_item_id, for the same guard and the
    # same merge re-point.
    (
        "idx_owned_copies_item_id",
        "CREATE INDEX IF NOT EXISTS idx_owned_copies_item_id ON owned_copies (item_id)",
    ),
    (
        "collection_snapshots table",
        """
        CREATE TABLE IF NOT EXISTS collection_snapshots (
            id           UUID PRIMARY KEY DEFAULT uuidv7(),
            user_id      UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            taken_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            content_hash BYTEA NOT NULL,
            item_count   INTEGER NOT NULL,
            copy_ids     UUID[] NOT NULL
        )
        """,
    ),
    (
        "idx_collection_snapshots_user_taken_at",
        "CREATE INDEX IF NOT EXISTS idx_collection_snapshots_user_taken_at ON collection_snapshots (user_id, taken_at DESC)",
    ),
    # observations are user-captured evidence about a copy or an edition — a
    # matrix inscription, a grading, a purchase price — so at least one of the
    # two subjects must be present for the row to mean anything.
    (
        "observations table",
        """
        CREATE TABLE IF NOT EXISTS observations (
            id            UUID PRIMARY KEY DEFAULT uuidv7(),
            user_id       UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            owned_copy_id UUID REFERENCES owned_copies(id) ON DELETE CASCADE,
            artifact_id   UUID REFERENCES artifacts(id),
            kind          TEXT NOT NULL,
            value         TEXT NOT NULL,
            source        TEXT NOT NULL,
            confidence    REAL,
            observed_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT observations_subject_present CHECK (owned_copy_id IS NOT NULL OR artifact_id IS NOT NULL)
        )
        """,
    ),
    (
        "idx_observations_user_id",
        "CREATE INDEX IF NOT EXISTS idx_observations_user_id ON observations (user_id)",
    ),
    (
        "idx_observations_artifact_kind",
        "CREATE INDEX IF NOT EXISTS idx_observations_artifact_kind ON observations (artifact_id, kind)",
    ),
    # observations.owned_copy_id is a cascading foreign key: without an index a
    # delete of an owned copy scans every observation, and a copy's own
    # observations have no lookup path.
    (
        "idx_observations_owned_copy_id",
        "CREATE INDEX IF NOT EXISTS idx_observations_owned_copy_id ON observations (owned_copy_id)",
    ),
    # provider_aliases maps every external namespace — Discogs, MusicBrainz,
    # Wikidata, barcodes, catalogue numbers, ISRCs, matrix inscriptions — onto a
    # native id, with a validity interval so a provider merge or split is a new
    # row rather than an in-place rewrite.
    (
        "provider_aliases table",
        """
        CREATE TABLE IF NOT EXISTS provider_aliases (
            id          UUID PRIMARY KEY DEFAULT uuidv7(),
            provider    TEXT NOT NULL,
            entity_kind TEXT NOT NULL,
            external_id TEXT NOT NULL,
            native_id   UUID NOT NULL,
            valid_from  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            valid_to    TIMESTAMPTZ,
            confidence  REAL NOT NULL DEFAULT 1.0,
            source      TEXT NOT NULL DEFAULT 'catalog',
            asserted_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
    ),
    # The lookup-or-create key.  Uniqueness holds only over the currently valid
    # row, which is what makes a concurrent SELECT / INSERT ... ON CONFLICT DO
    # NOTHING / re-SELECT converge on one native id under any number of writers.
    (
        "idx_provider_aliases_provider_entity_kind_external_id",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_provider_aliases_provider_entity_kind_external_id "
        "ON provider_aliases (provider, entity_kind, external_id) WHERE valid_to IS NULL",
    ),
    (
        "idx_provider_aliases_native_id",
        "CREATE INDEX IF NOT EXISTS idx_provider_aliases_native_id ON provider_aliases (native_id)",
    ),
    # ------------------------------------------------------------------
    # Superseded catalog items (ADR 0009, 2026-09-25 amendment)
    #
    # When two native catalog items turn out to be one — an edition promotion
    # or a catalog re-attachment under ADR 0014 — the superseded item keeps its
    # `catalog_items` row, kind, and id, and a supersession row records that it
    # now resolves to the survivor.  This repository declares the shape only:
    # catalog-api writes every row, inside the ADR 0014 transaction that moves
    # the aliases, and enforces there that both items share a kind.  Declared
    # after `provider_aliases` because every object here references
    # `catalog_items` or `users`.
    # ------------------------------------------------------------------
    #
    # `cause` is closed at the two ADR 0014 causes; another joins only by
    # amendment.  `decision_ref` names what authorized the row — the `matching`
    # decision row for a promotion, the `admin_audit_log` entry for a
    # re-attachment run — so it is a bare UUID read against `cause`, not a
    # foreign key: it points at one of two tables, and `matching` is not built.
    #
    # Resolution is always one hop.  When B, which survives A, is superseded
    # into C, the writer closes A → B and opens A → C with `via_id` naming the
    # B → C row, so a revert of B → C can find and re-open exactly the rows it
    # compressed.  The writer also refuses a row whose two ids are equal; the
    # CHECK below makes that refusal the database's as well, since it needs no
    # other row to decide.
    (
        "catalog_item_supersessions table",
        """
        CREATE TABLE IF NOT EXISTS catalog_item_supersessions (
            id            UUID PRIMARY KEY DEFAULT uuidv7(),
            superseded_id UUID NOT NULL REFERENCES catalog_items(id),
            survivor_id   UUID NOT NULL REFERENCES catalog_items(id),
            cause         TEXT NOT NULL CHECK (cause IN ('edition_promotion', 'catalog_reattachment')),
            decision_ref  UUID NOT NULL,
            valid_from    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            valid_to      TIMESTAMPTZ,
            via_id        UUID REFERENCES catalog_item_supersessions(id),
            CONSTRAINT catalog_item_supersessions_distinct_items CHECK (superseded_id <> survivor_id)
        )
        """,
    ),
    # At most one current survivor per item, exactly as provider_aliases admits
    # at most one current native id per external id: history is kept by closing
    # rows, never by rewriting them.  It is also the one index probe resolution
    # costs.
    (
        "idx_catalog_item_supersessions_superseded_id",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_catalog_item_supersessions_superseded_id "
        "ON catalog_item_supersessions (superseded_id) WHERE valid_to IS NULL",
    ),
    # Chain compression finds every open row whose survivor is the item now
    # being superseded, and history reads walk the same column backwards.
    (
        "idx_catalog_item_supersessions_survivor_id",
        "CREATE INDEX IF NOT EXISTS idx_catalog_item_supersessions_survivor_id ON catalog_item_supersessions (survivor_id)",
    ),
    # A revert closes every open row whose `via_id` is the reverted row.  Most
    # rows carry no `via_id`, so the index skips them.
    (
        "idx_catalog_item_supersessions_via_id",
        "CREATE INDEX IF NOT EXISTS idx_catalog_item_supersessions_via_id ON catalog_item_supersessions (via_id) WHERE via_id IS NOT NULL",
    ),
    # The move ledger: one row per asserted reference a merge re-pointed, so a
    # revert moves back exactly the rows the merge moved and never a row created
    # against the survivor afterwards.  `from_item_id` and `to_item_id` record
    # what the row pointed at before and after; a revert moves a row back only
    # while it still points at `to_item_id`.  The alias-table caches are not
    # ledgered, because the alias table can always reproduce them.
    #
    # `user_id` is the owning user (an owned copy's `user_id`, an artifact's
    # `created_by`), so the ledger is personal data: the erasure procedure
    # deletes a user's rows by it and export includes them.  It is NULL only for
    # an artifact no user created, and deleting the user cascades here as it
    # does for every other user-owned table.  `row_id` names a row in one of two
    # tables, so it carries no foreign key; the owned copy or artifact itself is
    # never deleted by a merge.  The unique key admits a row once per merge, and
    # its leading column is what a revert's lookup by supersession probes.
    (
        "catalog_item_moves table",
        """
        CREATE TABLE IF NOT EXISTS catalog_item_moves (
            id              UUID PRIMARY KEY DEFAULT uuidv7(),
            supersession_id UUID NOT NULL REFERENCES catalog_item_supersessions(id),
            table_name      TEXT NOT NULL CHECK (table_name IN ('artifacts', 'owned_copies')),
            row_id          UUID NOT NULL,
            from_item_id    UUID NOT NULL REFERENCES catalog_items(id),
            to_item_id      UUID NOT NULL REFERENCES catalog_items(id),
            user_id         UUID REFERENCES users(id) ON DELETE CASCADE,
            moved_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT catalog_item_moves_supersession_row_key UNIQUE (supersession_id, table_name, row_id)
        )
        """,
    ),
    # common.identity deletes orphaned catalog_items, and each delete checks both
    # item columns here for a ledger row that still names the item; without an
    # index that check scans the whole ledger once per deleted item.
    (
        "idx_catalog_item_moves_from_item_id",
        "CREATE INDEX IF NOT EXISTS idx_catalog_item_moves_from_item_id ON catalog_item_moves (from_item_id)",
    ),
    (
        "idx_catalog_item_moves_to_item_id",
        "CREATE INDEX IF NOT EXISTS idx_catalog_item_moves_to_item_id ON catalog_item_moves (to_item_id)",
    ),
    (
        "idx_catalog_item_moves_user_id",
        "CREATE INDEX IF NOT EXISTS idx_catalog_item_moves_user_id ON catalog_item_moves (user_id)",
    ),
    # The published one-hop resolution: the current survivor of NATIVE_ID, or
    # NATIVE_ID itself when it is not currently superseded.  A function rather
    # than a view because resolution is defined for any native id, not only for
    # ids with a `catalog_items` row: `activity.impressions.item_id` and the
    # outcome endpoint record ids verbatim, and a view keyed on `catalog_items`
    # would drop an id it does not know or push the COALESCE back into every
    # reader, which is the rewrite publishing it once exists to prevent.  It is
    # one probe of the partial unique index above per call, point-wise for an
    # endpoint and per row in an analytics join over impressions.  EXECUTE is
    # granted to PUBLIC by default, and analytics-engine reads `activity` as the
    # same login that owns these tables, so no grant is declared.
    (
        "resolve_catalog_item function",
        """
        CREATE OR REPLACE FUNCTION public.resolve_catalog_item(native_id UUID)
        RETURNS UUID
        LANGUAGE sql
        STABLE
        STRICT
        PARALLEL SAFE
        AS $resolve_catalog_item$
            SELECT COALESCE(
                (
                    SELECT supersession.survivor_id
                    FROM public.catalog_item_supersessions AS supersession
                    WHERE supersession.superseded_id = native_id
                      AND supersession.valid_to IS NULL
                ),
                native_id
            )
        $resolve_catalog_item$
        """,
    ),
    # The Identity Ledger's dated link history: one row per change of a
    # MusicBrainz row's Discogs link.  `provider_aliases` and
    # `catalog_item_supersessions` stamp NOW() at write time, so neither can say
    # when a link changed.  Two writers fill this table and `dated_from` keeps
    # them apart: the one-time backfill from the MusicBrainz full export dates an
    # event by the row-id creation bound, which belongs to an older, since
    # replaced link for about 9% of rows, so it reads "dated from the
    # MusicBrainz full export"; the live load dates an event by its own
    # transaction.  `entity_kind` takes the values `provider_aliases` uses for
    # MusicBrainz rows (`artist`, `label`, `master`, `release`) and
    # `external_id` is the MBID as text, as it is there.  The Discogs ids are
    # BIGINT, the type of the `musicbrainz.*.discogs_*_id` columns.
    # `decision_ref` names the backfill run's `admin_audit_log` entry, so it is a
    # bare UUID and NULL for a load row.  No user data is stored.
    #
    # The CHECKs are closed at the one provider, the three events and the two
    # provenances; another joins only by amendment.  The before and after ids
    # must match the event: a link added has nothing before it, a link removed
    # nothing after it, and a link changed has both and they differ.  The unique
    # key is the idempotence key: a rerun of the same backfill or load inserts
    # the same rows, and `ON CONFLICT DO NOTHING` makes the rerun a no-op.
    (
        "identity_link_events table",
        """
        CREATE TABLE IF NOT EXISTS identity_link_events (
            id                UUID PRIMARY KEY DEFAULT uuidv7(),
            provider          TEXT NOT NULL CHECK (provider = 'musicbrainz'),
            entity_kind       TEXT NOT NULL,
            external_id       TEXT NOT NULL,
            event             TEXT NOT NULL CHECK (event IN ('link_added', 'link_changed', 'link_removed')),
            discogs_id_before BIGINT,
            discogs_id_after  BIGINT,
            event_at          TIMESTAMPTZ NOT NULL,
            dated_from        TEXT NOT NULL CHECK (dated_from IN ('musicbrainz_fullexport', 'groovemap_load')),
            source_ref        TEXT NOT NULL,
            decision_ref      UUID,
            recorded_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT identity_link_events_link_matches_event CHECK (
                (event = 'link_added' AND discogs_id_before IS NULL AND discogs_id_after IS NOT NULL)
                OR (event = 'link_removed' AND discogs_id_before IS NOT NULL AND discogs_id_after IS NULL)
                OR (event = 'link_changed' AND discogs_id_before IS NOT NULL AND discogs_id_after IS NOT NULL
                    AND discogs_id_before <> discogs_id_after)
            ),
            CONSTRAINT identity_link_events_idempotence_key
                UNIQUE (dated_from, source_ref, provider, entity_kind, external_id, event, event_at)
        )
        """,
    ),
    # One row's history in order, and the ledger's per-month reads by date.
    (
        "idx_identity_link_events_entity_event_at",
        "CREATE INDEX IF NOT EXISTS idx_identity_link_events_entity_event_at ON identity_link_events (provider, entity_kind, external_id, event_at)",
    ),
    (
        "idx_identity_link_events_event_at",
        "CREATE INDEX IF NOT EXISTS idx_identity_link_events_event_at ON identity_link_events (event_at)",
    ),
]
