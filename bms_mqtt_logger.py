#!/usr/bin/env python3
"""
BMS MQTT to SQLite Logger
Subscribes to MQTT telemetry data and stores it in SQLite database.
"""

import sqlite3
import csv
import io
import hashlib
import json
import logging
import sys
import os
import re
import time
import threading
from datetime import datetime
import paho.mqtt.client as mqtt
from database_queries import (
    ensure_database_schema,
    create_db_connection,
    insert_device_status_checkin,
    insert_device_availability_event,
    evaluate_telemetry_staleness,
    DEFAULT_TELEMETRY_STALE_AFTER_SECONDS,
)

DEVELOPMENT_ENV_NAMES = {'development', 'dev', 'local'}

# Expected CSV columns
EXPECTED_COLUMNS = [
    'bms_id', 'timestamp', 'elapsed_seconds', 'elapsed_hms', 'total_energy_wh',
    'pack_voltage_v', 'pack_current_a', 'state_of_charge_pct', 'power_w',
    'full_capacity_ah', 'peak_current_a', 'peak_power_w', 'cell_count',
    'min_cell_voltage_v', 'min_cell_num', 'max_cell_voltage_v', 'max_cell_num',
    'cell_voltage_delta_v', 'temp_count', 'min_temp_c', 'max_temp_c',
    'charging_enabled', 'discharging_enabled', 'cells_v_1', 'cells_v_2',
    'cells_v_3', 'cells_v_4', 'temps_c_1', 'temps_c_2', 'temps_c_3'
]

FIXED_COLUMN_COUNT = 23
MAX_CELL_COUNT = 4
MAX_TEMP_COUNT = 3

# Setup logging
logging.basicConfig(
    level=getattr(logging, os.getenv('LOG_LEVEL', 'INFO').upper(), logging.INFO),
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger(__name__)


def get_app_env() -> str:
    """Return the current application environment name."""
    return os.getenv('APP_ENV', 'development').strip().lower()


def is_development_env() -> bool:
    """Return True when running in development mode."""
    return get_app_env() in DEVELOPMENT_ENV_NAMES


def resolve_mqtt_credentials() -> tuple[str, str]:
    """Resolve MQTT credentials with explicit development behavior."""
    username = os.getenv('MQTT_USERNAME')
    password = os.getenv('MQTT_PASSWORD')

    if username and password:
        return username, password

    if username or password:
        raise RuntimeError("MQTT_USERNAME and MQTT_PASSWORD must both be set")

    if is_development_env():
        logger.warning(
            "MQTT credentials not set; using development-only fallback credentials"
        )
        return 'admin', 'password1234'

    raise RuntimeError(
        "MQTT_USERNAME and MQTT_PASSWORD must be set when APP_ENV is not development"
    )


# Configuration
MQTT_BROKER = os.getenv("MQTT_BROKER", "mosquitto")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_USERNAME, MQTT_PASSWORD = resolve_mqtt_credentials()
MQTT_TOPIC = os.getenv("MQTT_TOPIC", "bms/telemetry/+")
MQTT_STATUS_TOPIC = os.getenv("MQTT_STATUS_TOPIC", "bms/status/+")
MQTT_AVAILABILITY_TOPIC = os.getenv(
    "MQTT_AVAILABILITY_TOPIC",
    "bms/availability/+"
)
MQTT_CHARGER_TOPIC = os.getenv("MQTT_CHARGER_TOPIC", "charger/telemetry/+")
MQTT_EVENTS_TOPIC = os.getenv("MQTT_EVENTS_TOPIC", "bms/events/+")
DATABASE_PATH = os.getenv("DATABASE_PATH", "bms_telemetry.db")

# The container healthcheck reads this file. It must report MQTT connectivity
# rather than database reachability: opening SQLite succeeds even when the
# broker link is dead, which is exactly how a silent logger once looked healthy.
HEALTH_STATE_PATH = os.getenv("LOGGER_HEALTH_PATH", "/tmp/bms-logger-health.json")
# How often the monitor thread refreshes the heartbeat and re-checks staleness.
MONITOR_INTERVAL_SECONDS = int(os.getenv("MONITOR_INTERVAL_SECONDS", "60"))
# Bounds on retrying the initial broker connection.
CONNECT_RETRY_MIN_SECONDS = int(os.getenv("CONNECT_RETRY_MIN_SECONDS", "5"))
CONNECT_RETRY_MAX_SECONDS = int(os.getenv("CONNECT_RETRY_MAX_SECONDS", "60"))

INSERT_COLUMN_NAMES = EXPECTED_COLUMNS + [
    'timestamp_valid', 'delivery_boot_id', 'delivery_sequence'
]
INSERT_COLUMNS = ', '.join(INSERT_COLUMN_NAMES)
INSERT_PLACEHOLDERS = ', '.join(['?' for _ in INSERT_COLUMN_NAMES])
INSERT_SQL = f"INSERT INTO bms_telemetry ({INSERT_COLUMNS}) VALUES ({INSERT_PLACEHOLDERS})"
# The conflict target must restate the partial index's WHERE clause for SQLite
# to match it to idx_telemetry_delivery_identity.
IDENTIFIED_INSERT_SQL = (
    f"{INSERT_SQL} ON CONFLICT (bms_id, delivery_boot_id, delivery_sequence) "
    "WHERE delivery_boot_id IS NOT NULL AND delivery_sequence IS NOT NULL "
    "DO NOTHING"
)
# Legacy CSV carries no delivery identity. A row identical in every field --
# including elapsed_seconds, the device's uptime counter -- to one already
# stored is a second delivery of the same sample, not a new reading: a pack at
# rest repeats its values, but never its capture time and uptime together.
LEGACY_DUPLICATE_SQL = (
    "SELECT 1 FROM bms_telemetry WHERE "
    + " AND ".join(f"{column} IS ?" for column in EXPECTED_COLUMNS)
    + " LIMIT 1"
)

# Schema-v2 telemetry envelope (esp32-sim7670g FIELD_RELIABILITY_REMEDIATION_PLAN
# "MQTT delivery envelope"); validated to match tools/field_reconcile.py.
MAX_TELEMETRY_PAYLOAD_BYTES = 8192
MAX_DELIVERY_SEQUENCE = 0xffffffff
BOOT_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')

STATUS_REQUIRED_STRING_FIELDS = {
    'device_id': 64,
    'firmware_version': 32,
    'ota_slot': 32,
    'boot_id': 64,
    'reset_reason': 64,
    'idf_version': 64,
    'build_date': 32,
    'build_time': 32
}
STATUS_V2_REASONS = {
    'boot',
    'time_synchronized',
    'mqtt_reconnected',
    'ota_pending_verify',
    'ota_verified',
    'rollback_detected',
}
STATUS_TIME_SOURCES = {'sntp', 'gnss'}
DEVICE_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]*$')


