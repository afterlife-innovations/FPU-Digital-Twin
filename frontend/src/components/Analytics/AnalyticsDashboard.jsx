import React, { useState } from "react";
import { api } from "../../services/api";
import styles from "./AnalyticsDashboard.module.css";

const formatValue = (value, digits = 1) =>
  Number.isFinite(value) ? value.toFixed(digits) : "—";

const formatTimestamp = (value) => {
  if (!value) return "—";
  return `${new Intl.DateTimeFormat(undefined, {
    timeZone: "UTC",
    year: "numeric",
    month: "short",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(new Date(value))} UTC`;
};

function MetricCard({ title, value, unit, interpretation, detail }) {
  return (
    <article className={styles.metricCard}>
      <div className={styles.metricTitle}>{title}</div>
      <div className={styles.metricValue}>
        {value}
        {unit && <span>{unit}</span>}
      </div>
      {detail && <div className={styles.metricDetail}>{detail}</div>}
      <p className={styles.interpretation}>{interpretation}</p>
    </article>
  );
}

function LineChart({ title, data, valueKey, color, unit, description }) {
  const valid = (data || []).filter((row) => Number.isFinite(row[valueKey]));
  const width = 760;
  const height = 220;
  const margin = { top: 14, right: 12, bottom: 30, left: 48 };
  const plotWidth = width - margin.left - margin.right;
  const plotHeight = height - margin.top - margin.bottom;
  const values = valid.map((row) => row[valueKey]);
  const minimum = values.length ? Math.min(...values) : 0;
  const maximum = values.length ? Math.max(...values) : 1;
  const range = maximum - minimum || 1;
  const coordinates = valid.map((row, index) => {
    const x = margin.left + (index / Math.max(valid.length - 1, 1)) * plotWidth;
    const y = margin.top + ((maximum - row[valueKey]) / range) * plotHeight;
    return { x, y, row };
  });
  const linePoints = coordinates.map(({ x, y }) => `${x},${y}`).join(" ");

  return (
    <section className={styles.chartCard} aria-label={title}>
      <div className={styles.chartHeading}>
        <h3>{title}</h3>
        <span>{unit}</span>
      </div>
      {valid.length < 2 ? (
        <div className={styles.chartEmpty}>Not enough valid observations to plot.</div>
      ) : (
        <svg
          className={styles.chart}
          viewBox={`0 0 ${width} ${height}`}
          role="img"
          aria-label={`${title} over time`}
        >
          <line
            x1={margin.left}
            x2={width - margin.right}
            y1={margin.top + plotHeight}
            y2={margin.top + plotHeight}
            className={styles.axis}
          />
          <line
            x1={margin.left}
            x2={margin.left}
            y1={margin.top}
            y2={margin.top + plotHeight}
            className={styles.axis}
          />
          <text x="4" y={margin.top + 5} className={styles.axisLabel}>
            {formatValue(maximum, 1)}
          </text>
          <text x="4" y={margin.top + plotHeight} className={styles.axisLabel}>
            {formatValue(minimum, 1)}
          </text>
          <polyline
            points={linePoints}
            fill="none"
            stroke={color}
            strokeWidth="2"
            vectorEffect="non-scaling-stroke"
          />
          {coordinates.map(({ x, y, row }, index) => (
            <circle key={`${row.timestamp}-${index}`} cx={x} cy={y} r="2.2" fill={color}>
              <title>
                {formatTimestamp(row.timestamp)}: {formatValue(row[valueKey], 2)} {unit}
              </title>
            </circle>
          ))}
          <text x={margin.left} y={height - 7} className={styles.axisLabel}>
            {formatTimestamp(valid[0].timestamp)}
          </text>
          <text
            x={width - margin.right}
            y={height - 7}
            textAnchor="end"
            className={styles.axisLabel}
          >
            {formatTimestamp(valid[valid.length - 1].timestamp)}
          </text>
        </svg>
      )}
      {description && <p className={styles.chartDescription}>{description}</p>}
    </section>
  );
}

