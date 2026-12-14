import os
import tempfile
import unittest
from datetime import datetime

import db


class DbPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db_file = db.DB_FILE
        db.DB_FILE = os.path.join(self.tmp.name, "test.db")
        db.init_db()

    def tearDown(self):
        db.DB_FILE = self.old_db_file
        self.tmp.cleanup()

    def test_weight_same_day_does_not_duplicate_without_confirmation(self):
        r1 = db.guardar_peso(90.0, fecha="2026-03-10")
        self.assertEqual(r1["status"], "saved")
        r2 = db.guardar_peso(91.0, fecha="2026-03-10")
        self.assertEqual(r2["status"], "duplicate")
        with db.get_conn() as conn:
            rows = conn.execute("SELECT peso FROM pesos WHERE fecha='2026-03-10' ORDER BY id").fetchall()
        self.assertEqual([float(r["peso"]) for r in rows], [90.0])

    def test_weight_same_day_replace(self):
        db.guardar_peso(90.0, fecha="2026-03-10")
        r2 = db.guardar_peso(91.5, fecha="2026-03-10", sustituir=True)
        self.assertEqual(r2["status"], "replaced")
        with db.get_conn() as conn:
            rows = conn.execute("SELECT peso FROM pesos WHERE fecha='2026-03-10'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(float(rows[0]["peso"]), 91.5)

    def test_historico_does_not_delete_daily_weights(self):
        db.guardar_peso(90.0, fecha="2026-03-02")  # Monday
        db.guardar_peso(89.0, fecha="2026-03-03")
        # close past weeks; week of 2026-03-02 is previous relative to a later current week
        db.cerrar_semanas_pendientes(anio_actual=2026, semana_actual=12)
        with db.get_conn() as conn:
            cnt = conn.execute("SELECT COUNT(*) AS c FROM pesos").fetchone()["c"]
            hist = conn.execute("SELECT * FROM historico").fetchall()
        self.assertEqual(int(cnt), 2)
        self.assertTrue(any(abs(float(r["media_peso"]) - 89.5) < 0.01 for r in hist))

    def test_no_empty_week_inserted(self):
        # no data at all
        db.cerrar_semanas_pendientes(anio_actual=2026, semana_actual=12)
        with db.get_conn() as conn:
            cnt = conn.execute("SELECT COUNT(*) AS c FROM historico").fetchone()["c"]
        self.assertEqual(int(cnt), 0)

    def test_body_measurements_crud_and_nulls(self):
        row = db.upsert_body_measurement("2026-03-10", {"abdomen_cm": 90.5, "cintura_cm": None})
        self.assertAlmostEqual(float(row["abdomen_cm"]), 90.5)
        self.assertIsNone(row["cintura_cm"])
        got = db.get_body_measurement_by_date("2026-03-10")
        self.assertIsNotNone(got)
        self.assertIsNone(got["pecho_cm"])
        rows = db.get_body_measurements()
        self.assertEqual(len(rows), 1)
        self.assertTrue(db.delete_body_measurement("2026-03-10"))
        self.assertIsNone(db.get_body_measurement_by_date("2026-03-10"))

    def test_adherence_upsert_and_summary(self):
        db.upsert_diet_adherence("2026-03-10", "cumplido")
        db.upsert_diet_adherence("2026-03-10", "cambios")  # correction
        row = db.get_diet_adherence("2026-03-10")
        self.assertEqual(row["status"], "cambios")
        summary = db.get_adherence_summary(days=7)
        self.assertIn("counts", summary)

    def test_migration_collapses_duplicate_dates(self):
        # simulate old DB with duplicates
        with db.get_conn() as conn:
            conn.execute("DROP INDEX IF EXISTS idx_pesos_fecha_unique")
            conn.execute("DELETE FROM pesos")
            conn.execute("INSERT INTO pesos(fecha,semana,anio,peso,creado_en) VALUES ('2026-03-10',11,2026,90.0,'2026-03-10 08:00:00')")
            conn.execute("INSERT INTO pesos(fecha,semana,anio,peso,creado_en) VALUES ('2026-03-10',11,2026,91.0,'2026-03-10 09:00:00')")
        db.init_db()  # migration
        with db.get_conn() as conn:
            rows = conn.execute("SELECT peso FROM pesos WHERE fecha='2026-03-10' ORDER BY id").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(float(rows[0]["peso"]), 91.0)


if __name__ == "__main__":
    unittest.main()