def init_database():
    """Initialize SQLite database with schema"""
    try:
        # Ensure database directory exists
        db_dir = os.path.dirname(DATABASE_PATH)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir, exist_ok=True)
            logger.info(f"Created database directory: {db_dir}")
            
        ensure_database_schema()

        conn = create_db_connection(use_row_factory=False)
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM bms_telemetry")
        record_count = cursor.fetchone()[0]
        logger.info(f"Database schema ready with {record_count} records at: {DATABASE_PATH}")
        conn.close()
    except Exception as e:
        logger.error(f"Failed to initialize database: {e}")
        sys.exit(1)


def convert_value(value, column_name):
    """Convert string values to appropriate types"""
    if not value or value.strip() == '':
        return None
    
    value = value.strip()
    
    # Boolean columns
    if column_name in ['charging_enabled', 'discharging_enabled']:
        return value.lower() in ['true', '1', 'yes', 'on']
    
    # Integer columns
    if column_name in ['timestamp', 'cell_count', 'min_cell_num', 'max_cell_num', 'temp_count']:
        try:
            return int(float(value))
        except ValueError:
            return None
    
    # String columns
    if column_name in ['bms_id', 'elapsed_hms']:
        return value
    
    # Float columns (everything else)
    try:
        return float(value)
    except ValueError:
        return None


def normalize_telemetry_row(row):
    """Pad a variable-width gateway row to the commissioning DB schema."""
    if len(row) < FIXED_COLUMN_COUNT:
        raise ValueError(
            f"row has {len(row)} columns; expected at least {FIXED_COLUMN_COUNT}"
        )

    try:
        cell_count = int(row[12])
        temp_count = int(row[18])
    except (TypeError, ValueError) as exc:
        raise ValueError("cell_count and temp_count must be integers") from exc

    if not 0 <= cell_count <= MAX_CELL_COUNT:
        raise ValueError(
            f"cell_count {cell_count} exceeds supported range 0..{MAX_CELL_COUNT}"
        )
    if not 0 <= temp_count <= MAX_TEMP_COUNT:
        raise ValueError(
            f"temp_count {temp_count} exceeds supported range 0..{MAX_TEMP_COUNT}"
        )

    expected_width = FIXED_COLUMN_COUNT + cell_count + temp_count
    if len(row) != expected_width:
        raise ValueError(
            f"row has {len(row)} columns; counts require exactly {expected_width}"
        )

    cell_start = FIXED_COLUMN_COUNT
    temp_start = cell_start + cell_count
    cells = row[cell_start:temp_start]
    temps = row[temp_start:]

    return (
        row[:FIXED_COLUMN_COUNT]
        + cells
        + [''] * (MAX_CELL_COUNT - cell_count)
        + temps
        + [''] * (MAX_TEMP_COUNT - temp_count)
    )


def content_dedup_enabled() -> bool:
    """Whether legacy CSV rows are checked against identical stored rows."""
    return os.getenv('TELEMETRY_CONTENT_DEDUP', '1').strip().lower() not in (
        '0', 'false', 'no', 'off'
    )


_telemetry_counters_lock = threading.Lock()
_telemetry_counters = {
    'telemetry_rows_inserted': 0,
    'telemetry_identified_duplicates_suppressed': 0,
    'telemetry_content_duplicates_suppressed': 0,
    'telemetry_rows_rejected': 0,
}


