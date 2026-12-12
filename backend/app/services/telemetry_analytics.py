import csv
import math
import statistics
import threading
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

import duckdb


BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_CSV_PATH = BACKEND_DIR / "telemetry_export.csv"
DEFAULT_DATABASE_PATH = BACKEND_DIR / "analytics" / "telemetry_analytics.duckdb"
EXPECTED_CELL_ROWS = 88
EXPECTED_SERIES_GROUPS = 8
MAX_INTEGRATION_GAP_SECONDS = 60.0
TEMPERATURE_WARNING_C = 45.0
IDLE_CURRENT_THRESHOLD_A = 0.2
MAX_CHART_POINTS = 240
ELT_VERSION = 2
REQUIRED_CSV_COLUMNS = {
    "Timestamp",
    "Pack_ID",
    "BMS_Protocol",
    "Operating_Mode",
    "Pack_Voltage_V",
    "Pack_Current_A",
    "Pack_Power_W",
    "Delta_Time_s",
    "Cumulative_Charge_Ah",
    "Cumulative_Discharge_Ah",
    "Cumulative_Charge_Wh",
    "Cumulative_Discharge_Wh",
    "Pack_Avg_Bank_Voltage_V",
    "Pack_Min_Bank_Voltage_V",
    "Pack_Max_Bank_Voltage_V",
    "Pack_Voltage_Delta_mV",
    "Pack_NTC_Temperature_C",
    "Series_Bank_Voltage_V",
    "Cell_Slot_Position",
    "Cell_Series",
    "Cell_Parallel",
    "Battery_Code",
    "Cell_SOC_Percent",
    "Cell_SOH_Percent",
    "Cell_Estimated_Capacity_Ah",
    "Cell_Measured_Capacity_Ah",
    "Cell_DCIR_mOhm",
}

_database_lock = threading.Lock()


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _validate_csv_headers(csv_path: Path) -> None:
    try:
        with csv_path.open("r", newline="", encoding="utf-8-sig") as source:
            headers = next(csv.reader(source), None)
    except UnicodeDecodeError as exc:
        raise ValueError("The telemetry CSV must use UTF-8 encoding.") from exc

    if not headers:
        raise ValueError("The telemetry CSV is empty or has no header row.")
    if len(headers) != len(set(headers)):
        raise ValueError("The telemetry CSV contains duplicate column names.")

    missing = sorted(REQUIRED_CSV_COLUMNS.difference(headers))
    if missing:
        raise ValueError(
            "The telemetry CSV is missing required columns: " + ", ".join(missing)
        )


def _date_bounds(
    start_date: date | None, end_date: date | None
) -> tuple[datetime | None, datetime | None]:
    start = (
        datetime.combine(start_date, time.min, tzinfo=timezone.utc)
        if start_date is not None
        else None
    )
    end_exclusive = (
        datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=timezone.utc)
        if end_date is not None
        else None
    )
    if start is not None and end_exclusive is not None and start >= end_exclusive:
        raise ValueError("The end date must be on or after the start date.")
    return start, end_exclusive