export function AnalyticsDashboard() {
  const [startDate, setStartDate] = useState("");
  const [endDate, setEndDate] = useState("");
  const [selectedFile, setSelectedFile] = useState(null);
  const [report, setReport] = useState(null);
  const [selectedPosition, setSelectedPosition] = useState("S1-P1");
  const [cellSeries, setCellSeries] = useState([]);
  const [loading, setLoading] = useState(false);
  const [cellLoading, setCellLoading] = useState(false);
  const [error, setError] = useState("");

  const exportAnalyticsPdf = () => {
    if (!report) return;

    const previousTitle = document.title;
    const sourceName = (report.source.file_name || "telemetry")
      .replace(/\.[^.]+$/, "")
      .replace(/[^a-z0-9_-]+/gi, "-")
      .replace(/^-+|-+$/g, "");
    const rangeName =
      startDate || endDate
        ? `${startDate || "all"}-to-${endDate || "all"}`
        : "all-dates";
    document.title = `${sourceName || "telemetry"}-analytics-${rangeName}-UTC`;

    const restoreTitle = () => {
      document.title = previousTitle;
      window.removeEventListener("afterprint", restoreTitle);
    };
    window.addEventListener("afterprint", restoreTitle, { once: true });
    window.print();
  };

  const filters = () => ({
    start_date: startDate || null,
    end_date: endDate || null,
  });

  const runAnalysis = async (event) => {
    event.preventDefault();
    setLoading(true);
    setError("");
    try {
      const requestFilters = {
        ...filters(),
        selected_position: selectedPosition,
      };
      const result = selectedFile
        ? await api.uploadTelemetryCsvToBlob(selectedFile, requestFilters)
        : await api.runTelemetryAnalytics(requestFilters);
      setReport(result);
      setCellSeries(result.cell_estimates.selected_series || []);
    } catch (requestError) {
      setError(requestError.message || "Telemetry analysis failed.");
    } finally {
      setLoading(false);
    }
  };

  const changePosition = async (position) => {
    setSelectedPosition(position);
    if (!report) return;
    setCellLoading(true);
    setError("");
    try {
      const result = await api.getCellAnalytics(position, filters());
      setCellSeries(result.series || []);
    } catch (requestError) {
      setCellSeries([]);
      setError(requestError.message || "Could not load this cell's history.");
    } finally {
      setCellLoading(false);
    }
  };

  const cells = report?.cell_estimates.latest || [];

  return (
    <main className={styles.page}>
      <div className={styles.pageHeading}>
        <div>
          <p className={styles.eyebrow}>LOCAL DUCKDB ELT</p>
          <h1>Telemetry Analytics</h1>
          <p className={styles.intro}>
            Analyze the backend export or upload a fresh telemetry CSV. Uploaded
            files are processed temporarily; date boundaries are interpreted in UTC.
          </p>
        </div>
        <div className={styles.pageActions}>
          <div className={styles.sourceTag}>
            Source: {selectedFile ? selectedFile.name : "backend telemetry export"}
          </div>
          {report && (
            <button
              type="button"
              className={styles.exportButton}
              onClick={exportAnalyticsPdf}
            >
              Export PDF
            </button>
          )}
        </div>
      </div>

      <form className={styles.filterBar} onSubmit={runAnalysis}>
        <label>
          From (UTC)
          <input
            type="date"
            value={startDate}
            max={endDate || undefined}
            onChange={(event) => setStartDate(event.target.value)}
          />
        </label>
        <label>
          Through (UTC, inclusive)
          <input
            type="date"
            value={endDate}
            min={startDate || undefined}
            onChange={(event) => setEndDate(event.target.value)}
          />
        </label>
        <label className={styles.uploadField}>
          Upload telemetry CSV (optional)
          <input
            type="file"
            accept=".csv,.gz,.zip,text/csv,application/gzip,application/zip"
            onChange={(event) => setSelectedFile(event.target.files?.[0] || null)}
          />
        </label>
        <button className={styles.runButton} type="submit" disabled={loading}>
          {loading
            ? "Loading and analyzing…"
            : selectedFile
              ? "Upload & Analyze CSV"
              : "Run ELT & Analyze"}
        </button>
        <span className={styles.filterHint}>
          Leave dates blank for all data. CSVs upload directly to private Vercel
          Blob storage. .csv, .gz, and .zip files are accepted; exports must
          include the full telemetry columns.
        </span>
      </form>

      {error && <div className={styles.errorBanner} role="alert">{error}</div>}
      {loading && (
        <div className={styles.loadingBanner} role="status">
          {selectedFile ? "Uploading the CSV and " : "Loading the CSV into "}
          DuckDB and preparing date-filtered metrics. This can take a little while.
        </div>
      )}

      {!report && !loading && (
        <div className={styles.emptyState}>
          Select an optional date range, optionally choose a full telemetry CSV,
          then run the analysis. It builds pack, series-group, and cell-estimate
          views in DuckDB.
        </div>
      )}

      {report && (
        <>
          <section className={styles.printReportHeader}>
            <h2>Telemetry Analytics Report</h2>
            <p>
              Source: {report.source.file_name}
              {" · "}Selected: {formatTimestamp(report.source.selected_from)}
              {" — "}{formatTimestamp(report.source.selected_through)}
              {" · "}UTC
            </p>
            <p>Generated: {formatTimestamp(new Date().toISOString())}</p>
          </section>
          <section className={styles.runSummary}>
            <div>
              <strong>{report.source.file_name}</strong>
              <span>
                {report.source.snapshots_in_range.toLocaleString()} pack snapshots
                {" · "}
                {report.source.source_rows.toLocaleString()} source rows
              </span>
            </div>
            <div>
              <strong>Selected data</strong>
              <span>
                {formatTimestamp(report.source.selected_from)}
                {" — "}
                {formatTimestamp(report.source.selected_through)}
              </span>
            </div>
            <div>
              <strong>{report.source.reloaded ? "Source refreshed" : "DuckDB cache reused"}</strong>
              <span>Last loaded {formatTimestamp(report.source.loaded_at)}</span>
            </div>
          </section>

          <section className={styles.metricGrid} aria-label="Analysis summaries">
            <MetricCard
              title="Coulombic efficiency"
              value={formatValue(report.efficiency.coulombic_efficiency_pct)}
              unit="%"
              detail={`${formatValue(report.efficiency.discharge_ah, 2)} Ah out / ${formatValue(report.efficiency.charge_ah, 2)} Ah in`}
              interpretation={report.efficiency.interpretation}
            />
            <MetricCard
              title="Round-trip efficiency"
              value={formatValue(report.efficiency.round_trip_efficiency_pct)}
              unit="%"
              detail={`${formatValue(report.efficiency.discharge_wh, 1)} Wh out / ${formatValue(report.efficiency.charge_wh, 1)} Wh in`}
              interpretation={report.efficiency.interpretation}
            />
            <MetricCard
              title="Series-group voltage balance"
              value={formatValue(report.voltage_balance.maximum_spread_mv)}
              unit="mV max spread"
              detail={`Group voltage range ${formatValue(report.voltage_balance.minimum_group_voltage_v, 3)}–${formatValue(report.voltage_balance.maximum_group_voltage_v, 3)} V`}
              interpretation={report.voltage_balance.interpretation}
            />
            <MetricCard
              title="Thermal behavior"
              value={formatValue(report.thermal.maximum_pack_ntc_temperature_c)}
              unit="°C max NTC"
              detail={`At/above 45°C: ${formatValue(report.thermal.time_at_or_above_45c_minutes)} min · load/rest rise: ${formatValue(report.thermal.temperature_rise_under_load_c)}°C`}
              interpretation={report.thermal.interpretation}
            />
            <MetricCard
              title="Resistance / degradation"
              value={formatValue(report.resistance.median_recorded_dcir_mohm, 2)}
              unit="mΩ median DCIR"
              detail={`Apparent pack resistance: ${formatValue(report.resistance.apparent_pack_resistance_median_mohm, 2)} mΩ · ${report.resistance.cells_with_changing_dcir} positions with changing recorded DCIR`}
              interpretation={`${report.resistance.interpretation} ${report.resistance.apparent_pack_resistance_interpretation}`}
            />
            <MetricCard
              title="Median depth of discharge"
              value={formatValue(report.cell_estimates.median_dod_percent)}
              unit="% DOD"
              detail={`${cells.length} cell positions in selected range`}
              interpretation={`${report.cell_estimates.dod_interpretation} ${report.cell_estimates.provenance}`}
            />
          </section>

          <section className={styles.section}>
            <div className={styles.sectionHeading}>
              <div>
                <h2>Pack and group trends</h2>
                <p>Series-group spread is calculated once per group, not once per repeated cell row.</p>
              </div>
            </div>
            <div className={styles.chartGrid}>
              <LineChart
                title="Pack voltage"
                data={report.charts.pack}
                valueKey="pack_voltage_v"
                color="#60a5fa"
                unit="V"
              />
              <LineChart
                title="Pack current"
                data={report.charts.pack}
                valueKey="pack_current_a"
                color="#a78bfa"
                unit="A"
              />
              <LineChart
                title="Series-group voltage spread"
                data={report.charts.voltage_balance}
                valueKey="spread_mv"
                color="#fbbf24"
                unit="mV"
                description={`Under load: ${formatValue(report.voltage_balance.median_spread_under_load_mv)} mV median · Near rest: ${formatValue(report.voltage_balance.median_spread_near_rest_mv)} mV median`}
              />
              <LineChart
                title="Lowest series-group voltage"
                data={report.charts.voltage_balance}
                valueKey="min_group_voltage_v"
                color="#fb7185"
                unit="V"
              />
              <LineChart
                title="Highest series-group voltage"
                data={report.charts.voltage_balance}
                valueKey="max_group_voltage_v"
                color="#34d399"
                unit="V"
              />
              <LineChart
                title="Pack NTC temperature"
                data={report.charts.pack}
                valueKey="temperature_c"
                color="#fb7185"
                unit="°C"
                description="One pack NTC is present in this export; this is not a spatial cell-temperature map."
              />
              <LineChart
                title="Apparent pack resistance at discharge load steps"
                data={report.charts.apparent_pack_resistance}
                valueKey="apparent_pack_resistance_mohm"
                color="#f97316"
                unit="mΩ"
                description="Estimated from short-interval pack voltage sag/current increases; it is not cell DCIR."
              />
            </div>
          </section>

          <section className={styles.section}>
            <div className={styles.sectionHeading}>
              <div>
                <h2>Cell estimate explorer</h2>
                <p>{report.cell_estimates.provenance}</p>
                {report.cell_estimates.selected_battery_codes.length > 1 && (
                  <p>
                    This position maps to multiple cell IDs in the selected range:
                    {" "}{report.cell_estimates.selected_battery_codes.join(", ")}.
                    Narrow the dates to inspect one cell at a time.
                  </p>
                )}
                <p>{report.cell_estimates.soc_interpretation}</p>
                <p>{report.cell_estimates.soh_interpretation}</p>
                <p>{report.cell_estimates.degradation_model_note}</p>
              </div>
              <label className={styles.cellPicker}>
                Cell position
                <select
                  value={selectedPosition}
                  onChange={(event) => changePosition(event.target.value)}
                >
                  {cells.map((cell) => (
                    <option key={cell.position} value={cell.position}>
                      {cell.position}{cell.battery_code ? ` · ${cell.battery_code}` : ""}
                    </option>
                  ))}
                </select>
              </label>
            </div>
            {cellLoading && <div className={styles.loadingBanner}>Loading cell history…</div>}
            <div className={styles.chartGrid}>
              <LineChart
                title={`${selectedPosition} estimated SOC`}
                data={cellSeries}
                valueKey="soc_percent"
                color="#34d399"
                unit="%"
                description="SOC is the observer estimate recorded at each timestamp."
              />
              <LineChart
                title={`${selectedPosition} estimated SOH`}
                data={cellSeries}
                valueKey="soh_percent"
                color="#38bdf8"
                unit="%"
                description="SOH can be absent when the observer has no usable cell baseline."
              />
              <LineChart
                title={`${selectedPosition} recorded DCIR`}
                data={cellSeries}
                valueKey="dcir_mohm"
                color="#c084fc"
                unit="mΩ"
                description="A flat series may be a passport baseline, not a changing in-field measurement."
              />
              <LineChart
                title={`${selectedPosition} series-group voltage`}
                data={cellSeries}
                valueKey="series_group_voltage_v"
                color="#fbbf24"
                unit="V"
                description="This voltage is shared by the series group; it does not distinguish its parallel cells."
              />
            </div>
            {cellSeries.length === 0 && !cellLoading && (
              <p className={styles.noCellData}>No cell history is available for this position in the selected range.</p>
            )}
          </section>

          <section className={styles.section}>
            <div className={styles.sectionHeading}>
              <div>
                <h2>Latest per-position estimates</h2>
                <p>Latest available estimate in the selected date range.</p>
              </div>
            </div>
            <div className={styles.tableWrap}>
              <table className={styles.cellTable}>
                <thead>
                  <tr>
                    <th>Position</th>
                    <th>Battery code</th>
                    <th>SOC estimate</th>
                    <th>SOH estimate</th>
                    <th>Capacity estimate</th>
                    <th>Recorded DCIR</th>
                    <th>As of</th>
                  </tr>
                </thead>
                <tbody>
                  {cells.map((cell) => (
                    <tr
                      key={cell.position}
                      className={cell.position === selectedPosition ? styles.selectedRow : ""}
                      onClick={() => changePosition(cell.position)}
                    >
                      <td>{cell.position}</td>
                      <td>{cell.battery_code || "—"}</td>
                      <td>{formatValue(cell.soc_percent)}%</td>
                      <td>{formatValue(cell.soh_percent)}%</td>
                      <td>{formatValue(cell.estimated_capacity_ah, 3)} Ah</td>
                      <td>{formatValue(cell.dcir_mohm, 2)} mΩ</td>
                      <td>{formatTimestamp(cell.timestamp)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>

          <section className={styles.qualityPanel}>
            <div className={styles.sectionHeading}>
              <div>
                <h2>Data quality and interpretation limits</h2>
                <p>These warnings travel with the analysis so estimates are not mistaken for direct measurements.</p>
              </div>
            </div>
            <div className={styles.qualityStats}>
              <span>{report.quality.gaps_over_60_seconds} gaps over 60 seconds</span>
              <span>{report.quality.out_of_order_source_transitions} source-order reversals</span>
              <span>{report.quality.unexpected_layout_snapshots} incomplete/duplicate layouts</span>
              <span>{report.quality.inconsistent_pack_snapshots} inconsistent pack snapshots</span>
              <span>{report.efficiency.excluded_gap_intervals} gaps excluded from efficiency integration</span>
            </div>
            {report.quality.warnings.length > 0 ? (
              <ul className={styles.warningList}>
                {report.quality.warnings.map((warning) => <li key={warning}>{warning}</li>)}
              </ul>
            ) : (
              <p className={styles.noWarnings}>No pipeline data-quality warnings were raised for this range.</p>
            )}
          </section>
        </>
      )}
    </main>
  );
}

export default AnalyticsDashboard;
