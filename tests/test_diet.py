import copy
import json
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path

import diet


def load_cfg():
    return diet.load_config(Path(__file__).resolve().parents[1] / "diet.json")


class DietConfigTests(unittest.TestCase):
    def test_real_config_loads_and_validates(self):
        cfg = load_cfg()
        self.assertEqual(cfg["targets"]["kcal"], 2700)
        self.assertIn("lunch", cfg["recipes"])
        self.assertIn("dinner", cfg["recipes"])

    def test_invalid_config_raises(self):
        cfg = load_cfg()
        bad = copy.deepcopy(cfg)
        del bad["foods"]["arroz_blanco"]
        with self.assertRaises(diet.DietConfigError):
            diet.validate_config(bad)


class MacroCalculationTests(unittest.TestCase):
    def test_fixed_meals_total_is_computed_from_ingredients(self):
        cfg = load_cfg()
        total = diet.fixed_meals_total(cfg)
        # Deterministic from diet.json (sum of desayuno+almuerzo+merienda).
        self.assertAlmostEqual(total.kcal, 1612.5, places=1)
        self.assertAlmostEqual(total.protein_g, 117.0, places=1)
        self.assertAlmostEqual(total.fat_g, 59.9, places=1)
        self.assertAlmostEqual(total.carbs_g, 144.9, places=1)

    def test_recipe_macros_match_manual_sum_example(self):
        cfg = load_cfg()
        recipe = diet.get_recipe_by_id(cfg, "lunch_arroz_pollo_verduras")
        self.assertIsNotNone(recipe)
        # 120 arroz + 200 pollo + 200 verduras + 5 aove
        # kcal: 432 + 220 + 60 + 44.2 = 756.2
        self.assertAlmostEqual(recipe.macros.kcal, 756.2, places=1)
        self.assertAlmostEqual(recipe.macros.protein_g, 58.0, places=1)
        self.assertAlmostEqual(recipe.macros.fat_g, 9.4, places=1)
        self.assertAlmostEqual(recipe.macros.carbs_g, 104.8, places=1)

    def test_recipe_with_units_uses_food_unit_weight(self):
        cfg = load_cfg()
        recipe = diet.get_recipe_by_id(cfg, "dinner_tortilla_patata_proteica")
        self.assertIsNotNone(recipe)
        # 3 eggs * 60g = 180g
        egg_items = [i for i in recipe.raw["ingredients"] if i["food_id"] == "huevo_entero"]
        self.assertEqual(len(egg_items), 1)
        grams = diet.resolve_item_grams(egg_items[0], cfg["foods"]["huevo_entero"])
        self.assertEqual(grams, 180.0)


class SelectionTests(unittest.TestCase):
    def test_select_menu_returns_lunch_and_dinner(self):
        cfg = load_cfg()
        selection = diet.select_menu(cfg, target_date=date(2026, 3, 10), confirmed_menus=[], seed=42)
        self.assertEqual(selection.lunch.category, "lunch")
        self.assertEqual(selection.dinner.category, "dinner")
        self.assertGreater(selection.total_macros.kcal, 0)

    def test_selection_respects_liver_weekly_restriction(self):
        cfg = load_cfg()
        liver_recipe = diet.get_recipe_by_id(cfg, "dinner_higado_ternera_encebollado")
        self.assertIsNotNone(liver_recipe)
        # Confirmed menu earlier same ISO week containing liver dinner.
        confirmed = [
            {
                "date": "2026-03-09",  # Monday
                "lunch_id": "lunch_arroz_pollo_verduras",
                "dinner_id": "dinner_higado_ternera_encebollado",
                "lunch": diet.get_recipe_by_id(cfg, "lunch_arroz_pollo_verduras").raw,
                "dinner": liver_recipe.raw,
            }
        ]
        selection = diet.select_menu(cfg, target_date=date(2026, 3, 11), confirmed_menus=confirmed, seed=1)
        self.assertNotEqual(selection.dinner.id, "dinner_higado_ternera_encebollado")

    def test_change_lunch_keeps_dinner(self):
        cfg = load_cfg()
        confirmed = []
        first = diet.select_menu(cfg, target_date=date(2026, 3, 10), confirmed_menus=confirmed, seed=7)
        second = diet.select_menu(
            cfg,
            target_date=date(2026, 3, 10),
            confirmed_menus=confirmed,
            keep_dinner_id=first.dinner.id,
            seed=8,
        )
        self.assertEqual(second.dinner.id, first.dinner.id)
        self.assertEqual(second.lunch.category, "lunch")

    def test_change_dinner_keeps_lunch(self):
        cfg = load_cfg()
        first = diet.select_menu(cfg, target_date=date(2026, 3, 10), confirmed_menus=[], seed=7)
        second = diet.select_menu(
            cfg,
            target_date=date(2026, 3, 10),
            confirmed_menus=[],
            keep_lunch_id=first.lunch.id,
            seed=8,
        )
        self.assertEqual(second.lunch.id, first.lunch.id)
        self.assertEqual(second.dinner.category, "dinner")

    def test_reports_deviation_when_no_combo_within_tolerance(self):
        cfg = load_cfg()
        tight = copy.deepcopy(cfg)
        # Impossible targets
        tight["targets"]["kcal"] = 1500
        tight["targets"]["protein_g"] = 250
        tight["tolerances"]["kcal"] = 10
        tight["tolerances"]["protein_g"] = 2
        selection = diet.select_menu(tight, target_date=date(2026, 3, 10), confirmed_menus=[], seed=1)
        self.assertFalse(selection.within_tolerance)
        self.assertIn("kcal", selection.deviations)


class FormatTests(unittest.TestCase):
    def test_daily_menu_mentions_totals_and_items(self):
        cfg = load_cfg()
        selection = diet.select_menu(cfg, target_date=date(2026, 3, 10), confirmed_menus=[], seed=2)
        text = diet.format_daily_menu(cfg, selection)
        self.assertIn("MENÚ DE HOY", text)
        self.assertIn("Totales diarios (incluyendo comidas fijas)", text)
        self.assertIn("Comida:", text)
        self.assertIn("Cena:", text)


if __name__ == "__main__":
    unittest.main()