def _count(**increments) -> dict:
    with _telemetry_counters_lock:
        for key, value in increments.items():
            _telemetry_counters[key] += value
        return dict(_telemetry_counters)


def parse_telemetry_envelope(payload: str, topic: str | None = None) -> dict:
    """Validate one schema-v2 telemetry envelope and return its parts."""
    try:
        envelope = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid envelope JSON: {exc.msg}") from exc
    if not isinstance(envelope, dict) or envelope.get('schema_version') != 2:
        raise ValueError("expected a schema-v2 telemetry envelope")

    device_id = envelope.get('device_id')
    boot_id = envelope.get('boot_id')
    sequence = envelope.get('sequence')
    csv_line = envelope.get('csv')
    if (
        not isinstance(device_id, str)
        or len(device_id) > 64
        or not DEVICE_ID_RE.fullmatch(device_id)
    ):
        raise ValueError("envelope device_id must be a valid device ID")
    if not isinstance(boot_id, str) or not BOOT_ID_RE.fullmatch(boot_id):
        raise ValueError("envelope boot_id must be 1-64 characters of [A-Za-z0-9_-]")
    if type(sequence) is not int or not 0 <= sequence <= MAX_DELIVERY_SEQUENCE:
        raise ValueError("envelope sequence must be an unsigned 32-bit integer")
    if not isinstance(csv_line, str) or not csv_line.strip():
        raise ValueError("envelope csv must be a non-empty string")
    if topic is not None:
        topic_device_id = topic.rsplit('/', 1)[-1]
        if topic_device_id != device_id:
            raise ValueError(
                f"topic device ID {topic_device_id!r} does not match envelope {device_id!r}"
            )

    rows = [row for row in csv.reader(io.StringIO(csv_line.strip())) if row]
    if len(rows) != 1:
        raise ValueError("envelope csv must hold exactly one row")
    row = normalize_telemetry_row(rows[0])
    if row[0].strip() != device_id:
        raise ValueError("envelope and CSV device IDs do not match")
    captured_at = convert_value(row[1], 'timestamp')
    if type(envelope.get('captured_at')) is not int or envelope['captured_at'] != captured_at:
        raise ValueError("envelope captured_at does not match the CSV timestamp")
    timestamp_valid = envelope.get('timestamp_valid')
    if type(timestamp_valid) is not bool:
        raise ValueError("envelope timestamp_valid must be boolean")
    if timestamp_valid != (captured_at > 0):
        raise ValueError("envelope timestamp_valid contradicts captured_at")

    return {'row': row, 'boot_id': boot_id, 'sequence': sequence}


def _convert_row(normalized_row, boot_id=None, sequence=None) -> list:
    converted_row = [
        convert_value(value, EXPECTED_COLUMNS[i])
        for i, value in enumerate(normalized_row)
    ]
    capture_timestamp = converted_row[1]
    converted_row.append(capture_timestamp is not None and capture_timestamp > 0)
    converted_row.extend([boot_id, sequence])
    return converted_row


def insert_telemetry_data(payload, topic=None):
    """Parse one telemetry payload and insert its rows.

    Accepts legacy headerless CSV (one or more rows) or one schema-v2 envelope.
    Returns counts of what happened, for tests and logging.
    """
    result = {'inserted': 0, 'identified_duplicates': 0,
              'content_duplicates': 0, 'rejected': 0}
    conn = None
    try:
        if len(payload.encode('utf-8')) > MAX_TELEMETRY_PAYLOAD_BYTES:
            logger.warning(
                f"Rejected telemetry payload over {MAX_TELEMETRY_PAYLOAD_BYTES} bytes"
            )
            result['rejected'] += 1
            return result
        stripped = payload.strip()
        identified = stripped.startswith('{')
        rows_to_insert = []
        if identified:
            try:
                envelope = parse_telemetry_envelope(stripped, topic)
            except ValueError as exc:
                logger.warning(f"Rejected telemetry envelope: {exc}")
                result['rejected'] += 1
            else:
                rows_to_insert.append(_convert_row(
                    envelope['row'], envelope['boot_id'], envelope['sequence']
                ))
        else:
            # Parse CSV data (no headers in MQTT data)
            for row in csv.reader(io.StringIO(stripped)):
                try:
                    normalized_row = normalize_telemetry_row(row)
                except ValueError as exc:
                    logger.warning(f"Rejected telemetry row: {exc}")
                    result['rejected'] += 1
                    continue
                rows_to_insert.append(_convert_row(normalized_row))

        if not rows_to_insert:
            logger.warning("No valid telemetry rows found in MQTT payload")
            return result

        conn = create_db_connection(use_row_factory=False)
        cursor = conn.cursor()
        check_content = content_dedup_enabled()
        for converted_row in rows_to_insert:
            if identified:
                cursor.execute(IDENTIFIED_INSERT_SQL, converted_row)
                if cursor.rowcount == 0:
                    result['identified_duplicates'] += 1
                    logger.info(
                        "Suppressed duplicate delivery %s boot %s sequence %s",
                        converted_row[0], converted_row[-2], converted_row[-1]
                    )
                    continue
            else:
                if check_content and cursor.execute(
                    LEGACY_DUPLICATE_SQL, converted_row[:len(EXPECTED_COLUMNS)]
                ).fetchone():
                    result['content_duplicates'] += 1
                    logger.info(
                        "Suppressed duplicate legacy row %s at %s",
                        converted_row[0], converted_row[1]
                    )
                    continue
                cursor.execute(INSERT_SQL, converted_row)
            result['inserted'] += 1

        conn.commit()
        if result['inserted']:
            logger.info(
                f"Successfully inserted {result['inserted']} row(s) of telemetry data"
            )

    except Exception as e:
        logger.error(f"Failed to insert telemetry data: {e}")
        if conn:
            conn.rollback()
        result['inserted'] = 0
    finally:
        if conn:
            conn.close()
        counters = _count(
            telemetry_rows_inserted=result['inserted'],
            telemetry_identified_duplicates_suppressed=result['identified_duplicates'],
            telemetry_content_duplicates_suppressed=result['content_duplicates'],
            telemetry_rows_rejected=result['rejected'],
        )
        if any(result.values()):
            update_health_state(**counters)
    return result


