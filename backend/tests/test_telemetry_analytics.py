import csv
import gzip
import tempfile
import unittest
import zipfile
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.routers.analytics import router as analytics_router
from app.routers.analytics import _generate_vercel_blob_client_token
from app.routers.analytics import _prepare_csv_from_upload
from app.services.telemetry_analytics import run_telemetry_elt
from app.services.telemetry_analytics import _apparent_pack_resistance
from app.services.telemetry_logger import CSV_HEADERS


class TelemetryAnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.csv_path = self.root / "telemetry.csv"
        self.database_path = self.root / "analytics.duckdb"
        self._write_csv()

    def tearDown(self):
        self.temp_dir.cleanup()

    def _write_csv(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        currents = [4.0, 4.0, -4.0, -4.0]
        temperatures = [40.0, 46.0, 47.0, 44.0]
        with self.csv_path.open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=CSV_HEADERS)
            writer.writeheader()
            for sample, current in enumerate(currents):
                timestamp = (start + timedelta(seconds=sample * 10)).isoformat()
                for series in range(1, 9):
                    for parallel in range(1, 12):
                        position = f"S{series}-P{parallel}"
                        row = {header: "" for header in CSV_HEADERS}
                        row.update(
                            {
                                "Timestamp": timestamp,
                                "Timestamp_Epoch_s": str(
                                    (start + timedelta(seconds=sample * 10)).timestamp()
                                ),
                                "Delta_Time_s": "1.0",
                                "Pack_ID": "test-pack",
                                "Operating_Mode": (
                                    "CHARGING" if current > 0 else "DISCHARGING"
                                ),
                                "Pack_Voltage_V": "29.6",
                                "Pack_Current_A": str(current),
                                "Pack_Power_W": str(29.6 * current),
                                "Cumulative_Charge_Ah": "0",
                                "Cumulative_Discharge_Ah": "0",
                                "Cumulative_Charge_Wh": "0",
                                "Cumulative_Discharge_Wh": "0",
                                "Pack_Avg_Bank_Voltage_V": "3.7035",
                                "Pack_Min_Bank_Voltage_V": "3.700",
                                "Pack_Max_Bank_Voltage_V": "3.707",
                                "Pack_Voltage_Delta_mV": "7",
                                "Pack_NTC_Temperature_C": str(temperatures[sample]),
                                "Telemetry_Measurement_Level": "8S_SERIES_GROUP_MEASURED",
                                "Series_Group": f"S{series}",
                                "Series_Bank_Voltage_V": str(3.700 + series / 1000),
                                "Cell_Slot_Position": position,
                                "Cell_Series": str(series),
                                "Cell_Parallel": str(parallel),
                                "Battery_Code": f"cell-{series}-{parallel}",
                                "Cell_Nominal_Capacity_Ah": "2.5",
                                "Cell_Measured_Capacity_Ah": "2.3",
                                "Cell_Health_Status": "green",
                                "Cell_SOC_Percent": str(20 + sample),
                                "Cell_SOH_Percent": "90",
                                "Cell_Estimated_Capacity_Ah": "2.2",
                                "Cell_DCIR_mOhm": str(30 + parallel),
                            }
                        )
                        writer.writerow(row)

    def test_builds_pack_series_and_cell_views_and_reuses_cached_load(self):
        report = run_telemetry_elt(
            start_date=date(2026, 1, 1),
            end_date=date(2026, 1, 1),
            pack_id="test-pack",
            selected_position="S2-P3",
            csv_path=self.csv_path,
            database_path=self.database_path,
        )

        self.assertEqual(report["source"]["snapshots_in_range"], 4)
        self.assertEqual(report["quality"]["unexpected_layout_snapshots"], 0)
        self.assertEqual(report["efficiency"]["valid_intervals"], 2)
        self.assertAlmostEqual(report["efficiency"]["coulombic_efficiency_pct"], 100.0)
        self.assertAlmostEqual(report["efficiency"]["round_trip_efficiency_pct"], 100.0)
        self.assertEqual(report["cell_estimates"]["selected_position"], "S2-P3")
        self.assertEqual(len(report["cell_estimates"]["selected_series"]), 4)
        self.assertIn("median_dod_percent", report["cell_estimates"])
        self.assertIn("degradation model", report["cell_estimates"]["degradation_model_note"].lower())
        self.assertEqual(report["resistance"]["cells_with_changing_dcir"], 0)

        cached_report = run_telemetry_elt(
            start_date=date(2026, 1, 1),
            pack_id="test-pack",
            csv_path=self.csv_path,
            database_path=self.database_path,
        )
        self.assertFalse(cached_report["source"]["reloaded"])

    def test_excludes_long_gaps_from_energy_integration(self):
        with self.csv_path.open("a", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=CSV_HEADERS)
            start = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=100)
            for series in range(1, 9):
                for parallel in range(1, 12):
                    row = {header: "" for header in CSV_HEADERS}
                    row.update(
                        {
                            "Timestamp": start.isoformat(),
                            "Pack_ID": "test-pack",
                            "Operating_Mode": "DISCHARGING",
                            "Pack_Voltage_V": "29.6",
                            "Pack_Current_A": "-4",
                            "Pack_Power_W": "-118.4",
                            "Pack_NTC_Temperature_C": "44",
                            "Series_Bank_Voltage_V": str(3.700 + series / 1000),
                            "Cell_Slot_Position": f"S{series}-P{parallel}",
                            "Cell_Series": str(series),
                            "Cell_Parallel": str(parallel),
                        }
                    )
                    writer.writerow(row)

        report = run_telemetry_elt(
            start_date=date(2026, 1, 1),
            pack_id="test-pack",
            csv_path=self.csv_path,
            database_path=self.database_path,
        )

        self.assertEqual(report["quality"]["gaps_over_60_seconds"], 1)
        self.assertEqual(report["efficiency"]["excluded_gap_intervals"], 1)
        self.assertEqual(report["efficiency"]["valid_intervals"], 2)

    def test_empty_selected_date_range_is_reported(self):
        with self.assertRaisesRegex(ValueError, "No telemetry snapshots"):
            run_telemetry_elt(
                start_date=date(2026, 1, 2),
                end_date=date(2026, 1, 2),
                pack_id="test-pack",
                csv_path=self.csv_path,
                database_path=self.database_path,
            )

    def test_rejects_csv_missing_required_analytics_columns(self):
        self.csv_path.write_text("Timestamp,Pack_ID\n", encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "missing required columns"):
            run_telemetry_elt(
                pack_id="test-pack",
                csv_path=self.csv_path,
                database_path=self.database_path,
            )

    def test_voltage_sag_estimates_apparent_pack_resistance(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        rows = [
            {
                "timestamp": start,
                "timestamp_iso": start.isoformat(),
                "current_a": -1.0,
                "voltage_v": 29.5,
            },
            {
                "timestamp": start + timedelta(seconds=5),
                "timestamp_iso": (start + timedelta(seconds=5)).isoformat(),
                "current_a": -3.0,
                "voltage_v": 29.3,
            },
        ]

        estimates = _apparent_pack_resistance(rows)

        self.assertEqual(len(estimates), 1)
        self.assertAlmostEqual(
            estimates[0]["apparent_pack_resistance_mohm"], 100.0
        )

    def test_selected_position_reports_replacement_identity_changes(self):
        rows = []
        with self.csv_path.open(newline="", encoding="utf-8") as file:
            rows = list(csv.DictReader(file))
        for row in rows:
            if row["Timestamp"].endswith("00:00:30+00:00") and row["Cell_Slot_Position"] == "S2-P3":
                row["Battery_Code"] = "replacement-cell"
        with self.csv_path.open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=CSV_HEADERS)
            writer.writeheader()
            writer.writerows(rows)

        report = run_telemetry_elt(
            start_date=date(2026, 1, 1),
            pack_id="test-pack",
            selected_position="S2-P3",
            csv_path=self.csv_path,
            database_path=self.database_path,
        )

        self.assertEqual(
            report["cell_estimates"]["selected_battery_codes"],
            ["cell-2-3", "replacement-cell"],
        )
        self.assertTrue(
            any("maps to multiple battery codes" in warning for warning in report["quality"]["warnings"])
        )


