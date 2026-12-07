import csv
import html
import io
import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from openpyxl import Workbook
from openpyxl.chart import LineChart, Reference
from openpyxl.styles import Alignment, Font, PatternFill


PREFERRED_COLUMN_ORDER = [
    "fecha_hora",
    "timestamp_ms",
    "tiempo_transcurrido_s",
    "temp1",
    "temp2",
    "hum1",
    "hum2",
    "co2",
    "luz_uv",
    "luz1",
    "luz2",
    "nivel_tanque",
    "bomba",
    "vent1",
    "vent2",
    "calor",
    "ph_tanque",
    "ec_tanque",
    "n_tanque",
    "p_tanque",
    "k_tanque",
]
for _idx in range(1, 7):
    PREFERRED_COLUMN_ORDER.extend([
        f"hum_suelo{_idx}",
        f"temp_suelo{_idx}",
        f"ec_suelo{_idx}",
        f"ph_suelo{_idx}",
        f"n_suelo{_idx}",
        f"p_suelo{_idx}",
        f"k_suelo{_idx}",
    ])
PREFERRED_COLUMN_ORDER.extend([
    "ledr",
    "ledg",
    "ledb",
    "leduv",
    "temp_min",
    "temp_max",
    "hum_min",
    "hum_max",
    "hum_suelo_min",
    "hum_suelo_max",
    "running",
    "profile",
])

EXCLUDED_EXPORT_KEYS = {
    "cmd",
    "ok",
    "timestamp",
    "experiment_name",
    "experiment_id",
    "uptime_ms",
    "reset_reason",
}


def format_duration(seconds: int) -> str:
    """Formatea una duración en segundos como HH:MM:SS."""
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def format_ms_iso(ms: Optional[int]) -> str:
    """Convierte epoch en milisegundos a texto legible YYYY-MM-DD HH:MM:SS."""
    if ms is None:
        return ""
    return datetime.fromtimestamp(ms / 1000.0).strftime("%Y-%m-%d %H:%M:%S")