def normalize_status_payload(payload: str, topic: str, mqtt_retained: bool = False) -> dict:
    """Validate and normalize one schema-v1 or schema-v2 status document."""
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON: {exc.msg}") from exc

    if not isinstance(parsed, dict):
        raise ValueError("status payload must be a JSON object")
    if type(parsed.get('schema_version')) is not int:
        raise ValueError("schema_version must be an integer")
    if parsed['schema_version'] not in (1, 2):
        raise ValueError(f"unsupported schema_version {parsed['schema_version']}")

    for field, max_length in STATUS_REQUIRED_STRING_FIELDS.items():
        value = parsed.get(field)
        if not isinstance(value, str) or not value:
            raise ValueError(f"{field} must be a non-empty string")
        if len(value) > max_length:
            raise ValueError(f"{field} exceeds {max_length} characters")

    for field in ('online', 'pending_verify'):
        if type(parsed.get(field)) is not bool:
            raise ValueError(f"{field} must be a boolean")

    device_id = parsed['device_id']
    if not DEVICE_ID_RE.fullmatch(device_id):
        raise ValueError("device_id contains unsupported characters")

    topic_device_id = topic.rsplit('/', 1)[-1]
    if topic_device_id != device_id:
        raise ValueError(
            f"topic device ID {topic_device_id!r} does not match payload {device_id!r}"
        )

    status_seq = None
    reported_at = None
    time_source = None
    status_reason = None
    rollback_from_version = None
    rollback_target_version = None
    if parsed['schema_version'] == 2:
        status_seq = parsed.get('status_seq')
        if type(status_seq) is not int or not 1 <= status_seq <= 0xffffffff:
            raise ValueError("status_seq must be an unsigned 32-bit integer greater than zero")

        reported_at = parsed.get('reported_at')
        time_source = parsed.get('time_source')
        if reported_at is None:
            if time_source is not None:
                raise ValueError("time_source must be null when reported_at is null")
        else:
            if type(reported_at) is not int or reported_at <= 0:
                raise ValueError("reported_at must be a positive Unix timestamp or null")
            if time_source not in STATUS_TIME_SOURCES:
                raise ValueError("time_source must be sntp or gnss when reported_at is set")

        status_reason = parsed.get('status_reason')
        if status_reason not in STATUS_V2_REASONS:
            raise ValueError("status_reason is unsupported")

        rollback_from_version = parsed.get('rollback_from_version')
        rollback_target_version = parsed.get('rollback_target_version')
        for field, value in (
            ('rollback_from_version', rollback_from_version),
            ('rollback_target_version', rollback_target_version),
        ):
            if value is not None and (
                not isinstance(value, str) or not value or len(value) > 32
            ):
                raise ValueError(f"{field} must be a non-empty string up to 32 characters or null")
        if status_reason == 'rollback_detected' and (
            rollback_from_version is None or rollback_target_version is None
        ):
            raise ValueError("rollback_detected requires both rollback version fields")

    canonical_payload = json.dumps(parsed, sort_keys=True, separators=(',', ':'))
    return {
        'device_id': device_id,
        'schema_version': parsed['schema_version'],
        'firmware_version': parsed['firmware_version'],
        'ota_slot': parsed['ota_slot'],
        'pending_verify': parsed['pending_verify'],
        'boot_id': parsed['boot_id'],
        'reset_reason': parsed['reset_reason'],
        'idf_version': parsed['idf_version'],
        'build_date': parsed['build_date'],
        'build_time': parsed['build_time'],
        'status_seq': status_seq,
        'reported_at': reported_at,
        'time_source': time_source,
        'status_reason': status_reason,
        'rollback_from_version': rollback_from_version,
        'rollback_target_version': rollback_target_version,
        'reported_online': parsed['online'],
        'mqtt_retained': bool(mqtt_retained),
        'payload_sha256': hashlib.sha256(canonical_payload.encode('utf-8')).hexdigest(),
        'raw_payload': canonical_payload,
        'received_at': int(time.time())
    }


