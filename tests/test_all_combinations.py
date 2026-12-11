import unittest
from pathlib import Path

import diet


class AllCombinationsToleranceTests(unittest.TestCase):
    def test_all_lunch_dinner_combinations_within_tolerances(self):
        cfg = diet.load_config(Path(__file__).resolve().parents[1] / "diet.json")
        fixed = diet.fixed_meals_total(cfg)
        lunches = diet.get_recipes(cfg, "lunch")
        dinners = diet.get_recipes(cfg, "dinner")
        tol = cfg["tolerances"]
        targets = cfg["targets"]

        failures = []
        for lunch in lunches:
            for dinner in dinners:
                total = fixed + lunch.macros + dinner.macros
                deviations = {
                    "kcal": total.kcal - targets["kcal"],
                    "protein_g": total.protein_g - targets["protein_g"],
                    "fat_g": total.fat_g - targets["fat_g"],
                    "carbs_g": total.carbs_g - targets["carbs_g"],
                }
                ok = (
                    abs(deviations["kcal"]) <= tol["kcal"]
                    and abs(deviations["protein_g"]) <= tol["protein_g"]
                    and abs(deviations["fat_g"]) <= tol["fat_g"]
                    and abs(deviations["carbs_g"]) <= tol["carbs_g"]
                )
                if not ok:
                    failures.append((lunch.id, dinner.id, deviations, total))

        if failures:
            lines = [f"{len(failures)} combinaciones fuera de tolerancia:"]
            for lunch_id, dinner_id, dev, total in failures[:10]:
                lines.append(
                    f"- {lunch_id} + {dinner_id}: kcal={total.kcal:.1f} ({dev['kcal']:+.1f}), "
                    f"P={total.protein_g:.1f} ({dev['protein_g']:+.1f}), "
                    f"G={total.fat_g:.1f} ({dev['fat_g']:+.1f}), "
                    f"C={total.carbs_g:.1f} ({dev['carbs_g']:+.1f})"
                )
            self.fail("\n".join(lines))

        self.assertEqual(len(lunches) * len(dinners), 64)


if __name__ == "__main__":
    unittest.main()
