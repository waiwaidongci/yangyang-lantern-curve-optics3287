-- Cross-batch family mutual recognition and arc-signoff handovers.
-- Family numbers stay scoped to the approved run (batch clustering); the
-- recognition graph itself is derived from run reports plus these corrections.

CREATE TABLE recognition_corrections (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id),
    sample_id text NOT NULL,
    wrong_family text,
    reason text NOT NULL CHECK (char_length(reason) BETWEEN 1 AND 600),
    actor_id uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, sample_id)
);
CREATE INDEX recognition_corrections_run ON recognition_corrections (run_id);

CREATE TABLE handoff_orders (
    id uuid PRIMARY KEY,
    order_no text NOT NULL UNIQUE,
    run_id uuid NOT NULL REFERENCES runs(id),
    dataset_id uuid NOT NULL REFERENCES datasets(id),
    family text NOT NULL CHECK (family ~ '^F[0-9]+$'),
    workstation text NOT NULL DEFAULT 'splice' CHECK (char_length(workstation) BETWEEN 1 AND 64),
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'signed', 'stopped')),
    kind text NOT NULL DEFAULT 'original'
        CHECK (kind IN ('original', 'transfer')),
    signed_by uuid REFERENCES users(id),
    signed_at timestamptz,
    source_order_id uuid REFERENCES handoff_orders(id),
    root_order_id uuid REFERENCES handoff_orders(id),
    arc_credential jsonb,
    credential_sha256 char(64),
    recognition_snapshot jsonb,
    stop_reason text,
    stopped_at timestamptz,
    restored_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, family),
    CHECK (status <> 'signed' OR (
        signed_at IS NOT NULL
        AND arc_credential IS NOT NULL
        AND recognition_snapshot IS NOT NULL
        AND credential_sha256 IS NOT NULL
    )),
    CHECK (kind <> 'transfer' OR (source_order_id IS NOT NULL AND root_order_id IS NOT NULL)),
    CHECK (kind = 'transfer' OR (source_order_id IS NULL AND root_order_id IS NULL))
);
CREATE INDEX handoff_orders_run ON handoff_orders (run_id);
CREATE INDEX handoff_orders_status ON handoff_orders (status);
CREATE INDEX handoff_orders_source ON handoff_orders (source_order_id);
CREATE INDEX handoff_orders_root ON handoff_orders (root_order_id);