def insert_status_data(payload: str, topic: str, mqtt_retained: bool = False):
    """Validate and persist one device status, returning its row ID if inserted."""
    status = normalize_status_payload(payload, topic, mqtt_retained)
    row_id = insert_device_status_checkin(status)
    if row_id is None:
        logger.info(
            "Ignored duplicate status for %s boot %s sequence %s",
            status['device_id'],
            status['boot_id'],
            status.get('status_seq')
        )
    else:
        logger.info(
            "Inserted device status row %s for %s firmware %s",
            row_id,
            status['device_id'],
            status['firmware_version']
        )
    return row_id


def normalize_availability_payload(
    payload: str,
    topic: str,
    mqtt_retained: bool = False
) -> dict:
    """Validate and normalize one schema-v1 MQTT availability document."""
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON: {exc.msg}") from exc

    if not isinstance(parsed, dict):
        raise ValueError("availability payload must be a JSON object")
    if type(parsed.get('schema_version')) is not int:
        raise ValueError("schema_version must be an integer")
    if parsed['schema_version'] != 1:
        raise ValueError(f"unsupported schema_version {parsed['schema_version']}")

    device_id = parsed.get('device_id')
    if not isinstance(device_id, str) or not device_id or len(device_id) > 64:
        raise ValueError("device_id must be a non-empty string up to 64 characters")
    if not DEVICE_ID_RE.fullmatch(device_id):
        raise ValueError("device_id contains unsupported characters")

    boot_id = parsed.get('boot_id')
    if not isinstance(boot_id, str) or not boot_id or len(boot_id) > 64:
        raise ValueError("boot_id must be a non-empty string up to 64 characters")
    if type(parsed.get('online')) is not bool:
        raise ValueError("online must be a boolean")

    topic_device_id = topic.rsplit('/', 1)[-1]
    if topic_device_id != device_id:
        raise ValueError(
            f"topic device ID {topic_device_id!r} does not match payload {device_id!r}"
        )

    canonical_payload = json.dumps(parsed, sort_keys=True, separators=(',', ':'))
    return {
        'device_id': device_id,
        'boot_id': boot_id,
        'online': parsed['online'],
        'mqtt_retained': bool(mqtt_retained),
        'payload_sha256': hashlib.sha256(canonical_payload.encode('utf-8')).hexdigest(),
        'raw_payload': canonical_payload,
        'received_at': int(time.time()),
    }


def insert_availability_data(
    payload: str,
    topic: str,
    mqtt_retained: bool = False
):
    """Validate and persist one MQTT availability transition."""
    availability = normalize_availability_payload(payload, topic, mqtt_retained)
    row_id = insert_device_availability_event(availability)
    if row_id is None:
        logger.info(
            "Ignored repeated %s availability for %s boot %s",
            "online" if availability['online'] else "offline",
            availability['device_id'],
            availability['boot_id']
        )
    else:
        logger.info(
            "Inserted %s availability row %s for %s",
            "online" if availability['online'] else "offline",
            row_id,
            availability['device_id']
        )
    return row_id


# Renogy DC-DC charger rows, esp32-sim7670g "charger schema v1": headerless
# CSV in this exact order. The gateway only ever appends columns, so a longer
# row is a newer schema this logger does not understand yet and is rejected
# rather than truncated.
CHARGER_CSV_COLUMNS = [
    'device_id', 'timestamp', 'elapsed_sec', 'aux_battery_v',
    'charge_current_a', 'output_w', 'alternator_v', 'alternator_current_a',
    'alternator_w', 'soc_pct', 'controller_temp_c', 'battery_temp_c',
    'charging_state', 'monitor_mode', 'ign', 'faults_hi', 'faults_lo',
    'current_limit_a', 'daily_ah', 'daily_kwh', 'total_ah', 'total_kwh',
]
CHARGER_INTEGER_COLUMNS = {
    'timestamp', 'elapsed_sec', 'output_w', 'alternator_w',
    'controller_temp_c', 'battery_temp_c', 'charging_state', 'monitor_mode',
    'faults_hi', 'faults_lo', 'current_limit_a', 'daily_ah', 'total_ah',
}
CHARGER_INSERT_COLUMNS = CHARGER_CSV_COLUMNS + ['timestamp_valid', 'received_at']
CHARGER_INSERT_SQL = (
    f"INSERT INTO charger_telemetry ({', '.join(CHARGER_INSERT_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in CHARGER_INSERT_COLUMNS)}) "
    "ON CONFLICT (device_id, timestamp, elapsed_sec) DO NOTHING"
)


def normalize_charger_row(row: list, topic: str | None = None) -> list:
    """Validate one charger CSV row and return its typed values, in CSV order."""
    if len(row) != len(CHARGER_CSV_COLUMNS):
        raise ValueError(
            f"row has {len(row)} columns; charger schema v1 has {len(CHARGER_CSV_COLUMNS)}"
        )
    device_id = row[0].strip()
    if len(device_id) > 64 or not DEVICE_ID_RE.fullmatch(device_id):
        raise ValueError("device_id must be a valid device ID")
    if topic is not None:
        topic_device_id = topic.rsplit('/', 1)[-1]
        if topic_device_id != device_id:
            raise ValueError(
                f"topic device ID {topic_device_id!r} does not match CSV {device_id!r}"
            )

    values = [device_id]
    for column, raw in zip(CHARGER_CSV_COLUMNS[1:], row[1:]):
        raw = raw.strip()
        try:
            if column == 'ign':
                if raw not in ('0', '1'):
                    raise ValueError
                values.append(raw == '1')
            elif column in CHARGER_INTEGER_COLUMNS:
                values.append(int(raw))
            else:
                values.append(float(raw))
        except ValueError:
            raise ValueError(f"{column} has invalid value {raw!r}") from None
    if values[1] < 0 or values[2] < 0:
        raise ValueError("timestamp and elapsed_sec must not be negative")
    return values


