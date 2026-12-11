import copy
import unittest
from pathlib import Path

import diet


def load_cfg():
    return diet.load_config(Path(__file__).resolve().parents[1] / "diet.json")


class AdjustmentCalculationTests(unittest.TestCase):
    def test_reduction_when_loss_too_slow(self):
        cfg = load_cfg()
        cfg["adjustment"]["enabled"] = True
        cfg["adjustment"]["min_kcal_limit"] = 2300
        trend = {
            "weekly_kg": -0.1,  # 100g/week loss, below 300g
            "avg_first_7d": 90.0,
            "avg_last_7d": 89.7,
            "first_date": "2026-01-01",
            "last_date": "2026-01-22",
            "span_days": 21,
            "delta_kg": -0.3,
            "entries": 15,
        }
        res = diet.calculate_calorie_adjustment(cfg, trend)
        self.assertEqual(res["status"], "proposed_reduction")
        self.assertAlmostEqual(res["current"]["kcal"], 2700.0, places=1)
        self.assertAlmostEqual(res["proposed"]["kcal"], 2565.0, places=1)  # 5%
        self.assertAlmostEqual(res["proposed"]["protein_g"], 200.0, places=1)
        self.assertAlmostEqual(res["proposed"]["fat_g"], 80.0, places=1)
        # carbs reduced by (135 kcal / 4) = 33.75g
        self.assertAlmostEqual(res["proposed"]["carbs_g"], 295.0 - 33.75, places=0)

    def test_no_change_when_in_target_range(self):
        cfg = load_cfg()
        cfg["adjustment"]["enabled"] = True
        cfg["adjustment"]["min_kcal_limit"] = 2300
        trend = {"weekly_kg": -0.4, "avg_first_7d": 90.0, "avg_last_7d": 88.8, "first_date": "2026-01-01", "last_date": "2026-01-22", "span_days": 21, "delta_kg": -1.2, "entries": 15}
        res = diet.calculate_calorie_adjustment(cfg, trend)
        self.assertEqual(res["status"], "no_change")

    def test_suggest_increase_when_loss_too_fast(self):
        cfg = load_cfg()
        cfg["adjustment"]["enabled"] = True
        cfg["adjustment"]["min_kcal_limit"] = 2300
        trend = {"weekly_kg": -0.8, "avg_first_7d": 90.0, "avg_last_7d": 87.6, "first_date": "2026-01-01", "last_date": "2026-01-22", "span_days": 21, "delta_kg": -2.4, "entries": 15}
        res = diet.calculate_calorie_adjustment(cfg, trend)
        self.assertEqual(res["status"], "suggest_increase_review")

    def test_blocked_when_below_min_limit(self):
        cfg = load_cfg()
        cfg["adjustment"]["enabled"] = True
        cfg["adjustment"]["min_kcal_limit"] = 2600
        trend = {"weekly_kg": -0.1, "avg_first_7d": 90.0, "avg_last_7d": 89.7, "first_date": "2026-01-01", "last_date": "2026-01-22", "span_days": 21, "delta_kg": -0.3, "entries": 15}
        res = diet.calculate_calorie_adjustment(cfg, trend)
        self.assertEqual(res["status"], "blocked")

    def test_blocked_when_min_limit_not_defined(self):
        cfg = load_cfg()
        cfg["adjustment"]["enabled"] = True
        cfg["adjustment"]["min_kcal_limit"] = 0
        trend = {"weekly_kg": -0.1, "avg_first_7d": 90.0, "avg_last_7d": 89.7, "first_date": "2026-01-01", "last_date": "2026-01-22", "span_days": 21, "delta_kg": -0.3, "entries": 15}
        res = diet.calculate_calorie_adjustment(cfg, trend)
        self.assertEqual(res["status"], "blocked")
        self.assertIn("Límite calórico inferior", res["reason"])


class RecipeAdaptationTests(unittest.TestCase):
    def test_apply_carb_reduction_keeps_fixed_meals_and_protein_fat_targets(self):
        cfg = load_cfg()
        # simulate reduction of 135 kcal -> 33.75g carbs
        new_cfg = diet.apply_carb_reduction_to_recipes(cfg, 33.75)
        # fixed meals unchanged
        self.assertEqual(new_cfg["fixed_meals"], cfg["fixed_meals"])
        # protein/fat food amounts in recipes should not change for non-carb items
        # (carb foods reduced only)
        carb_foods = {"arroz_blanco","pasta","cuscus","lentejas_secas","patata","boniato","tortilla_trigo","pan_integral"}
        for cat in ("lunch","dinner"):
            for old, new in zip(cfg["recipes"][cat], new_cfg["recipes"][cat]):
                self.assertEqual(old["id"], new["id"])
                for oi, ni in zip(old["ingredients"], new["ingredients"]):
                    self.assertEqual(oi["food_id"], ni["food_id"])
                    if oi["food_id"] not in carb_foods:
                        self.assertEqual(oi.get("grams"), ni.get("grams"))
                        self.assertEqual(oi.get("units"), ni.get("units"))
                    else:
                        # carb item should be reduced or equal but not increased
                        if "grams" in oi:
                            self.assertLessEqual(float(ni["grams"]), float(oi["grams"]))

    def test_adjusted_config_still_validates(self):
        cfg = load_cfg()
        new_cfg = diet.apply_carb_reduction_to_recipes(cfg, 33.75)
        # should not raise
        diet.validate_config(new_cfg)


if __name__ == "__main__":
    unittest.main()
