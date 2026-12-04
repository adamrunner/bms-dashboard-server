import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bms_mqtt_logger
import database_queries

DEVICE = "gw-e3aba4"
TOPIC = f"bms/events/{DEVICE}"
BOOT = "a1b2c3d4e5f60718"


def event_line(sequence=1, *, boot=BOOT, wall_time=1_796_300_000,
               event="sim_state_changed", severity="warn", **overrides):
    """One schema-v1 line shaped like the firmware's record_json()."""
    record = {
        "schema_version": 1,
        "boot_id": boot,
        "event_sequence": sequence,
        "uptime_ms": 1000 * sequence,
        "wall_time": wall_time,
        "time_source": "sntp" if wall_time is not None else "none",
        "component": "lte",
        "event": event,
        "severity": severity,
        "reason": "modem_poll",
        "details": {"from": "ready", "to": "not_inserted"},
    }
    record.update(overrides)
    return json.dumps(record, separators=(",", ":"))


def batch(*lines):
    return "".join(line + "\n" for line in lines)


class EventIngestTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / "events.db")
        self.original_paths = (
            database_queries.DATABASE_PATH, bms_mqtt_logger.DATABASE_PATH
        )
        database_queries.DATABASE_PATH = self.db_path
        bms_mqtt_logger.DATABASE_PATH = self.db_path
        database_queries.ensure_database_schema()
        self.health = mock.patch.object(bms_mqtt_logger, "update_health_state")
        self.health_state = self.health.start()

    def tearDown(self):
        self.health.stop()
        database_queries.DATABASE_PATH, bms_mqtt_logger.DATABASE_PATH = (
            self.original_paths
        )
        self.temp_dir.cleanup()

    def rows(self):
        conn = database_queries.create_db_connection()
        try:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM device_events ORDER BY id"
            )]
        finally:
            conn.close()

    def test_batch_is_stored_with_device_from_topic(self):
        result = bms_mqtt_logger.insert_event_data(
            batch(event_line(1), event_line(2, event="registration_changed",
                                            severity="info")),
            TOPIC,
        )
        self.assertEqual(result, {"inserted": 2, "duplicates": 0, "rejected": 0})
        first, second = self.rows()
        self.assertEqual(first["device_id"], DEVICE)
        self.assertEqual(first["boot_id"], BOOT)
        self.assertEqual(first["event_sequence"], 1)
        self.assertEqual(first["severity"], "warn")
        self.assertEqual(json.loads(first["details"]),
                         {"from": "ready", "to": "not_inserted"})
        self.assertEqual(second["event"], "registration_changed")

    def test_resent_events_are_dropped(self):
        payload = batch(event_line(1), event_line(2))
        bms_mqtt_logger.insert_event_data(payload, TOPIC)
        # A reset upload cursor re-sends old events alongside new ones.
        result = bms_mqtt_logger.insert_event_data(
            batch(event_line(2), event_line(3)), TOPIC
        )
        self.assertEqual(result, {"inserted": 1, "duplicates": 1, "rejected": 0})
        self.assertEqual([r["event_sequence"] for r in self.rows()], [1, 2, 3])

    def test_same_sequence_in_another_boot_or_device_is_distinct(self):
        bms_mqtt_logger.insert_event_data(batch(event_line(1)), TOPIC)
        bms_mqtt_logger.insert_event_data(
            batch(event_line(1, boot="ffffffff00000000")), TOPIC
        )
        bms_mqtt_logger.insert_event_data(
            batch(event_line(1)), "bms/events/gw-other"
        )
        self.assertEqual(len(self.rows()), 3)

    def test_unsynchronized_event_keeps_null_wall_time(self):
        bms_mqtt_logger.insert_event_data(
            batch(event_line(1, wall_time=None)), TOPIC
        )
        [row] = self.rows()
        self.assertIsNone(row["wall_time"])
        self.assertEqual(row["time_source"], "none")

    def test_bad_lines_are_rejected_without_losing_good_ones(self):
        bad = [
            "not json",
            "[1, 2]",
            event_line(1, schema_version=2),
            event_line(1, boot="bad boot id!"),
            event_line(0),
            event_line(1, severity="loud"),
            event_line(1, details=["not", "an", "object"]),
            event_line(1, component=""),
            event_line(1, uptime_ms="soon"),
            event_line(1, event="x" * 49),
        ]
        result = bms_mqtt_logger.insert_event_data(
            batch(*bad, event_line(7)) + "\n\n", TOPIC
        )
        self.assertEqual(
            result, {"inserted": 1, "duplicates": 0, "rejected": len(bad)}
        )
        self.assertEqual([r["event_sequence"] for r in self.rows()], [7])

    def test_bad_topic_device_and_oversized_payload_are_rejected(self):
        self.assertEqual(
            bms_mqtt_logger.insert_event_data(
                batch(event_line(1)), "bms/events/bad device"
            )["rejected"], 1
        )
        oversized = batch(event_line(1)) + " " * (
            bms_mqtt_logger.MAX_TELEMETRY_PAYLOAD_BYTES
        )
        self.assertEqual(
            bms_mqtt_logger.insert_event_data(oversized, TOPIC)["rejected"], 1
        )
        self.assertEqual(self.rows(), [])

    def test_on_message_routes_event_topic(self):
        message = mock.Mock(topic=TOPIC, payload=batch(event_line(1)).encode(),
                            retain=False)
        bms_mqtt_logger.on_message(None, None, message)
        self.assertEqual(len(self.rows()), 1)

    def test_counters_reach_health_state(self):
        bms_mqtt_logger.insert_event_data(batch(event_line(1)), TOPIC)
        counters = self.health_state.call_args.kwargs
        self.assertIn("events_inserted", counters)
        self.assertIn("events_rejected", counters)


if __name__ == "__main__":
    unittest.main()