_charger_counters = {
    'charger_rows_inserted': 0,
    'charger_duplicates_suppressed': 0,
    'charger_rows_rejected': 0,
}


def insert_charger_data(payload: str, topic: str | None = None) -> dict:
    """Parse one charger payload (one or more CSV rows) and insert its rows."""
    result = {'inserted': 0, 'duplicates': 0, 'rejected': 0}
    conn = None
    try:
        if len(payload.encode('utf-8')) > MAX_TELEMETRY_PAYLOAD_BYTES:
            logger.warning(
                f"Rejected charger payload over {MAX_TELEMETRY_PAYLOAD_BYTES} bytes"
            )
            result['rejected'] += 1
            return result
        received_at = int(time.time())
        rows_to_insert = []
        for row in csv.reader(io.StringIO(payload.strip())):
            if not row:
                continue
            try:
                values = normalize_charger_row(row, topic)
            except ValueError as exc:
                logger.warning(f"Rejected charger row: {exc}")
                result['rejected'] += 1
                continue
            rows_to_insert.append(values + [values[1] > 0, received_at])

        if not rows_to_insert:
            if not result['rejected']:
                logger.warning("No charger rows found in MQTT payload")
            return result

        conn = create_db_connection(use_row_factory=False)
        cursor = conn.cursor()
        for values in rows_to_insert:
            cursor.execute(CHARGER_INSERT_SQL, values)
            if cursor.rowcount == 0:
                result['duplicates'] += 1
                logger.info(
                    "Suppressed duplicate charger row %s at %s uptime %ss",
                    values[0], values[1], values[2]
                )
            else:
                result['inserted'] += 1
        conn.commit()
        if result['inserted']:
            logger.info(f"Inserted {result['inserted']} charger row(s)")

    except Exception as e:
        logger.error(f"Failed to insert charger data: {e}")
        if conn:
            conn.rollback()
        result['inserted'] = 0
    finally:
        if conn:
            conn.close()
        with _telemetry_counters_lock:
            _charger_counters['charger_rows_inserted'] += result['inserted']
            _charger_counters['charger_duplicates_suppressed'] += result['duplicates']
            _charger_counters['charger_rows_rejected'] += result['rejected']
            counters = dict(_charger_counters)
        if any(result.values()):
            update_health_state(**counters)
    return result


_health_lock = threading.Lock()
_health_state = {
    'mqtt_connected': False,
    'started_at': int(time.time()),
    'last_connect_at': None,
    'last_disconnect_at': None,
    'last_message_at': None,
    'updated_at': int(time.time()),
}


# Diagnostic event journal lines from esp32-sim7670g (event schema v1), sent
# as newline-delimited JSON. Events carry no device ID; it comes from the
# topic, which the broker ACL ties to the publishing device's username.
EVENT_SCHEMA_VERSION = 1
EVENT_SEVERITIES = {'debug', 'info', 'warn', 'error', 'critical'}
EVENT_TEXT_LIMITS = {
    'time_source': 8, 'component': 32, 'event': 48, 'reason': 64,
}
MAX_EVENT_DETAILS_BYTES = 1024
EVENT_INSERT_COLUMNS = [
    'device_id', 'boot_id', 'event_sequence', 'schema_version', 'uptime_ms',
    'wall_time', 'time_source', 'component', 'event', 'severity', 'reason',
    'details', 'received_at',
]
EVENT_INSERT_SQL = (
    f"INSERT INTO device_events ({', '.join(EVENT_INSERT_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in EVENT_INSERT_COLUMNS)}) "
    "ON CONFLICT (device_id, boot_id, event_sequence) DO NOTHING"
)


def _event_int(event: dict, key: str, minimum: int, maximum: int) -> int:
    value = event.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{key} must be a number")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"{key} must be a whole number")
        value = int(value)
    if not minimum <= value <= maximum:
        raise ValueError(f"{key} is out of range")
    return value


