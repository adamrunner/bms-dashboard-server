-- BMS telemetry schema.
--
-- ---------------------------------------------------------------------------
-- INVARIANT: declared column order must match post-migration physical order.
-- ---------------------------------------------------------------------------
-- SQLite's ALTER TABLE ADD COLUMN can only APPEND a column to the end of a
-- table. A database that has been migrated therefore carries added columns in
-- the order they were added, regardless of where this file declares them.
--
-- If a new column is declared in the middle of a CREATE TABLE here but added
-- via ALTER TABLE in ensure_database_schema(), the two paths diverge
-- permanently:
--
--     fresh install  (this file)          -> column sits mid-table
--     migrated install (ALTER TABLE)      -> column sits at the end
--
-- Both databases then hold identical data in DIFFERENT physical layouts. Any
-- positional SQL -- `INSERT INTO t VALUES (...)`, `.dump`/restore between the
-- two, `.mode insert`, indexing a `SELECT *` row by position -- silently writes
-- values into the wrong columns. It does not raise: SQLite's type affinity is
-- permissive enough that a REAL lands in a TEXT column without complaint.
--
-- RULE FOR ADDING A COLUMN:
--   1. Append it to the END of the CREATE TABLE below -- never mid-table.
--   2. Add it to the matching *_COLUMNS dict in database_queries.py so
--      ensure_database_schema() ALTERs existing databases.
--   3. Run tests/test_schema_parity.py, which fails if the two disagree.
--
-- Always write column-explicit SQL. `INSERT INTO t (a, b) VALUES (?, ?)` is
-- safe under any physical order; `INSERT INTO t VALUES (?, ?)` is not.

CREATE TABLE IF NOT EXISTS bms_telemetry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp INTEGER NOT NULL,
    elapsed_seconds REAL,
    elapsed_hms TEXT,
    total_energy_wh REAL,
    pack_voltage_v REAL,
    pack_current_a REAL,
    state_of_charge_pct REAL,
    power_w REAL,
    full_capacity_ah REAL,
    peak_current_a REAL,
    peak_power_w REAL,
    cell_count INTEGER,
    min_cell_voltage_v REAL,
    min_cell_num INTEGER,
    max_cell_voltage_v REAL,
    max_cell_num INTEGER,
    cell_voltage_delta_v REAL,
    temp_count INTEGER,
    min_temp_c REAL,
    max_temp_c REAL,
    charging_enabled BOOLEAN,
    discharging_enabled BOOLEAN,
    cells_v_1 REAL,
    cells_v_2 REAL,
    cells_v_3 REAL,
    cells_v_4 REAL,
    temps_c_1 REAL,
    temps_c_2 REAL,
    temps_c_3 REAL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    -- Added by migration; nullable because ALTER TABLE ADD COLUMN cannot add a
    -- NOT NULL column without a default. The logger always supplies a value --
    -- tightening this to NOT NULL requires a deliberate table rebuild.
    bms_id TEXT,
    -- A zero/negative gateway timestamp means capture occurred before wall
    -- clock synchronization. Such samples are preserved but never charted.
    timestamp_valid BOOLEAN NOT NULL DEFAULT 1,
    -- Delivery identity from the schema-v2 telemetry envelope, appended by
    -- migration (TELEMETRY_POLICY_COLUMNS). NULL for legacy CSV deliveries.
    -- The firmware assigns the sequence once per captured row and reuses it on
    -- every retry and spool replay, so one identity is one logical sample.
    delivery_boot_id TEXT,
    delivery_sequence INTEGER
);