def sanitize_filename(name: str) -> str:
    """Genera un nombre de archivo seguro a partir del título del experimento."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (name or "experimento").strip())
    return cleaned.strip("_") or "experimento"


class ExperimentTracker:
    """
    Registro persistente en SQLite de experimentos y sus muestras de telemetría.
    Permite consultar metadatos del último experimento y exportarlo en CSV, XLSX (con gráficas)
    y reporte HTML imprimible con gráficas SVG.
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.Lock()
        dirname = os.path.dirname(db_path)
        if dirname:
            os.makedirs(dirname, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS experiments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    started_at_ms INTEGER NOT NULL,
                    ended_at_ms INTEGER,
                    status TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS telemetry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    experiment_id INTEGER NOT NULL,
                    timestamp_ms INTEGER NOT NULL,
                    data_json TEXT NOT NULL,
                    FOREIGN KEY (experiment_id) REFERENCES experiments(id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_telemetry_exp_ts ON telemetry(experiment_id, timestamp_ms)"
            )
            conn.commit()

    def start_experiment(self, name: str, now_ms: Optional[int] = None) -> Dict[str, Any]:
        """Cierra cualquier experimento abierto e inicia uno nuevo."""
        ts = int(now_ms if now_ms is not None else time.time() * 1000)
        clean_name = (name or "Cultivo-Prueba-1").strip() or "Cultivo-Prueba-1"
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE experiments SET ended_at_ms = ?, status = 'stopped' WHERE status = 'running'",
                (ts,),
            )
            cur = conn.execute(
                "INSERT INTO experiments (name, started_at_ms, ended_at_ms, status) VALUES (?, ?, NULL, 'running')",
                (clean_name, ts),
            )
            exp_id = cur.lastrowid
            conn.commit()
        return {
            "id": exp_id,
            "name": clean_name,
            "started_at_ms": ts,
            "ended_at_ms": None,
            "status": "running",
        }

    def stop_current_experiment(self, now_ms: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """Detiene el experimento activo si existe."""
        ts = int(now_ms if now_ms is not None else time.time() * 1000)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM experiments WHERE status = 'running' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if not row:
                return None
            conn.execute(
                "UPDATE experiments SET ended_at_ms = ?, status = 'stopped' WHERE id = ?",
                (ts, row["id"]),
            )
            conn.commit()
            return {
                "id": row["id"],
                "name": row["name"],
                "started_at_ms": row["started_at_ms"],
                "ended_at_ms": ts,
                "status": "stopped",
            }

    def ensure_active_experiment(self, default_name: str, now_ms: Optional[int] = None) -> Dict[str, Any]:
        """Retorna el experimento en curso o inicia uno si el sistema arrancó activo."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM experiments WHERE status = 'running' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row:
                return dict(row)
        return self.start_experiment(default_name, now_ms=now_ms)

    def record_telemetry(self, experiment_id: Optional[int], timestamp_ms: int, payload: Dict[str, Any]) -> None:
        """Almacena una muestra de telemetría asociada al experimento activo."""
        if not experiment_id:
            return
        # Ignorar respuestas de control puro sin lecturas de sensores
        if not any(k in payload for k in ("temp1", "temp2", "hum1", "hum2", "co2", "nivel_tanque")):
            return
        serialized = json.dumps(payload, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO telemetry (experiment_id, timestamp_ms, data_json) VALUES (?, ?, ?)",
                (int(experiment_id), int(timestamp_ms), serialized),
            )
            conn.commit()

    def get_latest_experiment(self, now_ms: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """Obtiene los metadatos y duración total del último experimento iniciado."""
        ref_ms = int(now_ms if now_ms is not None else time.time() * 1000)
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM experiments ORDER BY id DESC LIMIT 1").fetchone()
            if not row:
                return None
            count_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM telemetry WHERE experiment_id = ?",
                (row["id"],),
            ).fetchone()
            sample_count = int(count_row["cnt"]) if count_row else 0

        end_ms = row["ended_at_ms"] if row["ended_at_ms"] is not None else ref_ms
        duration_s = max(0, int((end_ms - row["started_at_ms"]) / 1000))
        return {
            "id": row["id"],
            "title": row["name"],
            "name": row["name"],
            "status": row["status"],
            "started_at_ms": row["started_at_ms"],
            "ended_at_ms": row["ended_at_ms"],
            "started_at": format_ms_iso(row["started_at_ms"]),
            "ended_at": format_ms_iso(row["ended_at_ms"]) if row["ended_at_ms"] else "En curso",
            "duration_seconds": duration_s,
            "duration_formatted": format_duration(duration_s),
            "sample_count": sample_count,
        }

    def get_experiment_rows(self, experiment_id: int, started_at_ms: int) -> Tuple[List[str], List[Dict[str, Any]]]:
        """Obtiene las columnas normalizadas y todas las filas de telemetría de un experimento."""
        with self._lock, self._connect() as conn:
            raw_rows = conn.execute(
                "SELECT timestamp_ms, data_json FROM telemetry WHERE experiment_id = ? ORDER BY timestamp_ms ASC, id ASC",
                (experiment_id,),
            ).fetchall()

        parsed_rows: List[Dict[str, Any]] = []
        discovered_keys = set()

        for r in raw_rows:
            ts_ms = int(r["timestamp_ms"])
            try:
                data = json.loads(r["data_json"])
            except Exception:
                data = {}
            row_dict: Dict[str, Any] = {
                "fecha_hora": format_ms_iso(ts_ms),
                "timestamp_ms": ts_ms,
                "tiempo_transcurrido_s": round(max(0.0, (ts_ms - started_at_ms) / 1000.0), 1),
            }
            for k, v in data.items():
                if k in EXCLUDED_EXPORT_KEYS:
                    continue
                if isinstance(v, (int, float, str, bool)):
                    row_dict[k] = int(v) if isinstance(v, bool) else v
                    discovered_keys.add(k)
            parsed_rows.append(row_dict)

        base_cols = ["fecha_hora", "timestamp_ms", "tiempo_transcurrido_s"]
        ordered_cols: List[str] = []
        for col in PREFERRED_COLUMN_ORDER:
            if col in base_cols or col in discovered_keys:
                ordered_cols.append(col)
        extra_cols = sorted(k for k in discovered_keys if k not in ordered_cols)
        ordered_cols.extend(extra_cols)
        return ordered_cols, parsed_rows

    def export_latest_csv(self, now_ms: Optional[int] = None) -> Tuple[str, bytes]:
        """Exporta el último experimento en formato CSV (UTF-8 BOM) separado por columnas."""
        meta = self.get_latest_experiment(now_ms=now_ms)
        if not meta:
            raise ValueError("No hay experimentos registrados todavía.")

        cols, rows = self.get_experiment_rows(meta["id"], meta["started_at_ms"])
        buf = io.StringIO()
        writer = csv.writer(buf)

        # Cabecera de metadatos
        writer.writerow(["Titulo del Experimento", meta["title"]])
        writer.writerow(["Estado", meta["status"]])
        writer.writerow(["Fecha Inicio", meta["started_at"]])
        writer.writerow(["Fecha Fin", meta["ended_at"]])
        writer.writerow(["Duracion Total", meta["duration_formatted"]])
        writer.writerow(["Total Muestras", meta["sample_count"]])
        writer.writerow([])

        writer.writerow(cols)
        for row in rows:
            writer.writerow([row.get(c, "") for c in cols])

        filename = f"{sanitize_filename(meta['title'])}_{meta['started_at'][:10]}.csv"
        return filename, buf.getvalue().encode("utf-8-sig")

    def export_latest_xlsx(self, now_ms: Optional[int] = None) -> Tuple[str, bytes]:
        """Exporta el último experimento a Excel (.xlsx) con Resumen, Métricas por Columnas y Gráficas."""
        meta = self.get_latest_experiment(now_ms=now_ms)
        if not meta:
            raise ValueError("No hay experimentos registrados todavía.")

        cols, rows = self.get_experiment_rows(meta["id"], meta["started_at_ms"])

        wb = Workbook()
        header_fill = PatternFill(start_color="1F6FEB", end_color="1F6FEB", fill_type="solid")
        header_font = Font(color="FFFFFF", bold=True)
        title_font = Font(size=14, bold=True, color="0D1117")
        bold_font = Font(bold=True)

        # Hoja 1: Resumen y Estadísticas
        ws_res = wb.active
        ws_res.title = "Resumen"
        ws_res["A1"] = "Reporte de Experimento - Cámara de Crecimiento SISE"
        ws_res["A1"].font = title_font

        meta_items = [
            ("Título del Experimento", meta["title"]),
            ("Estado", meta["status"]),
            ("Fecha de Inicio", meta["started_at"]),
            ("Fecha de Finalización", meta["ended_at"]),
            ("Hora / Duración Total", meta["duration_formatted"]),
            ("Total de Muestras", meta["sample_count"]),
        ]
        for idx, (label, val) in enumerate(meta_items, start=3):
            ws_res.cell(row=idx, column=1, value=label).font = bold_font
            ws_res.cell(row=idx, column=2, value=val)

        stat_start_row = 11
        stat_headers = ["Métrica", "Mínimo", "Promedio", "Máximo", "Último Valor"]
        for c_idx, h in enumerate(stat_headers, start=1):
            cell = ws_res.cell(row=stat_start_row, column=c_idx, value=h)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center")

        numeric_cols = [c for c in cols if c not in ("fecha_hora", "timestamp_ms", "tiempo_transcurrido_s")]
        curr_stat_row = stat_start_row + 1
        for col in numeric_cols:
            vals = [float(r[col]) for r in rows if isinstance(r.get(col), (int, float))]
            if not vals:
                continue
            ws_res.cell(row=curr_stat_row, column=1, value=col)
            ws_res.cell(row=curr_stat_row, column=2, value=round(min(vals), 3))
            ws_res.cell(row=curr_stat_row, column=3, value=round(sum(vals) / len(vals), 3))
            ws_res.cell(row=curr_stat_row, column=4, value=round(max(vals), 3))
            ws_res.cell(row=curr_stat_row, column=5, value=round(vals[-1], 3))
            curr_stat_row += 1

        ws_res.column_dimensions["A"].width = 28
        ws_res.column_dimensions["B"].width = 26
        ws_res.column_dimensions["C"].width = 14
        ws_res.column_dimensions["D"].width = 14
        ws_res.column_dimensions["E"].width = 16

        # Hoja 2: Métricas por columnas
        ws_data = wb.create_sheet(title="Metricas")
        ws_data.freeze_panes = "B2"
        for c_idx, col_name in enumerate(cols, start=1):
            cell = ws_data.cell(row=1, column=c_idx, value=col_name)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center")
            ws_data.column_dimensions[cell.column_letter].width = max(14, len(col_name) + 3)

        for r_idx, row in enumerate(rows, start=2):
            for c_idx, col_name in enumerate(cols, start=1):
                ws_data.cell(row=r_idx, column=c_idx, value=row.get(col_name))

        # Hoja 3: Gráficas nativas de Excel
        ws_charts = wb.create_sheet(title="Graficas")
        ws_charts["A1"] = f"Gráficas del Experimento: {meta['title']}"
        ws_charts["A1"].font = title_font

        if len(rows) >= 2 and "fecha_hora" in cols:
            max_row = len(rows) + 1
            cats = Reference(ws_data, min_col=1, min_row=2, max_row=max_row)
            chart_groups = [
                ("Temperatura Ambiente (°C)", ["temp1", "temp2", "temp_min", "temp_max"], "A3"),
                ("Humedad Relativa Aire (%)", ["hum1", "hum2", "hum_min", "hum_max"], "J3"),
                ("Dióxido de Carbono CO2 (ppm)", ["co2"], "A19"),
                ("Humedad Sustrato S1 - S6 (%)", [f"hum_suelo{i}" for i in range(1, 7)], "J19"),
                ("Luz UV y Ambiental (LDR)", ["luz_uv", "luz1", "luz2"], "A35"),
                ("Estado de Actuadores (0/1)", ["bomba", "vent1", "vent2", "calor"], "J35"),
            ]
            for chart_title, field_names, anchor in chart_groups:
                present = [f for f in field_names if f in cols]
                if not present:
                    continue
                chart = LineChart()
                chart.title = chart_title
                chart.style = 10
                chart.y_axis.title = "Valor"
                chart.x_axis.title = "Fecha / Hora"
                chart.width = 16
                chart.height = 8
                for field in present:
                    col_idx = cols.index(field) + 1
                    data_ref = Reference(ws_data, min_col=col_idx, min_row=1, max_row=max_row)
                    chart.add_data(data_ref, titles_from_data=True)
                chart.set_categories(cats)
                ws_charts.add_chart(chart, anchor)

        out = io.BytesIO()
        wb.save(out)
        filename = f"{sanitize_filename(meta['title'])}_{meta['started_at'][:10]}.xlsx"
        return filename, out.getvalue()

    def _build_svg_chart(self, title: str, rows: List[Dict[str, Any]], fields: List[Tuple[str, str]]) -> str:
        """Genera una gráfica SVG auto-contenida para una lista de series (campo, color)."""
        active_series = []
        for field_name, color in fields:
            pts = [
                (i, float(r[field_name]))
                for i, r in enumerate(rows)
                if isinstance(r.get(field_name), (int, float))
            ]
            if pts:
                active_series.append((field_name, color, pts))

        if not active_series:
            return ""

        width, height = 760, 220
        pad_l, pad_r, pad_t, pad_b = 52, 18, 28, 34
        plot_w = width - pad_l - pad_r
        plot_h = height - pad_t - pad_b

        all_vals = [v for _, _, pts in active_series for _, v in pts]
        v_min = min(all_vals)
        v_max = max(all_vals)
        if v_max == v_min:
            v_max = v_min + 1.0
            v_min = v_min - 1.0

        n_total = max(1, len(rows) - 1)
        polylines = []
        legend_items = []
        for field_name, color, pts in active_series:
            coords = []
            for idx, val in pts:
                x = pad_l + (idx / n_total) * plot_w
                y = pad_t + plot_h - ((val - v_min) / (v_max - v_min)) * plot_h
                coords.append(f"{x:.1f},{y:.1f}")
            polylines.append(
                f'<polyline fill="none" stroke="{color}" stroke-width="2" points="{" ".join(coords)}" />'
            )
            legend_items.append(
                f'<span style="display:inline-flex;align-items:center;margin-right:12px;font-size:12px;">'
                f'<span style="width:10px;height:10px;background:{color};display:inline-block;margin-right:4px;border-radius:2px;"></span>'
                f'{html.escape(field_name)}</span>'
            )

        start_lbl = html.escape(str(rows[0].get("fecha_hora", ""))[-8:])
        end_lbl = html.escape(str(rows[-1].get("fecha_hora", ""))[-8:])
        return (
            f'<div style="background:#fff;border:1px solid #d0d7de;border-radius:8px;padding:12px;margin-bottom:16px;break-inside:avoid;">'
            f'<div style="font-weight:600;margin-bottom:6px;color:#0d1117;">{html.escape(title)}</div>'
            f'<div style="margin-bottom:6px;">{"".join(legend_items)}</div>'
            f'<svg viewBox="0 0 {width} {height}" style="width:100%;height:auto;display:block;">'
            f'<rect x="{pad_l}" y="{pad_t}" width="{plot_w}" height="{plot_h}" fill="#f6f8fa" stroke="#d0d7de"/>'
            f'<text x="6" y="{pad_t + 10}" font-size="11" fill="#57606a">{v_max:.1f}</text>'
            f'<text x="6" y="{pad_t + plot_h}" font-size="11" fill="#57606a">{v_min:.1f}</text>'
            f'<text x="{pad_l}" y="{height - 8}" font-size="11" fill="#57606a">{start_lbl}</text>'
            f'<text x="{width - pad_r - 52}" y="{height - 8}" font-size="11" fill="#57606a">{end_lbl}</text>'
            f'{"".join(polylines)}'
            f'</svg></div>'
        )

    def export_latest_html_report(self, now_ms: Optional[int] = None) -> Tuple[str, str]:
        """Genera un reporte HTML completo con metadatos, resumen, gráficas SVG y botón PDF."""
        meta = self.get_latest_experiment(now_ms=now_ms)
        if not meta:
            raise ValueError("No hay experimentos registrados todavía.")

        cols, rows = self.get_experiment_rows(meta["id"], meta["started_at_ms"])

        charts_html = "".join([
            self._build_svg_chart("Temperatura Ambiente (°C)", rows, [("temp1", "#d73a49"), ("temp2", "#f66a0a")]),
            self._build_svg_chart("Humedad Relativa Aire (%)", rows, [("hum1", "#0969da"), ("hum2", "#54aeff")]),
            self._build_svg_chart("Dióxido de Carbono CO2 (ppm)", rows, [("co2", "#8250df")]),
            self._build_svg_chart(
                "Humedad Sustrato S1 - S6 (%)",
                rows,
                [
                    ("hum_suelo1", "#1a7f37"),
                    ("hum_suelo2", "#2da44e"),
                    ("hum_suelo3", "#bf8700"),
                    ("hum_suelo4", "#9a6700"),
                    ("hum_suelo5", "#0969da"),
                    ("hum_suelo6", "#8250df"),
                ],
            ),
            self._build_svg_chart("Luz UV y Ambiental (LDR)", rows, [("luz_uv", "#8250df"), ("luz1", "#bf8700"), ("luz2", "#1a7f37")]),
            self._build_svg_chart(
                "Actuadores (0 = OFF, 1 = ON)",
                rows,
                [("bomba", "#0969da"), ("vent1", "#1a7f37"), ("vent2", "#2da44e"), ("calor", "#cf222e")],
            ),
        ])

        summary_rows = []
        for col in [c for c in cols if c not in ("fecha_hora", "timestamp_ms", "tiempo_transcurrido_s")]:
            vals = [float(r[col]) for r in rows if isinstance(r.get(col), (int, float))]
            if not vals:
                continue
            summary_rows.append(
                f"<tr><td>{html.escape(col)}</td><td>{min(vals):.2f}</td>"
                f"<td>{sum(vals)/len(vals):.2f}</td><td>{max(vals):.2f}</td><td>{vals[-1]:.2f}</td></tr>"
            )

        html_doc = f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8" />
<title>Reporte - {html.escape(meta['title'])}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 24px; color: #24292f; background: #f6f8fa; }}
  .container {{ max-width: 960px; margin: 0 auto; }}
  .header {{ background: #fff; border: 1px solid #d0d7de; border-radius: 10px; padding: 20px; margin-bottom: 18px; }}
  .meta-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; margin-top: 12px; }}
  .meta-box {{ background: #f6f8fa; padding: 10px; border-radius: 6px; border: 1px solid #d0d7de; }}
  .meta-lbl {{ font-size: 11px; color: #57606a; text-transform: uppercase; }}
  .meta-val {{ font-size: 15px; font-weight: 600; margin-top: 2px; }}
  table {{ width: 100%; border-collapse: collapse; background: #fff; margin-bottom: 18px; font-size: 13px; }}
  th, td {{ border: 1px solid #d0d7de; padding: 6px 10px; text-align: left; }}
  th {{ background: #f6f8fa; }}
  .actions {{ display: flex; gap: 10px; margin-top: 12px; }}
  .btn {{ padding: 8px 14px; border-radius: 6px; border: none; cursor: pointer; font-weight: 600; text-decoration: none; font-size: 13px; }}
  .btn-primary {{ background: #1f6feb; color: #fff; }}
  .btn-secondary {{ background: #238636; color: #fff; }}
  @media print {{ .actions {{ display: none; }} body {{ background: #fff; margin: 0; }} }}
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <h2 style="margin:0;">Reporte de Experimento - Cámara de Crecimiento SISE</h2>
    <div class="meta-grid">
      <div class="meta-box"><div class="meta-lbl">Título</div><div class="meta-val">{html.escape(meta['title'])}</div></div>
      <div class="meta-box"><div class="meta-lbl">Fecha Inicio</div><div class="meta-val">{html.escape(meta['started_at'])}</div></div>
      <div class="meta-box"><div class="meta-lbl">Fecha Fin</div><div class="meta-val">{html.escape(meta['ended_at'])}</div></div>
      <div class="meta-box"><div class="meta-lbl">Hora / Duración Total</div><div class="meta-val">{html.escape(meta['duration_formatted'])}</div></div>
      <div class="meta-box"><div class="meta-lbl">Total Muestras</div><div class="meta-val">{meta['sample_count']}</div></div>
    </div>
    <div class="actions">
      <button class="btn btn-primary" onclick="window.print()">Imprimir / Guardar PDF</button>
    </div>
  </div>

  <h3>Gráficas del Experimento</h3>
  {charts_html or "<p>No hay suficientes muestras numéricas para generar gráficas.</p>"}

  <h3>Resumen Estadístico</h3>
  <table>
    <thead><tr><th>Métrica</th><th>Mínimo</th><th>Promedio</th><th>Máximo</th><th>Último Valor</th></tr></thead>
    <tbody>{"".join(summary_rows)}</tbody>
  </table>
</div>
</body>
</html>"""
        filename = f"{sanitize_filename(meta['title'])}_{meta['started_at'][:10]}.html"
        return filename, html_doc