def normalize_event(line: str, device_id: str, received_at: int) -> list:
    """Validate one schema-v1 event line; return values in EVENT_INSERT_COLUMNS order."""
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        raise ValueError("line is not valid JSON") from None
    if not isinstance(event, dict):
        raise ValueError("event must be a JSON object")
    schema_version = _event_int(event, 'schema_version', 0, 1_000)
    if schema_version != EVENT_SCHEMA_VERSION:
        raise ValueError(f"unsupported event schema_version {schema_version}")
    boot_id = event.get('boot_id')
    if not isinstance(boot_id, str) or not BOOT_ID_RE.fullmatch(boot_id):
        raise ValueError("boot_id must be a valid boot ID")
    sequence = _event_int(event, 'event_sequence', 1, MAX_DELIVERY_SEQUENCE)
    uptime_ms = _event_int(event, 'uptime_ms', 0, 2**63 - 1)
    wall_time = None
    if event.get('wall_time') is not None:
        wall_time = _event_int(event, 'wall_time', 0, 2**63 - 1)
    texts = {}
    for key, limit in EVENT_TEXT_LIMITS.items():
        value = event.get(key)
        if not isinstance(value, str) or len(value) > limit:
            raise ValueError(f"{key} must be a string of at most {limit} characters")
        texts[key] = value
    if not texts['component'] or not texts['event']:
        raise ValueError("component and event must not be empty")
    severity = event.get('severity')
    if severity not in EVENT_SEVERITIES:
        raise ValueError(f"severity {severity!r} is not recognized")
    details = event.get('details', {})
    if not isinstance(details, dict):
        raise ValueError("details must be a JSON object")
    details_json = json.dumps(details, separators=(',', ':'), sort_keys=True)
    if len(details_json.encode('utf-8')) > MAX_EVENT_DETAILS_BYTES:
        raise ValueError("details are too large")
    return [
        device_id, boot_id, sequence, schema_version, uptime_ms, wall_time,
        texts['time_source'], texts['component'], texts['event'], severity,
        texts['reason'], details_json, received_at,
    ]


_event_counters = {
    'events_inserted': 0,
    'events_duplicates_suppressed': 0,
    'events_rejected': 0,
}


def insert_event_data(payload: str, topic: str) -> dict:
    """Store each event line in one bms/events payload; repeats are dropped."""
    result = {'inserted': 0, 'duplicates': 0, 'rejected': 0}
    conn = None
    try:
        device_id = topic.rsplit('/', 1)[-1]
        if len(device_id) > 64 or not DEVICE_ID_RE.fullmatch(device_id):
            logger.warning("Rejected event payload on topic %s: bad device ID", topic)
            result['rejected'] += 1
            return result
        if len(payload.encode('utf-8')) > MAX_TELEMETRY_PAYLOAD_BYTES:
            logger.warning(
                f"Rejected event payload over {MAX_TELEMETRY_PAYLOAD_BYTES} bytes"
            )
            result['rejected'] += 1
            return result
        received_at = int(time.time())
        rows_to_insert = []
        for line in payload.splitlines():
            if not line.strip():
                continue
            try:
                rows_to_insert.append(normalize_event(line, device_id, received_at))
            except ValueError as exc:
                logger.warning(f"Rejected event line from {device_id}: {exc}")
                result['rejected'] += 1

        if not rows_to_insert:
            if not result['rejected']:
                logger.warning("No events found in MQTT payload")
            return result

        conn = create_db_connection(use_row_factory=False)
        cursor = conn.cursor()
        for values in rows_to_insert:
            cursor.execute(EVENT_INSERT_SQL, values)
            if cursor.rowcount == 0:
                result['duplicates'] += 1
            else:
                result['inserted'] += 1
        conn.commit()
        logger.info(
            "Stored %d event(s) from %s, %d already present",
            result['inserted'], device_id, result['duplicates']
        )

    except Exception as e:
        logger.error(f"Failed to insert event data: {e}")
        if conn:
            conn.rollback()
        result['inserted'] = 0
        result['duplicates'] = 0
    finally:
        if conn:
            conn.close()
        with _telemetry_counters_lock:
            _event_counters['events_inserted'] += result['inserted']
            _event_counters['events_duplicates_suppressed'] += result['duplicates']
            _event_counters['events_rejected'] += result['rejected']
            counters = dict(_event_counters)
        if any(result.values()):
            update_health_state(**counters)
    return result


def update_health_state(**changes) -> None:
    """Record logger liveness to disk for the container healthcheck.

    Written atomically so a healthcheck that reads mid-write sees the previous
    state rather than a truncated file.
    """
    with _health_lock:
        _health_state.update(changes)
        _health_state['updated_at'] = int(time.time())
        snapshot = dict(_health_state)
    try:
        tmp_path = f"{HEALTH_STATE_PATH}.tmp"
        with open(tmp_path, 'w', encoding='utf-8') as handle:
            json.dump(snapshot, handle)
        os.replace(tmp_path, HEALTH_STATE_PATH)
    except OSError as e:
        logger.warning("Could not write health state to %s: %s", HEALTH_STATE_PATH, e)


def monitor_loop(client) -> None:
    """Refresh the heartbeat and evaluate telemetry staleness on a fixed cadence.

    Runs independently of message arrival: a gateway that goes silent produces
    no callbacks at all, so nothing event-driven can notice its absence.
    """
    while True:
        time.sleep(MONITOR_INTERVAL_SECONDS)
        try:
            update_health_state(mqtt_connected=bool(client.is_connected()))
        except Exception as e:
            logger.warning("Health state refresh failed: %s", e)
        try:
            for entry in evaluate_telemetry_staleness():
                if entry.get('stale'):
                    logger.warning(
                        "Device %s has sent no telemetry for %ss (threshold %ss)",
                        entry['device_id'],
                        entry['age_seconds'],
                        DEFAULT_TELEMETRY_STALE_AFTER_SECONDS,
                    )
        except Exception as e:
            logger.error("Telemetry staleness evaluation failed: %s", e)