def _ensure_loaded(
    connection: duckdb.DuckDBPyConnection,
    csv_path: Path,
) -> dict[str, Any]:
    stat = csv_path.stat()
    signature = {
        "source_path": str(csv_path),
        "source_size": stat.st_size,
        "source_mtime_ns": stat.st_mtime_ns,
    }

    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS analytics_metadata (
            source_path VARCHAR,
            source_size BIGINT,
            source_mtime_ns BIGINT,
            loaded_at TIMESTAMPTZ,
            source_rows BIGINT,
            valid_timestamp_rows BIGINT,
            pipeline_version INTEGER
        )
        """
    )
    connection.execute(
        "ALTER TABLE analytics_metadata ADD COLUMN IF NOT EXISTS pipeline_version INTEGER"
    )
    stored = connection.execute(
        """
        SELECT source_path, source_size, source_mtime_ns, loaded_at,
               source_rows, valid_timestamp_rows, pipeline_version
        FROM analytics_metadata
        LIMIT 1
        """
    ).fetchone()
    if (
        stored
        and stored[0] == signature["source_path"]
        and stored[1] == signature["source_size"]
        and stored[2] == signature["source_mtime_ns"]
        and stored[6] == ELT_VERSION
    ):
        return {
            "loaded_at": _iso(stored[3]),
            "source_rows": stored[4],
            "valid_timestamp_rows": stored[5],
            "reloaded": False,
        }

    connection.execute("BEGIN TRANSACTION")
    try:
        connection.execute(
            """
            CREATE OR REPLACE TABLE raw_telemetry AS
            SELECT row_number() OVER () AS source_row_number, *
            FROM read_csv_auto(?, header = true, all_varchar = true, sample_size = -1)
            """,
            [str(csv_path)],
        )
        connection.execute(
            """
            CREATE OR REPLACE TABLE staging_telemetry AS
            SELECT
                source_row_number,
                try_cast("Timestamp" AS TIMESTAMPTZ) AS timestamp_utc,
                try_cast("Pack_ID" AS VARCHAR) AS pack_id,
                try_cast("BMS_Protocol" AS VARCHAR) AS bms_protocol,
                try_cast("Operating_Mode" AS VARCHAR) AS operating_mode,
                try_cast("Pack_Voltage_V" AS DOUBLE) AS pack_voltage_v,
                try_cast("Pack_Current_A" AS DOUBLE) AS pack_current_a,
                try_cast("Pack_Power_W" AS DOUBLE) AS pack_power_w,
                try_cast("Delta_Time_s" AS DOUBLE) AS reported_delta_time_s,
                try_cast("Cumulative_Charge_Ah" AS DOUBLE) AS cumulative_charge_ah,
                try_cast("Cumulative_Discharge_Ah" AS DOUBLE) AS cumulative_discharge_ah,
                try_cast("Cumulative_Charge_Wh" AS DOUBLE) AS cumulative_charge_wh,
                try_cast("Cumulative_Discharge_Wh" AS DOUBLE) AS cumulative_discharge_wh,
                try_cast("Pack_Avg_Bank_Voltage_V" AS DOUBLE) AS pack_avg_bank_voltage_v,
                try_cast("Pack_Min_Bank_Voltage_V" AS DOUBLE) AS pack_min_bank_voltage_v,
                try_cast("Pack_Max_Bank_Voltage_V" AS DOUBLE) AS pack_max_bank_voltage_v,
                try_cast("Pack_Voltage_Delta_mV" AS DOUBLE) AS pack_voltage_delta_mv,
                try_cast("Pack_NTC_Temperature_C" AS DOUBLE) AS pack_ntc_temperature_c,
                try_cast("Series_Bank_Voltage_V" AS DOUBLE) AS series_bank_voltage_v,
                try_cast("Cell_Slot_Position" AS VARCHAR) AS cell_slot_position,
                try_cast("Cell_Series" AS INTEGER) AS cell_series,
                try_cast("Cell_Parallel" AS INTEGER) AS cell_parallel,
                try_cast("Battery_Code" AS VARCHAR) AS battery_code,
                try_cast("Cell_SOC_Percent" AS DOUBLE) AS cell_soc_percent,
                try_cast("Cell_SOH_Percent" AS DOUBLE) AS cell_soh_percent,
                try_cast("Cell_Estimated_Capacity_Ah" AS DOUBLE)
                    AS cell_estimated_capacity_ah,
                try_cast("Cell_Measured_Capacity_Ah" AS DOUBLE)
                    AS cell_measured_capacity_ah,
                try_cast("Cell_DCIR_mOhm" AS DOUBLE) AS cell_dcir_mohm
            FROM raw_telemetry
            """
        )
        connection.execute(
            """
            CREATE OR REPLACE TABLE cell_snapshots AS
            SELECT *
            FROM staging_telemetry
            WHERE timestamp_utc IS NOT NULL
              AND pack_id IS NOT NULL
              AND cell_slot_position IS NOT NULL
            QUALIFY row_number() OVER (
                PARTITION BY pack_id, timestamp_utc, cell_slot_position
                ORDER BY source_row_number
            ) = 1
            """
        )
        connection.execute(
            """
            CREATE OR REPLACE TABLE pack_snapshots AS
            WITH grouped AS (
                SELECT
                    pack_id,
                    timestamp_utc,
                    min(source_row_number) AS source_row_number,
                    first(operating_mode ORDER BY source_row_number) AS operating_mode,
                    first(pack_voltage_v ORDER BY source_row_number) AS pack_voltage_v,
                    first(pack_current_a ORDER BY source_row_number) AS pack_current_a,
                    first(pack_power_w ORDER BY source_row_number) AS pack_power_w,
                    min(reported_delta_time_s) AS reported_delta_time_s_min,
                    max(reported_delta_time_s) AS reported_delta_time_s_max,
                    min(cumulative_charge_ah) AS cumulative_charge_ah_min,
                    max(cumulative_charge_ah) AS cumulative_charge_ah_max,
                    min(cumulative_discharge_ah) AS cumulative_discharge_ah_min,
                    max(cumulative_discharge_ah) AS cumulative_discharge_ah_max,
                    min(cumulative_charge_wh) AS cumulative_charge_wh_min,
                    max(cumulative_charge_wh) AS cumulative_charge_wh_max,
                    min(cumulative_discharge_wh) AS cumulative_discharge_wh_min,
                    max(cumulative_discharge_wh) AS cumulative_discharge_wh_max,
                    first(pack_avg_bank_voltage_v ORDER BY source_row_number)
                        AS pack_avg_bank_voltage_v,
                    first(pack_min_bank_voltage_v ORDER BY source_row_number)
                        AS pack_min_bank_voltage_v,
                    first(pack_max_bank_voltage_v ORDER BY source_row_number)
                        AS pack_max_bank_voltage_v,
                    first(pack_voltage_delta_mv ORDER BY source_row_number)
                        AS pack_voltage_delta_mv,
                    first(pack_ntc_temperature_c ORDER BY source_row_number)
                        AS pack_ntc_temperature_c,
                    count(*) AS source_rows,
                    count(DISTINCT cell_slot_position) AS distinct_positions,
                    count(DISTINCT cell_series) AS distinct_series_groups,
                    count(DISTINCT pack_voltage_v) AS pack_voltage_variants,
                    count(DISTINCT pack_current_a) AS pack_current_variants,
                    count(DISTINCT operating_mode) AS operating_mode_variants
                FROM staging_telemetry
                WHERE timestamp_utc IS NOT NULL AND pack_id IS NOT NULL
                GROUP BY pack_id, timestamp_utc
            )
            SELECT
                *,
                epoch(timestamp_utc) - epoch(lag(timestamp_utc) OVER (
                    PARTITION BY pack_id ORDER BY timestamp_utc
                )) AS observed_delta_time_s
            FROM grouped
            """
        )
        connection.execute(
            """
            CREATE OR REPLACE TABLE series_snapshots AS
            SELECT
                pack_id,
                timestamp_utc,
                cell_series AS series_group,
                first(series_bank_voltage_v ORDER BY source_row_number)
                    AS series_bank_voltage_v,
                first(pack_ntc_temperature_c ORDER BY source_row_number)
                    AS pack_ntc_temperature_c,
                count(DISTINCT series_bank_voltage_v) AS voltage_variants,
                count(DISTINCT cell_slot_position) AS represented_positions
            FROM cell_snapshots
            WHERE cell_series IS NOT NULL
            GROUP BY pack_id, timestamp_utc, cell_series
            """
        )
        connection.execute(
            """
            CREATE OR REPLACE TABLE snapshot_quality AS
            SELECT
                pack_id,
                timestamp_utc,
                source_rows,
                distinct_positions,
                distinct_series_groups,
                pack_voltage_variants,
                pack_current_variants,
                operating_mode_variants,
                source_rows = 88 AND distinct_positions = 88
                    AND distinct_series_groups = 8 AS expected_layout,
                pack_voltage_variants = 1 AND pack_current_variants = 1
                    AND operating_mode_variants = 1 AS pack_fields_consistent
            FROM pack_snapshots
            """
        )
        counts = connection.execute(
            """
            SELECT
                (SELECT count(*) FROM raw_telemetry),
                (SELECT count(*) FROM staging_telemetry WHERE timestamp_utc IS NOT NULL)
            """
        ).fetchone()
        current_stat = csv_path.stat()
        if (
            current_stat.st_size != signature["source_size"]
            or current_stat.st_mtime_ns != signature["source_mtime_ns"]
        ):
            raise RuntimeError(
                "The telemetry CSV changed during ELT. Run the analysis again to load a stable file."
            )
        connection.execute("DELETE FROM analytics_metadata")
        connection.execute(
            """
            INSERT INTO analytics_metadata (
                source_path, source_size, source_mtime_ns, loaded_at,
                source_rows, valid_timestamp_rows, pipeline_version
            )
            VALUES (?, ?, ?, current_timestamp, ?, ?, ?)
            """,
            [
                signature["source_path"],
                signature["source_size"],
                signature["source_mtime_ns"],
                counts[0],
                counts[1],
                ELT_VERSION,
            ],
        )
        connection.execute("COMMIT")
    except Exception:
        connection.execute("ROLLBACK")
        raise

    return {
        "loaded_at": datetime.now(timezone.utc).isoformat(),
        "source_rows": counts[0],
        "valid_timestamp_rows": counts[1],
        "reloaded": True,
    }


def _trend(values: list[float]) -> tuple[float | None, float | None, str]:
    if len(values) < 4:
        return None, None, "There are too few valid observations to establish a trend."
    window = max(1, len(values) // 5)
    early = statistics.median(values[:window])
    late = statistics.median(values[-window:])
    delta = late - early
    if abs(delta) < max(abs(early) * 0.02, 0.01):
        direction = "remained broadly stable"
    elif delta > 0:
        direction = "increased"
    else:
        direction = "decreased"
    return early, late, direction


def _downsample(rows: list[dict[str, Any]], limit: int = MAX_CHART_POINTS) -> list[dict[str, Any]]:
    if len(rows) <= limit:
        return rows
    indices = sorted({round(i * (len(rows) - 1) / (limit - 1)) for i in range(limit)})
    return [rows[index] for index in indices]


def _integrate_window(
    pack_rows: list[dict[str, Any]],
) -> dict[str, float | int | None]:
    charge_ah = discharge_ah = charge_wh = discharge_wh = 0.0
    integrated_seconds = 0.0
    used_intervals = skipped_gaps = skipped_transitions = 0
    for left, right in zip(pack_rows, pack_rows[1:]):
        dt = (right["timestamp"] - left["timestamp"]).total_seconds()
        if dt <= 0:
            continue
        if dt > MAX_INTEGRATION_GAP_SECONDS:
            skipped_gaps += 1
            continue
        i1, i2 = left["current_a"], right["current_a"]
        p1, p2 = left["power_w"], right["power_w"]
        if i1 is None or i2 is None or p1 is None or p2 is None:
            skipped_transitions += 1
            continue
        if i1 * i2 < 0 or p1 * p2 < 0:
            skipped_transitions += 1
            continue
        current_ah = (i1 + i2) * 0.5 * dt / 3600.0
        power_wh = (p1 + p2) * 0.5 * dt / 3600.0
        if current_ah >= 0:
            charge_ah += current_ah
        else:
            discharge_ah += abs(current_ah)
        if power_wh >= 0:
            charge_wh += power_wh
        else:
            discharge_wh += abs(power_wh)
        used_intervals += 1
        integrated_seconds += dt
    return {
        "charge_ah": charge_ah,
        "discharge_ah": discharge_ah,
        "charge_wh": charge_wh,
        "discharge_wh": discharge_wh,
        "valid_intervals": used_intervals,
        "integrated_hours": integrated_seconds / 3600.0,
        "excluded_gap_intervals": skipped_gaps,
        "excluded_sign_transition_intervals": skipped_transitions,
        "coulombic_efficiency_pct": (
            discharge_ah / charge_ah * 100.0 if charge_ah > 0 else None
        ),
        "round_trip_efficiency_pct": (
            discharge_wh / charge_wh * 100.0 if charge_wh > 0 else None
        ),
    }


def _apparent_pack_resistance(
    pack_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    estimates = []
    for left, right in zip(pack_rows, pack_rows[1:]):
        dt = (right["timestamp"] - left["timestamp"]).total_seconds()
        if dt <= 0 or dt > MAX_INTEGRATION_GAP_SECONDS:
            continue
        if (
            left["current_a"] is None
            or right["current_a"] is None
            or left["voltage_v"] is None
            or right["voltage_v"] is None
        ):
            continue
        delta_current = right["current_a"] - left["current_a"]
        delta_voltage = right["voltage_v"] - left["voltage_v"]
        if (
            left["current_a"] < -IDLE_CURRENT_THRESHOLD_A
            and right["current_a"] < left["current_a"]
            and abs(delta_current) >= 1.0
            and delta_voltage < 0
        ):
            resistance_mohm = delta_voltage / delta_current * 1000.0
            if math.isfinite(resistance_mohm) and resistance_mohm > 0:
                estimates.append(
                    {
                        "timestamp": right["timestamp_iso"],
                        "apparent_pack_resistance_mohm": resistance_mohm,
                    }
                )
    return estimates


def _interpretation_text(
    charge_ah: float,
    discharge_ah: float,
    charge_wh: float,
    discharge_wh: float,
    ce: float | None,
    rte: float | None,
    gap_count: int,
    integrated_hours: float,
) -> str:
    if ce is None or rte is None:
        return (
            "Insufficient valid charge and discharge throughput was observed in this date range "
            "to calculate both ratios."
        )
    caveat = (
        " These are window-level estimates, not certified full-cycle efficiencies."
        if gap_count
        else " These are window-level estimates; confirm the selected window contains complete cycles."
    )
    return (
        f"Observed {charge_ah:.2f} Ah/{charge_wh:.2f} Wh charging and "
        f"{discharge_ah:.2f} Ah/{discharge_wh:.2f} Wh discharging; estimated CE is "
        f"{ce:.1f}% and RTE is {rte:.1f}% across {integrated_hours:.2f} hours of valid "
        f"intervals.{caveat} "
        "CE below 100% indicates charge not fully returned as charge in this window, with "
        "possible side reactions, rest/counter-electromotive effects, and coulomb counting "
        "drift. RTE is generally proportional to charge retention and voltage efficiency: "
        "higher internal resistance, high C-rate, or high temperature can increase IR loss "
        "and reduce RTE. These signs are consistent with established battery-loss relationships "
        "only when complete cycles, sign transitions, and gaps are adequately represented."
    )


def _query_cell_series(
    connection: duckdb.DuckDBPyConnection,
    pack_id: str,
    position: str,
    start: datetime | None,
    end_exclusive: datetime | None,
) -> list[dict[str, Any]]:
    conditions = ["pack_id = ?", "cell_slot_position = ?"]
    params: list[Any] = [pack_id, position]
    if start is not None:
        conditions.append("timestamp_utc >= ?")
        params.append(start)
    if end_exclusive is not None:
        conditions.append("timestamp_utc < ?")
        params.append(end_exclusive)
    rows = connection.execute(
        f"""
        SELECT timestamp_utc, battery_code, cell_soc_percent, cell_soh_percent,
               cell_estimated_capacity_ah, cell_measured_capacity_ah, cell_dcir_mohm,
               series_bank_voltage_v, pack_ntc_temperature_c
        FROM cell_snapshots
        WHERE {' AND '.join(conditions)}
        ORDER BY timestamp_utc
        """,
        params,
    ).fetchall()
    result = [
        {
            "timestamp": _iso(row[0]),
            "battery_code": row[1],
            "soc_percent": _number(row[2]),
            "soh_percent": _number(row[3]),
            "estimated_capacity_ah": _number(row[4]),
            "measured_capacity_ah": _number(row[5]),
            "dcir_mohm": _number(row[6]),
            "series_group_voltage_v": _number(row[7]),
            "pack_ntc_temperature_c": _number(row[8]),
        }
        for row in rows
    ]
    return _downsample(result)


def _cell_trend_interpretation(
    series: list[dict[str, Any]], field: str, label: str
) -> str:
    values = [
        row[field]
        for row in series
        if isinstance(row[field], (int, float)) and math.isfinite(row[field])
    ]
    early, late, direction = _trend(values)
    if early is None:
        return f"Too few {label} estimates are available to establish a trend."
    delta = late - early
    return (
        f"Median estimated {label} changed by {delta:+.1f} percentage points "
        f"({early:.1f}% to {late:.1f}% across the selected range). "
        + (
            f"This inverse or direct {label}-time relationship cannot establish a causal "
            "physical change because it is an observer estimate without controlled SOC or "
            "capacity calibration."
            if label == "SOH"
            else f"The {label}-time relationship reflects charging/discharging activity "
            "and observer calibration; it should be interpreted alongside pack current "
            "and voltage, not as an independent cell measurement."
        )
    )


def _soc_dod_interpretation(soc_values: list[float]) -> str:
    if not soc_values:
        return "No valid SOC estimates are available, so median DOD cannot be calculated."
    median_soc = statistics.median(soc_values)
    median_dod = 100.0 - median_soc
    return (
        f"Median depth of discharge is {median_dod:.1f}% (calculated as "
        f"100% minus the median SOC of {median_soc:.1f}%). "
        "DOD is directly associated with cycle-count lifetime sensitivity: deeper cycles "
        "generally accelerate cycle degradation; shallow cycles, with lower average DOD, "
        "usually provide more throughput before end-of-life, subject to temperature and C-rate."
    )


def _soh_change_interpretation(series: list[dict[str, Any]]) -> str:
    observations = [
        (row["timestamp"], row["soh_percent"])
        for row in series
        if row["timestamp"] and isinstance(row["soh_percent"], (int, float))
        and math.isfinite(row["soh_percent"])
    ]
    if len(observations) < 2:
        return "Too few SOH estimates are available to identify a genuine crest or trough."

    largest_up = (0.0, None)
    largest_down = (0.0, None)
    for left, right in zip(observations, observations[1:]):
        change = right[1] - left[1]
        if change > largest_up[0]:
            largest_up = (change, right[0])
        if change < largest_down[0]:
            largest_down = (change, right[0])

    parts = []
    if largest_up[0] >= 0.5:
        parts.append(
            f"the largest upward step was {largest_up[0]:.1f} percentage points "
            f"at {largest_up[1] or 'an unknown timestamp'}"
        )
    if largest_down[0] <= -0.5:
        parts.append(
            f"the largest downward step was {abs(largest_down[0]):.1f} percentage points "
            f"at {largest_down[1] or 'an unknown timestamp'}"
        )

    if not parts:
        return (
            "Estimated SOH varied without a material step; gradual SOH change is consistent "
            "with capacity-residual updates, while no rapid physical degradation is implied "
            "because no controlled aging test or direct capacity measurement is present."
        )
    return (
        "Sudden SOH crests/troughs are most likely observer or capacity-estimation resets "
        f"in this export: {'; '.join(parts)}. "
        "A physical SOH decrease should normally be gradual and monotonic over equivalent "
        "cycle and temperature stress. Rapid reversals are not characteristic of normal "
        "lithium-ion aging and should not be interpreted as real regeneration; verify repeated "
        "capacity measurements, SOC calibration, battery identity, and observer convergence."
    )


def run_telemetry_elt(
    start_date: date | None = None,
    end_date: date | None = None,
    pack_id: str | None = None,
    selected_position: str = "S1-P1",
    csv_path: Path = DEFAULT_CSV_PATH,
    database_path: Path = DEFAULT_DATABASE_PATH,
) -> dict[str, Any]:
    csv_path = Path(csv_path).resolve()
    database_path = Path(database_path).resolve()
    if not csv_path.is_file():
        raise FileNotFoundError(f"Telemetry CSV does not exist: {csv_path}")
    _validate_csv_headers(csv_path)
    start, end_exclusive = _date_bounds(start_date, end_date)
    database_path.parent.mkdir(parents=True, exist_ok=True)

    with _database_lock:
        connection = duckdb.connect(str(database_path))
        try:
            load_info = _ensure_loaded(connection, csv_path)
            if pack_id is None:
                pack_id = connection.execute(
                    """
                    SELECT pack_id
                    FROM pack_snapshots
                    GROUP BY pack_id
                    ORDER BY count(*) DESC
                    LIMIT 1
                    """
                ).fetchone()[0]
            conditions = ["pack_id = ?"]
            params: list[Any] = [pack_id]
            if start is not None:
                conditions.append("timestamp_utc >= ?")
                params.append(start)
            if end_exclusive is not None:
                conditions.append("timestamp_utc < ?")
                params.append(end_exclusive)
            where_sql = " AND ".join(conditions)
            pack_raw = connection.execute(
                f"""
                SELECT timestamp_utc, operating_mode, pack_voltage_v, pack_current_a,
                       pack_power_w, pack_ntc_temperature_c,
                       source_rows, distinct_positions, distinct_series_groups,
                       pack_voltage_variants, pack_current_variants,
                       operating_mode_variants
                FROM pack_snapshots
                WHERE {where_sql}
                ORDER BY timestamp_utc
                """,
                params,
            ).fetchall()
            if not pack_raw:
                raise ValueError("No telemetry snapshots were found for that pack and date range.")

            pack_rows = [
                {
                    "timestamp": row[0],
                    "timestamp_iso": _iso(row[0]),
                    "mode": row[1],
                    "voltage_v": _number(row[2]),
                    "current_a": _number(row[3]),
                    "power_w": _number(row[4]),
                    "temperature_c": _number(row[5]),
                    "source_rows": row[6],
                    "positions": row[7],
                    "series_groups": row[8],
                    "voltage_variants": row[9],
                    "current_variants": row[10],
                    "mode_variants": row[11],
                }
                for row in pack_raw
            ]
            selected_start = pack_rows[0]["timestamp"]
            selected_end = pack_rows[-1]["timestamp"]

            series_conditions = ["pack_id = ?", "timestamp_utc >= ?", "timestamp_utc <= ?"]
            series_params: list[Any] = [pack_id, selected_start, selected_end]
            series_raw = connection.execute(
                f"""
                SELECT timestamp_utc, series_group, series_bank_voltage_v,
                       represented_positions, voltage_variants
                FROM series_snapshots
                WHERE {' AND '.join(series_conditions)}
                ORDER BY timestamp_utc, series_group
                """,
                series_params,
            ).fetchall()
            groups_by_timestamp: dict[datetime, list[float]] = {}
            group_quality_issues = 0
            for row in series_raw:
                voltage = _number(row[2])
                if voltage is not None:
                    groups_by_timestamp.setdefault(row[0], []).append(voltage)
                if row[3] != 11 or row[4] != 1:
                    group_quality_issues += 1

            balance_points = []
            for pack_row in pack_rows:
                group_voltages = groups_by_timestamp.get(pack_row["timestamp"], [])
                if not group_voltages:
                    continue
                minimum = min(group_voltages)
                maximum = max(group_voltages)
                balance_points.append(
                    {
                        "timestamp": pack_row["timestamp_iso"],
                        "spread_mv": (maximum - minimum) * 1000.0,
                        "min_group_voltage_v": minimum,
                        "max_group_voltage_v": maximum,
                        "current_a": pack_row["current_a"],
                    }
                )

            integration = _integrate_window(pack_rows)
            apparent_resistance = _apparent_pack_resistance(pack_rows)
            spreads = [point["spread_mv"] for point in balance_points]
            temps = [
                row["temperature_c"]
                for row in pack_rows
                if row["temperature_c"] is not None
            ]
            load_temps = [
                row["temperature_c"]
                for row in pack_rows
                if row["temperature_c"] is not None
                and row["current_a"] is not None
                and abs(row["current_a"]) > IDLE_CURRENT_THRESHOLD_A
            ]
            rest_temps = [
                row["temperature_c"]
                for row in pack_rows
                if row["temperature_c"] is not None
                and row["current_a"] is not None
                and abs(row["current_a"]) <= IDLE_CURRENT_THRESHOLD_A
            ]
            load_spreads = [
                point["spread_mv"]
                for point in balance_points
                if point["current_a"] is not None
                and abs(point["current_a"]) > IDLE_CURRENT_THRESHOLD_A
            ]
            rest_spreads = [
                point["spread_mv"]
                for point in balance_points
                if point["current_a"] is not None
                and abs(point["current_a"]) <= IDLE_CURRENT_THRESHOLD_A
            ]

            valid_elapsed_seconds = 0.0
            time_above_warning_seconds = 0.0
            for left, right in zip(pack_rows, pack_rows[1:]):
                dt = (right["timestamp"] - left["timestamp"]).total_seconds()
                if 0 < dt <= MAX_INTEGRATION_GAP_SECONDS:
                    valid_elapsed_seconds += dt
                    if (
                        left["temperature_c"] is not None
                        and left["temperature_c"] >= TEMPERATURE_WARNING_C
                    ):
                        time_above_warning_seconds += dt

            quality_raw = connection.execute(
                f"""
                SELECT
                    count(*),
                    sum(CASE WHEN source_rows <> 88 OR distinct_positions <> 88
                                  OR distinct_series_groups <> 8 THEN 1 ELSE 0 END),
                    sum(CASE WHEN pack_voltage_variants <> 1
                                  OR pack_current_variants <> 1
                                  OR operating_mode_variants <> 1 THEN 1 ELSE 0 END),
                    sum(CASE WHEN observed_delta_time_s > 60 THEN 1 ELSE 0 END),
                    max(observed_delta_time_s),
                    count(DISTINCT reported_delta_time_s_min),
                    min(reported_delta_time_s_min),
                    max(reported_delta_time_s_max),
                    bool_or(coalesce(abs(cumulative_charge_ah_min), 0) > 0
                         OR coalesce(abs(cumulative_charge_ah_max), 0) > 0
                         OR coalesce(abs(cumulative_discharge_ah_min), 0) > 0
                         OR coalesce(abs(cumulative_discharge_ah_max), 0) > 0
                         OR coalesce(abs(cumulative_charge_wh_min), 0) > 0
                         OR coalesce(abs(cumulative_charge_wh_max), 0) > 0
                         OR coalesce(abs(cumulative_discharge_wh_min), 0) > 0
                         OR coalesce(abs(cumulative_discharge_wh_max), 0) > 0)
                FROM pack_snapshots
                WHERE {where_sql}
                """,
                params,
            ).fetchone()
            missing_raw = connection.execute(
                f"""
                SELECT
                    count(*),
                    count(*) FILTER (WHERE cell_soc_percent IS NULL),
                    count(*) FILTER (WHERE cell_soh_percent IS NULL),
                    count(*) FILTER (WHERE cell_dcir_mohm IS NULL),
                    count(*) FILTER (WHERE cell_estimated_capacity_ah IS NULL),
                    count(DISTINCT cell_slot_position)
                FROM cell_snapshots
                WHERE {where_sql}
                """,
                params,
            ).fetchone()
            out_of_order = connection.execute(
                f"""
                WITH selected AS (
                    SELECT timestamp_utc, source_row_number,
                           lag(timestamp_utc) OVER (ORDER BY source_row_number) AS previous
                    FROM pack_snapshots
                    WHERE {where_sql}
                )
                SELECT count(*) FILTER (WHERE timestamp_utc < previous) FROM selected
                """,
                params,
            ).fetchone()[0] or 0

            dcirs = connection.execute(
                f"""
                SELECT cell_slot_position, min(cell_dcir_mohm), max(cell_dcir_mohm),
                       count(DISTINCT cell_dcir_mohm)
                FROM cell_snapshots
                WHERE {where_sql}
                GROUP BY cell_slot_position
                """,
                params,
            ).fetchall()
            dynamic_dcir_cells = sum(
                1 for row in dcirs if row[3] is not None and row[3] > 1
            )
            dcir_median = _number(
                connection.execute(
                    f"""
                    SELECT median(cell_dcir_mohm)
                    FROM cell_snapshots
                    WHERE {where_sql}
                    """,
                    params,
                ).fetchone()[0]
            )
            dcir_trend_raw = connection.execute(
                f"""
                SELECT timestamp_utc, median(cell_dcir_mohm)
                FROM cell_snapshots
                WHERE {where_sql}
                GROUP BY timestamp_utc
                ORDER BY timestamp_utc
                """,
                params,
            ).fetchall()
            dcir_time_values = [
                _number(row[1]) for row in dcir_trend_raw if row[1] is not None
            ]
            protocols = connection.execute(
                f"""
                SELECT DISTINCT bms_protocol
                FROM cell_snapshots
                WHERE {where_sql}
                ORDER BY bms_protocol
                """,
                params,
            ).fetchall()
            latest_cells = connection.execute(
                f"""
                SELECT cell_slot_position, battery_code, cell_soc_percent, cell_soh_percent,
                       cell_estimated_capacity_ah, cell_dcir_mohm, timestamp_utc
                FROM cell_snapshots
                WHERE {where_sql}
                QUALIFY row_number() OVER (
                    PARTITION BY cell_slot_position ORDER BY timestamp_utc DESC
                ) = 1
                ORDER BY cell_slot_position
                """,
                params,
            ).fetchall()
            selected_cell = _query_cell_series(
                connection, pack_id, selected_position, start, end_exclusive
            )
            identity_conditions = [
                "pack_id = ?",
                "cell_slot_position = ?",
                "battery_code IS NOT NULL",
            ]
            identity_params: list[Any] = [pack_id, selected_position]
            if start is not None:
                identity_conditions.append("timestamp_utc >= ?")
                identity_params.append(start)
            if end_exclusive is not None:
                identity_conditions.append("timestamp_utc < ?")
                identity_params.append(end_exclusive)
            selected_cell_codes = [
                row[0]
                for row in connection.execute(
                    f"""
                    SELECT DISTINCT battery_code
                    FROM cell_snapshots
                    WHERE {' AND '.join(identity_conditions)}
                    ORDER BY battery_code
                    """,
                    identity_params,
                ).fetchall()
            ]
            metadata = connection.execute(
                "SELECT min(timestamp_utc), max(timestamp_utc) FROM pack_snapshots WHERE pack_id = ?",
                [pack_id],
            ).fetchone()
        finally:
            connection.close()

    snapshot_count = len(pack_rows)
    intervals = [
        (right["timestamp"] - left["timestamp"]).total_seconds()
        for left, right in zip(pack_rows, pack_rows[1:])
    ]
    gaps_over_60 = sum(1 for gap in intervals if gap > MAX_INTEGRATION_GAP_SECONDS)
    valid_temperatures = len(temps)
    temp_early, temp_late, temp_direction = _trend(temps)
    spread_early, spread_late, spread_direction = _trend(spreads)
    dcir_early, dcir_late, dcir_direction = _trend(dcir_time_values)
    apparent_resistance_values = [
        point["apparent_pack_resistance_mohm"] for point in apparent_resistance
    ]
    apparent_early, apparent_late, apparent_direction = _trend(
        apparent_resistance_values
    )
    load_temp_median = statistics.median(load_temps) if load_temps else None
    rest_temp_median = statistics.median(rest_temps) if rest_temps else None
    load_temp_rise = (
        load_temp_median - rest_temp_median
        if load_temp_median is not None and rest_temp_median is not None
        else None
    )

    if spread_early is None:
        balance_interpretation = "Insufficient series-group readings to establish a voltage-balance trend."
    else:
        balance_interpretation = (
            f"The observed median group spread {spread_direction} by "
            f"{abs(spread_late - spread_early):.1f} mV, "
            f"from {spread_early:.1f} mV to {spread_late:.1f} mV in this range. "
            f"Median spread was {statistics.median(load_spreads):.1f} mV under load and "
            f"{statistics.median(rest_spreads):.1f} mV near rest. "
            "Voltage spread should be directly proportional to total current when series "
            "groups have unequal resistance: stronger IR mismatch produces a larger loaded "
            "spread, while SOC/capacity mismatch mainly persists near rest and near voltage "
            "limits. This is consistent with standard series-group voltage-balance behavior."
            if load_spreads and rest_spreads
            else (
                f"The median group spread changed by {spread_late - spread_early:+.1f} mV "
                f"({spread_early:.1f} mV to {spread_late:.1f} mV) across this range."
            )
        )
    if temp_early is None:
        thermal_interpretation = "Insufficient valid temperature samples to establish a thermal trend."
    else:
        thermal_interpretation = (
            f"The pack NTC median temperature {temp_direction} by "
            f"{abs(temp_late - temp_early):.1f} C, from {temp_early:.1f} C to "
            f"{temp_late:.1f} C; maximum was {max(temps):.1f} C. "
            f"Estimated time at/above {TEMPERATURE_WARNING_C:.0f} C was "
            f"{time_above_warning_seconds / 60.0:.1f} minutes, excluding long gaps."
            + (
                f" Median NTC temperature was {load_temp_median:.1f} C under load and "
                f"{rest_temp_median:.1f} C near rest ({load_temp_rise:+.1f} C difference)."
                " NTC temperature is expected to rise with absolute current and duration "
                "through I-squared-R and polarization losses; a load-minus-rest rise is direct "
                "thermal evidence of operating heat, while a persistent high rest temperature "
                "suggests self-heating, environmental heat, or cooling limitation."
                if load_temp_rise is not None
                else " There were not enough load and rest readings to compare temperatures."
            )
        )
    if dcir_median is None:
        resistance_interpretation = "No valid DCIR values are available in this date range."
    elif dynamic_dcir_cells == 0:
        resistance_interpretation = (
            f"Recorded DCIR median is {dcir_median:.2f} mOhm, but no cell's DCIR changed "
            "within this range; this may be baseline/metadata rather than a field trend."
        )
    elif dcir_early is None:
        resistance_interpretation = (
            f"DCIR varies for {dynamic_dcir_cells} cell position(s), but there are too few "
            "points to establish whether resistance is rising or falling."
        )
    else:
        resistance_interpretation = (
            f"The median recorded DCIR changed by {dcir_late - dcir_early:+.2f} mOhm "
            f"({dcir_early:.2f} mOhm to {dcir_late:.2f} mOhm) across the selected "
            f"range; {dynamic_dcir_cells} cell position(s) have changing recorded values. "
            "Temperature and SOC are inversely/correspondingly influential in standard DCIR "
            "relationships: colder operation generally increases resistance, while an apparent "
            "warm-load decrease can reflect temperature or pulse-method effects. "
            "The CSV does not identify whether these values are direct measurements or estimates."
        )
    if apparent_early is not None:
        apparent_median = statistics.median(apparent_resistance_values)
        apparent_resistance_interpretation = (
            f"The apparent pack resistance estimate {apparent_direction} by "
            f"{abs(apparent_late - apparent_early):.2f} mOhm, from "
            f"{apparent_early:.2f} mOhm to {apparent_late:.2f} mOhm across "
            f"{len(apparent_resistance)} qualifying discharge load steps. "
            f"The median is {apparent_median:.2f} mOhm. "
            "It is computed from each adjacent 1-second pack snapshot as "
            "R = 1000 x (V_right - V_left) / (I_right - I_left), retaining only "
            "a negative discharge-current increase of at least 1 A. "
            "The reported value is therefore a transient whole-pack voltage-sag proxy; "
            "it is not the arithmetic average of 40-50 mOhm passport cell DCIR values. "
            "The 8 series sections and 11 parallel branches make the pack resistance a "
            "different equivalent quantity from a per-cell value. The parallel combination "
            "reduces resistance within a series group, and eight groups add approximately "
            "in series. A lower transient estimate can therefore occur because the method "
            "captures the sampled immediate voltage sag, not a full pulse DCIR plateau, and "
            "because BMS resolution, SOC, temperature, pulse duration, and contact/interconnect "
            "state affect deltaV/deltaI."
        )
    elif apparent_resistance:
        apparent_resistance_interpretation = (
            f"{len(apparent_resistance)} qualifying discharge load step(s) were found, "
            "but there are too few to establish a trend. "
            "Each estimate is R = 1000 x deltaV/deltaI at the current step, so its "
            "magnitude depends on both voltage sampling and transient polarization."
        )
    else:
        apparent_resistance_interpretation = (
            "No qualifying discharge load steps were found to estimate pack-level voltage sag."
        )
    warnings = [
        "Series-group voltage is repeated across parallel cell rows; it is not an independent cell-voltage measurement."
    ]
    if pack_rows and all(row["temperature_c"] is not None for row in pack_rows):
        warnings.append(
            "Temperature is one pack NTC reading repeated on rows; spatial cell-temperature comparisons are unavailable."
        )
    if dynamic_dcir_cells == 0 and dcir_median is not None:
        warnings.append(
            "DCIR did not vary per position in the selected window; treat it as a recorded baseline, not a live resistance trend."
        )
    if dcir_median is not None:
        warnings.append(
            "The CSV does not identify DCIR provenance; recorded DCIR may be a passport baseline or observer value rather than a direct field measurement."
        )
    if missing_raw[0]:
        for field_name, missing_count in (
            ("SOC", missing_raw[1]),
            ("SOH", missing_raw[2]),
            ("DCIR", missing_raw[3]),
            ("estimated capacity", missing_raw[4]),
        ):
            if missing_count:
                missing_pct = missing_count / missing_raw[0] * 100.0
                warnings.append(
                    f"{field_name} is missing from {missing_pct:.1f}% of cell rows in this date range."
                )
    if missing_raw[5] < EXPECTED_CELL_ROWS:
        warnings.append(
            f"Only {missing_raw[5]} distinct cell positions have data in this date range; expected {EXPECTED_CELL_ROWS}."
        )
    if len(selected_cell_codes) > 1:
        warnings.append(
            f"{selected_position} maps to multiple battery codes in this range; its chart spans a cell replacement and should not be read as one cell's continuous trend."
        )
    protocol_names = [row[0] for row in protocols if row[0]]
    if "RS485-to-TTL" in protocol_names:
        warnings.append(
            "The RS485-to-TTL raw-ingest path populates DCIR from observer cell parameters, which can include passport baselines."
        )
    if len(protocol_names) > 1:
        warnings.append(
            "Multiple BMS protocol labels occur in this range; DCIR changes may reflect different ingestion paths as well as a physical trend."
        )
    if gaps_over_60:
        warnings.append(
            f"{gaps_over_60} interval(s) longer than {MAX_INTEGRATION_GAP_SECONDS:.0f} seconds were excluded from time and efficiency integration."
        )
    if not quality_raw[8]:
        warnings.append(
            "Exported cumulative Ah/Wh counters contain only zero values; window throughput was integrated from signed current and power instead."
        )
    if quality_raw[5] == 1:
        warnings.append(
            "Exported Delta_Time_s is constant; actual UTC timestamps were used for elapsed-time calculations."
        )
    if out_of_order:
        warnings.append(
            f"{out_of_order} source-order timestamp transition(s) were found; analysis sorts snapshots by UTC before calculating trends."
        )

    latest_cell_list = [
        {
            "position": row[0],
            "battery_code": row[1],
            "soc_percent": _number(row[2]),
            "soh_percent": _number(row[3]),
            "estimated_capacity_ah": _number(row[4]),
            "dcir_mohm": _number(row[5]),
            "timestamp": _iso(row[6]),
        }
        for row in latest_cells
    ]
    data_rows = [
        {
            "timestamp": row["timestamp_iso"],
            "pack_voltage_v": row["voltage_v"],
            "pack_current_a": row["current_a"],
            "pack_power_w": row["power_w"],
            "temperature_c": row["temperature_c"],
        }
        for row in pack_rows
    ]
    balance_data = [
        {
            "timestamp": point["timestamp"],
            "spread_mv": round(point["spread_mv"], 3),
            "min_group_voltage_v": round(point["min_group_voltage_v"], 4),
            "max_group_voltage_v": round(point["max_group_voltage_v"], 4),
        }
        for point in balance_points
    ]
    cell_soc_values = [
        _number(row[2]) for row in latest_cells if row[2] is not None
    ]
    cell_soh_values = [
        _number(row[3]) for row in latest_cells if row[3] is not None
    ]

    return {
        "source": {
            "file_name": csv_path.name,
            "source_rows": load_info["source_rows"],
            "valid_timestamp_rows": load_info["valid_timestamp_rows"],
            "snapshots_in_range": snapshot_count,
            "loaded_at": load_info["loaded_at"],
            "reloaded": load_info["reloaded"],
            "available_from": _iso(metadata[0]),
            "available_through": _iso(metadata[1]),
            "selected_from": _iso(selected_start),
            "selected_through": _iso(selected_end),
            "timezone": "UTC",
        },
        "quality": {
            "bms_protocols": protocol_names,
            "invalid_timestamp_rows": load_info["source_rows"] - load_info["valid_timestamp_rows"],
            "unexpected_layout_snapshots": int(quality_raw[1] or 0),
            "inconsistent_pack_snapshots": int(quality_raw[2] or 0),
            "gaps_over_60_seconds": gaps_over_60,
            "largest_gap_seconds": _number(quality_raw[4]),
            "out_of_order_source_transitions": int(out_of_order),
            "cell_rows_in_range": missing_raw[0],
            "cell_positions_found": missing_raw[5],
            "missing_soc_percent": missing_raw[1],
            "missing_soh_percent": missing_raw[2],
            "missing_dcir_mohm": missing_raw[3],
            "missing_estimated_capacity_ah": missing_raw[4],
            "valid_elapsed_hours": valid_elapsed_seconds / 3600.0,
            "excluded_group_measurement_issues": group_quality_issues,
            "warnings": warnings,
        },
        "efficiency": {
            **integration,
            "interpretation": _interpretation_text(
                integration["charge_ah"],
                integration["discharge_ah"],
                integration["charge_wh"],
                integration["discharge_wh"],
                integration["coulombic_efficiency_pct"],
                integration["round_trip_efficiency_pct"],
                gaps_over_60,
                integration["integrated_hours"],
            ),
        },
        "voltage_balance": {
            "minimum_group_voltage_v": min(
                (point["min_group_voltage_v"] for point in balance_points), default=None
            ),
            "maximum_group_voltage_v": max(
                (point["max_group_voltage_v"] for point in balance_points), default=None
            ),
            "maximum_spread_mv": max(spreads, default=None),
            "median_spread_mv": statistics.median(spreads) if spreads else None,
            "median_spread_under_load_mv": (
                statistics.median(load_spreads) if load_spreads else None
            ),
            "median_spread_near_rest_mv": (
                statistics.median(rest_spreads) if rest_spreads else None
            ),
            "interpretation": balance_interpretation,
        },
        "thermal": {
            "maximum_pack_ntc_temperature_c": max(temps, default=None),
            "median_pack_ntc_temperature_c": (
                statistics.median(temps) if temps else None
            ),
            "median_temperature_under_load_c": load_temp_median,
            "median_temperature_near_rest_c": rest_temp_median,
            "temperature_rise_under_load_c": load_temp_rise,
            "time_at_or_above_45c_minutes": time_above_warning_seconds / 60.0,
            "valid_temperature_snapshots": valid_temperatures,
            "valid_elapsed_hours": valid_elapsed_seconds / 3600.0,
            "interpretation": thermal_interpretation,
        },
        "resistance": {
            "median_recorded_dcir_mohm": dcir_median,
            "cells_with_changing_dcir": dynamic_dcir_cells,
            "cells_with_dcir": sum(1 for row in dcirs if row[1] is not None),
            "interpretation": resistance_interpretation,
            "apparent_pack_resistance_median_mohm": (
                statistics.median(apparent_resistance_values)
                if apparent_resistance_values
                else None
            ),
            "apparent_pack_resistance_interpretation": apparent_resistance_interpretation,
        },
        "cell_estimates": {
            "latest": latest_cell_list,
            "median_dod_percent": (
                100.0 - statistics.median(cell_soc_values)
                if cell_soc_values
                else None
            ),
            "dod_interpretation": _soc_dod_interpretation(cell_soc_values),
            "selected_position": selected_position,
            "selected_battery_codes": selected_cell_codes,
            "selected_series": selected_cell,
            "provenance": "Cell SOC/SOH values are logged estimates from the telemetry observer, not independent BMS cell measurements.",
            "soc_interpretation": (
                "This position maps to multiple battery codes in the selected range; narrow the dates before interpreting one cell's SOC trend."
                if len(selected_cell_codes) > 1
                else _cell_trend_interpretation(selected_cell, "soc_percent", "SOC")
            ),
            "soh_interpretation": (
                "This position maps to multiple battery codes in the selected range; narrow the dates before interpreting one cell's SOH trend."
                if len(selected_cell_codes) > 1
                else _cell_trend_interpretation(selected_cell, "soh_percent", "SOH")
            )
            + " "
            + _soh_change_interpretation(selected_cell),
            "degradation_model_note": (
                "A lifetime-throughput estimate requires a degradation model that combines "
                "equivalent full cycles or Ah throughput, DOD, C-rate, temperature exposure, "
                "calendar age, and end-of-life SOH/capacity threshold. Current telemetry can "
                "support model inputs, but it does not by itself establish remaining lifetime."
            ),
        },
        "charts": {
            "pack": _downsample(data_rows),
            "voltage_balance": _downsample(balance_data),
            "apparent_pack_resistance": _downsample(apparent_resistance),
        },
    }


def read_cell_series(
    position: str,
    start_date: date | None = None,
    end_date: date | None = None,
    pack_id: str | None = None,
    database_path: Path = DEFAULT_DATABASE_PATH,
) -> dict[str, Any]:
    database_path = Path(database_path).resolve()
    if not database_path.is_file():
        raise FileNotFoundError("Run telemetry analysis before requesting cell history.")
    start, end_exclusive = _date_bounds(start_date, end_date)
    with _database_lock:
        connection = duckdb.connect(str(database_path))
        try:
            if pack_id is None:
                pack_id = connection.execute(
                    """
                    SELECT pack_id
                    FROM pack_snapshots
                    GROUP BY pack_id
                    ORDER BY count(*) DESC
                    LIMIT 1
                    """
                ).fetchone()[0]
            series = _query_cell_series(connection, pack_id, position, start, end_exclusive)
        finally:
            connection.close()
    if not series:
        raise ValueError(f"No telemetry for {position} exists in the selected date range.")
    return {"pack_id": pack_id, "position": position, "series": series}