class AnalyticsUploadTests(unittest.TestCase):
    def test_gzip_upload_is_decompressed_to_csv(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archive_path = root / "telemetry.gz"
            with gzip.open(archive_path, "wb") as archive:
                archive.write(b"Timestamp,Pack_ID\n2026-01-01,test-pack\n")

            csv_path = _prepare_csv_from_upload(archive_path, root)

            self.assertEqual(csv_path.name, "telemetry.csv")
            self.assertIn("test-pack", csv_path.read_text(encoding="utf-8"))

    def test_zip_upload_extracts_single_csv(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archive_path = root / "telemetry.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr(
                    "exports/telemetry.csv",
                    "Timestamp,Pack_ID\n2026-01-01,test-pack\n",
                )

            csv_path = _prepare_csv_from_upload(archive_path, root)

            self.assertEqual(csv_path.name, "telemetry.csv")
            self.assertIn("test-pack", csv_path.read_text(encoding="utf-8"))

    def test_generates_vercel_blob_client_token(self):
        with patch.dict(
            "os.environ",
            {
                "BLOB_READ_WRITE_TOKEN":
                    "vercel_blob_rw_teststore_0123456789abcdef",
            },
            clear=False,
        ):
            token = _generate_vercel_blob_client_token(
                "telemetry-uploads/telemetry.csv"
            )

        self.assertTrue(token.startswith("vercel_blob_client_teststore_"))

    def test_blob_upload_token_uses_the_same_foldered_pathname(self):
        app = FastAPI()
        app.include_router(analytics_router)
        client = TestClient(app)

        with patch.dict(
            "os.environ",
            {
                "BLOB_READ_WRITE_TOKEN":
                    "vercel_blob_rw_teststore_0123456789abcdef",
            },
            clear=False,
        ):
            response = client.post(
                "/analytics/blob/upload-token",
                json={
                    "type": "blob.generate-client-token",
                    "payload": {
                        "pathname": "telemetry-uploads/Pilot_Telemetry_Export.csv",
                        "multipart": True,
                    },
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            response.json()["clientToken"].startswith(
                "vercel_blob_client_teststore_"
            )
        )

    def test_blob_analysis_uses_a_dedicated_temp_duckdb(self):
        app = FastAPI()
        app.include_router(analytics_router)
        client = TestClient(app)
        observed_database_path = None

        class DownloadContext:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def __aiter__(self):
                async def chunks():
                    yield b"Timestamp,Pack_ID\n"

                return chunks()

        async def analyze_file(function, **kwargs):
            nonlocal observed_database_path
            observed_database_path = kwargs["database_path"]
            self.assertEqual(kwargs["csv_path"].read_text(encoding="utf-8"), "Timestamp,Pack_ID\n")
            return {"source": {"file_name": "telemetry.csv"}}

        with patch(
            "app.routers.analytics.blob.stream_blob",
            return_value=DownloadContext(),
        ), patch(
            "app.routers.analytics.blob.delete_blob",
            new_callable=AsyncMock,
        ), patch(
            "app.routers.analytics.run_in_threadpool",
            new_callable=AsyncMock,
            side_effect=analyze_file,
        ):
            response = client.post(
                "/analytics/blob/analyze",
                json={
                    "blob_url":
                        "https://store.private.blob.vercel-storage.com/telemetry.csv",
                    "filename": "telemetry.csv",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(observed_database_path)
        self.assertEqual(
            observed_database_path.name,
            "telemetry_analytics.duckdb",
        )
        self.assertFalse(observed_database_path.exists())

    def test_upload_analyzes_temporary_csv_and_cleans_it_up(self):
        app = FastAPI()
        app.include_router(analytics_router)
        client = TestClient(app)
        uploaded_path = None

        async def analyze_file(function, **kwargs):
            nonlocal uploaded_path
            self.assertIs(function, run_telemetry_elt)
            uploaded_path = kwargs["csv_path"]
            self.assertEqual(uploaded_path.read_bytes(), b"uploaded telemetry")
            return {"source": {}}

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch(
                "app.routers.analytics.UPLOAD_DIRECTORY", Path(temp_dir)
            ), patch(
                "app.routers.analytics.run_in_threadpool",
                new_callable=AsyncMock,
                side_effect=analyze_file,
            ):
                response = client.post(
                    "/analytics/upload",
                    params={"selected_position": "S2-P3"},
                    files={
                        "file": (
                            "fresh-export.csv",
                            BytesIO(b"uploaded telemetry"),
                            "text/csv",
                        )
                    },
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["source"]["file_name"], "fresh-export.csv")
        self.assertIsNotNone(uploaded_path)
        self.assertFalse(uploaded_path.exists())


if __name__ == "__main__":
    unittest.main()