CREATE INDEX IF NOT EXISTS idx_bms_id ON bms_telemetry(bms_id);
CREATE INDEX IF NOT EXISTS idx_timestamp ON bms_telemetry(timestamp);
CREATE INDEX IF NOT EXISTS idx_bms_id_timestamp ON bms_telemetry(bms_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_created_at ON bms_telemetry(created_at);

-- NOTE: idx_telemetry_delivery_identity covers delivery_boot_id and
-- delivery_sequence, migration-added columns, so it is created in
-- ensure_database_schema() AFTER the ALTER TABLE pass.

CREATE TABLE IF NOT EXISTS device_status_checkins (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    firmware_version TEXT NOT NULL,
    ota_slot TEXT NOT NULL,
    pending_verify BOOLEAN NOT NULL,
    boot_id TEXT NOT NULL,
    reset_reason TEXT NOT NULL,
    idf_version TEXT,
    build_date TEXT,
    build_time TEXT,
    reported_online BOOLEAN NOT NULL,
    mqtt_retained BOOLEAN NOT NULL DEFAULT 0,
    payload_sha256 TEXT NOT NULL,
    raw_payload TEXT NOT NULL,
    received_at INTEGER NOT NULL,
    -- v2 status fields, appended by migration (DEVICE_STATUS_V2_COLUMNS).
    status_seq INTEGER,
    reported_at INTEGER,
    time_source TEXT,
    status_reason TEXT,
    rollback_from_version TEXT,
    rollback_target_version TEXT
);

CREATE INDEX IF NOT EXISTS idx_device_status_device_received
    ON device_status_checkins(device_id, received_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_device_status_device_boot
    ON device_status_checkins(device_id, boot_id);
CREATE INDEX IF NOT EXISTS idx_device_status_received
    ON device_status_checkins(received_at);

-- NOTE: idx_device_status_exact_event covers status_seq, a migration-added
-- column, so it is created in ensure_database_schema() AFTER the ALTER TABLE
-- pass. Declaring it here would break upgrades from pre-v2 databases, where
-- the column does not yet exist when this script runs.

CREATE TABLE IF NOT EXISTS device_availability_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    boot_id TEXT NOT NULL,
    online BOOLEAN NOT NULL,
    mqtt_retained BOOLEAN NOT NULL DEFAULT 0,
    payload_sha256 TEXT NOT NULL,
    raw_payload TEXT NOT NULL,
    received_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_device_availability_device_received
    ON device_availability_events(device_id, received_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_device_availability_received
    ON device_availability_events(received_at);

CREATE TABLE IF NOT EXISTS firmware_expectations (
    device_id TEXT PRIMARY KEY,
    expected_version TEXT NOT NULL,
    grace_until INTEGER,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS device_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    alert_type TEXT NOT NULL,
    severity TEXT NOT NULL,
    -- NULL for alerts that are not derived from a status check-in, such as
    -- telemetry_stale: a silent device publishes nothing to point at.
    source_status_id INTEGER,
    dedup_key TEXT NOT NULL UNIQUE,
    details_json TEXT NOT NULL,
    detected_at INTEGER NOT NULL,
    acknowledged_at INTEGER,
    resolved_at INTEGER,
    FOREIGN KEY(source_status_id) REFERENCES device_status_checkins(id)
);

CREATE INDEX IF NOT EXISTS idx_device_alerts_device_detected
    ON device_alerts(device_id, detected_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_device_alerts_active
    ON device_alerts(device_id, resolved_at, detected_at DESC);

-- Renogy DC-DC charger samples from a gateway polling the charger over RS485
-- (esp32-sim7670g "charger schema v1", MQTT charger/telemetry/<device_id>,
-- headerless CSV). Columns follow the CSV order; the gateway's schema is
-- append-only, and so is this table. Enumerations and fault words are raw
-- register values (decode with ~/Code/Renogy/dcc-register-map.md).
-- output_w is register 0x0124, which reads 0 on the RBC40D1U while charging:
-- use aux_battery_v * charge_current_a for output power.
CREATE TABLE IF NOT EXISTS charger_telemetry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    timestamp INTEGER NOT NULL,
    elapsed_sec INTEGER NOT NULL,
    aux_battery_v REAL,
    charge_current_a REAL,
    output_w INTEGER,
    alternator_v REAL,
    alternator_current_a REAL,
    alternator_w INTEGER,
    soc_pct REAL,
    controller_temp_c INTEGER,
    battery_temp_c INTEGER,
    charging_state INTEGER,
    monitor_mode INTEGER,
    ign BOOLEAN,
    faults_hi INTEGER,
    faults_lo INTEGER,
    current_limit_a INTEGER,
    daily_ah INTEGER,
    daily_kwh REAL,
    total_ah INTEGER,
    total_kwh REAL,
    timestamp_valid BOOLEAN NOT NULL,
    received_at INTEGER NOT NULL
);

-- Charger rows carry no delivery envelope, so a QoS 1 redelivery is
-- recognized by capture time plus device uptime, which a new sample never
-- repeats together. Also serves per-device time-range queries.
CREATE UNIQUE INDEX IF NOT EXISTS idx_charger_sample_identity
    ON charger_telemetry(device_id, timestamp, elapsed_sec);
CREATE INDEX IF NOT EXISTS idx_charger_received
    ON charger_telemetry(received_at);

-- Diagnostic events from the esp32-sim7670g event journal (schema v1),
-- uploaded from the gateway's SD card on MQTT bms/events/<device_id> as
-- newline-delimited JSON. The gateway re-sends after outages and whenever its
-- upload cursor is reset, so (device_id, boot_id, event_sequence) identifies
-- an event and repeats are dropped. wall_time is NULL for events recorded
-- before the clock was set; order those by boot_id + event_sequence.
CREATE TABLE IF NOT EXISTS device_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    boot_id TEXT NOT NULL,
    event_sequence INTEGER NOT NULL,
    schema_version INTEGER NOT NULL,
    uptime_ms INTEGER NOT NULL,
    wall_time INTEGER,
    time_source TEXT NOT NULL,
    component TEXT NOT NULL,
    event TEXT NOT NULL,
    severity TEXT NOT NULL,
    reason TEXT NOT NULL,
    details TEXT NOT NULL,
    received_at INTEGER NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_device_events_identity
    ON device_events(device_id, boot_id, event_sequence);
CREATE INDEX IF NOT EXISTS idx_device_events_device_received
    ON device_events(device_id, received_at);
CREATE INDEX IF NOT EXISTS idx_device_events_device_wall_time
    ON device_events(device_id, wall_time);
