import os
import tempfile
import unittest
from datetime import date
from pathlib import Path

import db
import diet


class DbMenuTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db_file = db.DB_FILE
        db.DB_FILE = os.path.join(self.tmp.name, "test.db")
        db.init_db()
        self.cfg = diet.load_config(Path(__file__).resolve().parents[1] / "diet.json")

    def tearDown(self):
        db.DB_FILE = self.old_db_file
        self.tmp.cleanup()

    def _selection(self, seed=1):
        return diet.select_menu(self.cfg, target_date=date(2026, 3, 10), confirmed_menus=[], seed=seed)

    def test_save_and_get_menu_by_date(self):
        sel = self._selection(seed=10)
        saved = db.guardar_menu_recomendado(
            fecha_local="2026-03-10",
            lunch_recipe_id=sel.lunch.id,
            dinner_recipe_id=sel.dinner.id,
            lunch_snapshot=sel.lunch.raw,
            dinner_snapshot=sel.dinner.raw,
            fixed_snapshot={"meals": self.cfg["fixed_meals"]},
            totals=sel.total_macros.as_dict(),
            targets={k: float(sel.targets[k]) for k in ("kcal", "protein_g", "fat_g", "carbs_g")},
            deviations=sel.deviations,
            within_tolerance=sel.within_tolerance,
        )
        self.assertEqual(saved["fecha_local"], "2026-03-10")
        got = db.obtener_menu_por_fecha("2026-03-10")
        self.assertIsNotNone(got)
        self.assertEqual(got["lunch_recipe_id"], sel.lunch.id)
        self.assertEqual(got["status"], "recommended")

    def test_same_day_does_not_create_duplicate(self):
        sel1 = self._selection(seed=1)
        db.guardar_menu_recomendado(
            fecha_local="2026-03-10",
            lunch_recipe_id=sel1.lunch.id,
            dinner_recipe_id=sel1.dinner.id,
            lunch_snapshot=sel1.lunch.raw,
            dinner_snapshot=sel1.dinner.raw,
            fixed_snapshot={"meals": self.cfg["fixed_meals"]},
            totals=sel1.total_macros.as_dict(),
            targets=sel1.targets,
            deviations=sel1.deviations,
            within_tolerance=sel1.within_tolerance,
        )
        sel2 = self._selection(seed=2)
        db.guardar_menu_recomendado(
            fecha_local="2026-03-10",
            lunch_recipe_id=sel2.lunch.id,
            dinner_recipe_id=sel2.dinner.id,
            lunch_snapshot=sel2.lunch.raw,
            dinner_snapshot=sel2.dinner.raw,
            fixed_snapshot={"meals": self.cfg["fixed_meals"]},
            totals=sel2.total_macros.as_dict(),
            targets=sel2.targets,
            deviations=sel2.deviations,
            within_tolerance=sel2.within_tolerance,
        )
        with db.get_conn() as conn:
            count = conn.execute("SELECT COUNT(*) AS c FROM daily_menus WHERE fecha_local='2026-03-10'").fetchone()["c"]
        self.assertEqual(count, 1)
        got = db.obtener_menu_por_fecha("2026-03-10")
        self.assertEqual(got["lunch_recipe_id"], sel2.lunch.id)

    def test_confirm_menu(self):
        sel = self._selection(seed=3)
        db.guardar_menu_recomendado(
            fecha_local="2026-03-10",
            lunch_recipe_id=sel.lunch.id,
            dinner_recipe_id=sel.dinner.id,
            lunch_snapshot=sel.lunch.raw,
            dinner_snapshot=sel.dinner.raw,
            fixed_snapshot={"meals": self.cfg["fixed_meals"]},
            totals=sel.total_macros.as_dict(),
            targets=sel1_targets(sel),
            deviations=sel.deviations,
            within_tolerance=sel.within_tolerance,
        )
        confirmed = db.confirmar_menu("2026-03-10")
        self.assertIsNotNone(confirmed)
        self.assertEqual(confirmed["status"], "confirmed")
        self.assertIsNotNone(confirmed["confirmed_at"])

    def test_confirmed_history_context_contains_snapshots(self):
        sel = self._selection(seed=4)
        db.guardar_menu_recomendado(
            fecha_local="2026-03-10",
            lunch_recipe_id=sel.lunch.id,
            dinner_recipe_id=sel.dinner.id,
            lunch_snapshot=sel.lunch.raw,
            dinner_snapshot=sel.dinner.raw,
            fixed_snapshot={"meals": self.cfg["fixed_meals"]},
            totals=sel.total_macros.as_dict(),
            targets=sel1_targets(sel),
            deviations=sel.deviations,
            within_tolerance=sel.within_tolerance,
        )
        db.confirmar_menu("2026-03-10")
        rows = db.obtener_menus_confirmados(desde_fecha="2026-03-01", hasta_fecha="2026-03-10")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["lunch_id"], sel.lunch.id)
        self.assertEqual(rows[0]["lunch"]["id"], sel.lunch.id)


def sel1_targets(sel):
    return {k: float(sel.targets[k]) for k in ("kcal", "protein_g", "fat_g", "carbs_g")}


if __name__ == "__main__":
    unittest.main()
