"""Unit tests for the built-in Spark/Iceberg Lakehouse connector."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from oparel.connectors.contracts import CatalogRequest, ProbeRequest
from oparel.connectors.host import check_connector, load_manifest
from oparel.connectors.observe_contracts import ObserveMetadataRequest, ObserveObjectRef
from oparel_connector_spark_iceberg.connector import create_connector


def _write_iceberg_table(
    warehouse: Path,
    namespace: str,
    table: str,
    fields: list[dict[str, object]],
    *,
    total_records: int = 42,
    snapshot_id: int = 1001,
) -> Path:
    meta_dir = warehouse / namespace / table / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    meta_path = meta_dir / "v1.metadata.json"
    meta = {
        "format-version": 2,
        "table-uuid": "00000000-0000-0000-0000-000000000001",
        "location": str(warehouse / namespace / table),
        "current-schema-id": 0,
        "schemas": [{"type": "struct", "schema-id": 0, "fields": fields}],
        "current-snapshot-id": snapshot_id,
        "snapshots": [
            {
                "snapshot-id": snapshot_id,
                "timestamp-ms": 1766950000000,
                "summary": {
                    "operation": "overwrite",
                    "total-records": str(total_records),
                    "total-files-size": "4096",
                },
            }
        ],
    }
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    return meta_path


class SparkIcebergConnectorTests(unittest.TestCase):
    def test_check_connector_available(self) -> None:
        check = check_connector("spark_iceberg")
        self.assertTrue(check.available)
        self.assertEqual(check.dialect, "spark")
        self.assertIn("discover_catalog", check.capabilities)
        self.assertIn("observe_metadata", check.capabilities)

    def test_warehouse_probe_discover_and_observe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            warehouse = Path(tmp) / "iceberg"
            _write_iceberg_table(
                warehouse,
                "gold",
                "carrier_sla_daily",
                [
                    {"id": 1, "name": "sim_day", "required": True, "type": "string"},
                    {"id": 2, "name": "shipment_events", "required": False, "type": "long"},
                    {"id": 3, "name": "on_time_rate", "required": False, "type": "double"},
                ],
                total_records=120,
                snapshot_id=777,
            )
            connector = create_connector(load_manifest("spark_iceberg"))
            url = warehouse.as_uri()

            probe = connector.probe(ProbeRequest(url=url, database="bilab"))
            self.assertEqual(probe.connector, "spark_iceberg")
            self.assertIn("1 tables", probe.edition or "")

            catalog = connector.discover_catalog(CatalogRequest(url=url, database="bilab"))
            self.assertEqual(catalog.dialect, "spark")
            self.assertEqual(len(catalog.objects), 1)
            obj = catalog.objects[0]
            self.assertEqual((obj.namespace, obj.name), ("gold", "carrier_sla_daily"))
            self.assertEqual(
                [f.name for f in obj.fields],
                ["sim_day", "shipment_events", "on_time_rate"],
            )
            self.assertEqual(obj.fields[1].data_type, "bigint")
            self.assertFalse(obj.fields[0].nullable)

            obs = connector.observe_metadata(
                ObserveMetadataRequest(
                    url=url,
                    database="bilab",
                    objects=(ObserveObjectRef(namespace="gold", object_name="carrier_sla_daily"),),
                )
            )
            self.assertEqual(len(obs.snapshots), 1)
            snap = obs.snapshots[0]
            self.assertIsNone(snap.note)
            self.assertEqual(snap.row_count, 120)
            self.assertEqual(snap.byte_size, 4096)
            self.assertIn("777", snap.version_token or "")
            self.assertIsNotNone(snap.schema_fingerprint)


if __name__ == "__main__":
    unittest.main()
