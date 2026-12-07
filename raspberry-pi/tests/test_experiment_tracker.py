import io
import os
import tempfile
from openpyxl import load_workbook
from src.experiment_tracker import ExperimentTracker


def test_experiment_tracker_lifecycle_and_exports():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "experiments.db")
        tracker = ExperimentTracker(db_path)

        # Iniciar experimento
        exp = tracker.start_experiment("Lechuga Hidroponica", now_ms=1700000000000)
        assert exp["name"] == "Lechuga Hidroponica"
        assert exp["status"] == "running"

        # Registrar muestras de telemetría
        tracker.record_telemetry(
            exp["id"],
            1700000000000,
            {
                "temp1": 22.5,
                "temp2": 23.0,
                "hum1": 65.0,
                "hum2": 66.0,
                "co2": 450,
                "luz_uv": 120,
                "hum_suelo1": 45.0,
                "bomba": 0,
                "vent1": 0,
                "calor": 0,
            },
        )
        tracker.record_telemetry(
            exp["id"],
            1700000065000,
            {
                "temp1": 24.0,
                "temp2": 24.5,
                "hum1": 62.0,
                "hum2": 63.0,
                "co2": 480,
                "luz_uv": 140,
                "hum_suelo1": 42.0,
                "bomba": 1,
                "vent1": 1,
                "calor": 0,
            },
        )

        # Detener experimento (65s después)
        stopped = tracker.stop_current_experiment(now_ms=1700000065000)
        assert stopped is not None
        assert stopped["status"] == "stopped"

        latest = tracker.get_latest_experiment()
        assert latest is not None
        assert latest["title"] == "Lechuga Hidroponica"
        assert latest["duration_seconds"] == 65
        assert latest["duration_formatted"] == "00:01:05"
        assert latest["sample_count"] == 2

        # Exportar CSV
        csv_name, csv_bytes = tracker.export_latest_csv()
        assert csv_name.endswith(".csv")
        csv_text = csv_bytes.decode("utf-8-sig")
        assert "Titulo del Experimento,Lechuga Hidroponica" in csv_text
        assert "Duracion Total,00:01:05" in csv_text
        assert "temp1" in csv_text and "hum_suelo1" in csv_text

        # Exportar XLSX con gráficas
        xlsx_name, xlsx_bytes = tracker.export_latest_xlsx()
        assert xlsx_name.endswith(".xlsx")
        wb = load_workbook(io.BytesIO(xlsx_bytes))
        assert set(wb.sheetnames) == {"Resumen", "Metricas", "Graficas"}
        assert wb["Resumen"]["B3"].value == "Lechuga Hidroponica"
        assert wb["Resumen"]["B7"].value == "00:01:05"
        assert len(wb["Graficas"]._charts) >= 3

        # Exportar Reporte HTML con SVG
        html_name, html_doc = tracker.export_latest_html_report()
        assert html_name.endswith(".html")
        assert "Lechuga Hidroponica" in html_doc
        assert "00:01:05" in html_doc
        assert "<svg" in html_doc