def on_connect(client, userdata, flags, rc):
    """Callback for when client connects to MQTT broker"""
    logger.debug(f"Connection callback called with rc={rc}")
    if rc == 0:
        logger.info("Connected to MQTT broker")
        update_health_state(
            mqtt_connected=True, last_connect_at=int(time.time())
        )
        result, mid = client.subscribe([
            (MQTT_TOPIC, 0),
            (MQTT_STATUS_TOPIC, 1),
            (MQTT_AVAILABILITY_TOPIC, 1),
            (MQTT_CHARGER_TOPIC, 0),
            (MQTT_EVENTS_TOPIC, 1),
        ])
        logger.info(
            "Subscribed to topics: %s, %s, %s, %s, and %s, result=%s, mid=%s",
            MQTT_TOPIC,
            MQTT_STATUS_TOPIC,
            MQTT_AVAILABILITY_TOPIC,
            MQTT_CHARGER_TOPIC,
            MQTT_EVENTS_TOPIC,
            result,
            mid
        )
    else:
        logger.error(f"Failed to connect to MQTT broker, return code {rc}")
        update_health_state(mqtt_connected=False)
        
        
def on_subscribe(client, userdata, mid, granted_qos):
    """Callback for when subscription is confirmed"""
    logger.info(f"Subscription confirmed: mid={mid}, granted_qos={granted_qos}")


def on_message(client, userdata, msg):
    """Callback for when a message is received"""
    try:
        payload = msg.payload.decode('utf-8')
        update_health_state(last_message_at=int(time.time()))
        logger.info(f"Received message on topic {msg.topic}")
        logger.debug(f"Payload: {payload}")

        if mqtt.topic_matches_sub(MQTT_AVAILABILITY_TOPIC, msg.topic):
            insert_availability_data(payload, msg.topic, msg.retain)
        elif mqtt.topic_matches_sub(MQTT_STATUS_TOPIC, msg.topic):
            insert_status_data(payload, msg.topic, msg.retain)
        elif mqtt.topic_matches_sub(MQTT_TOPIC, msg.topic):
            insert_telemetry_data(payload, msg.topic)
        elif mqtt.topic_matches_sub(MQTT_CHARGER_TOPIC, msg.topic):
            insert_charger_data(payload, msg.topic)
        elif mqtt.topic_matches_sub(MQTT_EVENTS_TOPIC, msg.topic):
            insert_event_data(payload, msg.topic)
        else:
            logger.warning("Ignoring message on unexpected topic: %s", msg.topic)
        
    except Exception as e:
        logger.error(f"Error processing message: {e}")


def on_disconnect(client, userdata, rc):
    """Callback for when client disconnects from MQTT broker"""
    logger.info("Disconnected from MQTT broker (rc=%s)", rc)
    update_health_state(
        mqtt_connected=False, last_disconnect_at=int(time.time())
    )


def main():
    """Main function"""
    logger.info("Starting BMS MQTT Logger")
    
    # Initialize database
    init_database()
    
    # Setup MQTT client
    client = mqtt.Client()
    client.username_pw_set(MQTT_USERNAME, MQTT_PASSWORD)
    client.on_connect = on_connect
    client.on_subscribe = on_subscribe
    client.on_message = on_message
    client.on_disconnect = on_disconnect
    
    # Enable detailed logging for MQTT client
    client.enable_logger(logger)

    # Bound the automatic reconnect paho performs after an established session
    # drops. The retry loop below covers the initial connect, which raises.
    client.reconnect_delay_set(
        min_delay=CONNECT_RETRY_MIN_SECONDS, max_delay=CONNECT_RETRY_MAX_SECONDS
    )

    update_health_state(mqtt_connected=False)
    monitor = threading.Thread(
        target=monitor_loop, args=(client,), name='monitor', daemon=True
    )
    monitor.start()

    # A broker that is slow to appear is an expected startup condition, not a
    # fatal one: exiting here left the container crash-looping while Docker
    # backed off, and DNS for a not-yet-started broker fails exactly this way.
    retry_delay = CONNECT_RETRY_MIN_SECONDS
    while True:
        try:
            logger.info(f"Connecting to MQTT broker at {MQTT_BROKER}:{MQTT_PORT}")
            client.connect(MQTT_BROKER, MQTT_PORT, 60)
            retry_delay = CONNECT_RETRY_MIN_SECONDS
            # Returns only on an explicit disconnect(); paho reconnects on its own.
            client.loop_forever()
            logger.info("MQTT loop ended, reconnecting")
        except KeyboardInterrupt:
            logger.info("Shutting down...")
            client.disconnect()
            return
        except Exception as e:
            update_health_state(mqtt_connected=False)
            logger.error(
                "MQTT connection failed (%s), retrying in %ss", e, retry_delay
            )
            time.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, CONNECT_RETRY_MAX_SECONDS)


if __name__ == "__main__":
    main()
