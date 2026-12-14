"""Nutrition planning logic.

Loads diet.json, validates it, computes macros, and selects daily menus.
All business logic stays here (no Telegram dependencies).
"""

from __future__ import annotations

import json
import copy
import logging
import math
import random
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytz

logger = logging.getLogger(__name__)

DIET_FILE = Path(__file__).with_name("diet.json")
REQUIRED_MACROS = ("kcal", "protein_g", "fat_g", "carbs_g")


class DietConfigError(ValueError):
    """Raised when diet.json is missing or invalid."""


@dataclass(frozen=True)
class Macros:
    kcal: float = 0.0
    protein_g: float = 0.0
    fat_g: float = 0.0
    carbs_g: float = 0.0

    def __add__(self, other: "Macros") -> "Macros":
        return Macros(
            kcal=self.kcal + other.kcal,
            protein_g=self.protein_g + other.protein_g,
            fat_g=self.fat_g + other.fat_g,
            carbs_g=self.carbs_g + other.carbs_g,
        )

    def __sub__(self, other: "Macros") -> "Macros":
        return Macros(
            kcal=self.kcal - other.kcal,
            protein_g=self.protein_g - other.protein_g,
            fat_g=self.fat_g - other.fat_g,
            carbs_g=self.carbs_g - other.carbs_g,
        )

    def scaled(self, factor: float) -> "Macros":
        return Macros(
            kcal=self.kcal * factor,
            protein_g=self.protein_g * factor,
            fat_g=self.fat_g * factor,
            carbs_g=self.carbs_g * factor,
        )

    def rounded(self, ndigits: int = 1) -> "Macros":
        return Macros(
            kcal=round(self.kcal, ndigits),
            protein_g=round(self.protein_g, ndigits),
            fat_g=round(self.fat_g, ndigits),
            carbs_g=round(self.carbs_g, ndigits),
        )

    def as_dict(self) -> dict[str, float]:
        return {
            "kcal": round(self.kcal, 2),
            "protein_g": round(self.protein_g, 2),
            "fat_g": round(self.fat_g, 2),
            "carbs_g": round(self.carbs_g, 2),
        }


@dataclass
class Ingredient:
    food_id: str
    grams: float
    display: str = ""


@dataclass
class Recipe:
    id: str
    name: str
    category: str  # lunch | dinner
    ingredients: list[Ingredient]
    instructions: str
    prep_minutes: int | None
    tags: list[str]
    max_per_week: int | None
    raw: dict[str, Any]
    macros: Macros = field(default_factory=Macros)
    main_protein_source: str | None = None


@dataclass
class FixedMeal:
    id: str
    name: str
    items: list[dict[str, Any]]
    macros: Macros = field(default_factory=Macros)


@dataclass
class MenuSelection:
    lunch: Recipe
    dinner: Recipe
    fixed_macros: Macros
    total_macros: Macros
    targets: dict[str, float]
    score: float
    within_tolerance: bool
    deviations: dict[str, float]


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise DietConfigError(msg)


def _as_float(value: Any, ctx: str) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise DietConfigError(f"{ctx}: se esperaba un número, recibido {value!r}") from exc
    _require(math.isfinite(num) and num >= 0, f"{ctx}: debe ser un número >= 0")
    return num


def _as_positive_int(value: Any, ctx: str) -> int:
    _require(isinstance(value, int) and not isinstance(value, bool) and value > 0, f"{ctx}: debe ser entero > 0")
    return value


def load_config(path: Path | None = None) -> dict[str, Any]:
    path = path or DIET_FILE
    if not path.exists():
        raise DietConfigError(f"No se encontró el archivo de configuración: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DietConfigError(f"diet.json inválido: {exc}") from exc
    _require(isinstance(data, dict), "diet.json debe contener un objeto JSON en la raíz")
    validate_config(data)
    return data


def validate_config(cfg: dict[str, Any]) -> None:
    for key in ("targets", "tolerances", "selection", "foods", "fixed_meals", "recipes", "frequency_restrictions", "timezone", "notification"):
        _require(key in cfg, f"Falta la clave obligatoria '{key}' en diet.json")

    tz = cfg["timezone"]
    _require(isinstance(tz, str) and tz, "timezone debe ser un string no vacío")
    try:
        pytz.timezone(tz)
    except Exception as exc:
        raise DietConfigError(f"timezone inválida: {tz}") from exc

    notif = cfg["notification"]
    _require(isinstance(notif, dict), "notification debe ser un objeto")
    hour = notif.get("hour")
    minute = notif.get("minute")
    _require(isinstance(hour, int) and 0 <= hour <= 23, "notification.hour debe ser entero entre 0 y 23")
    _require(isinstance(minute, int) and 0 <= minute <= 59, "notification.minute debe ser entero entre 0 y 59")

    targets = cfg["targets"]
    _require(isinstance(targets, dict), "targets debe ser un objeto")
    for k in ("kcal", "protein_g", "fat_g", "carbs_g", "steps"):
        _require(k in targets, f"targets.{k} es obligatorio")
        _as_float(targets[k], f"targets.{k}")
    _require(float(targets["kcal"]) > 0, "targets.kcal debe ser > 0")
    _require(float(targets["protein_g"]) > 0, "targets.protein_g debe ser > 0")
    _require(float(targets["steps"]) > 0, "targets.steps debe ser > 0")

    tolerances = cfg["tolerances"]
    _require(isinstance(tolerances, dict), "tolerances debe ser un objeto")
    for k in ("kcal", "protein_g"):
        _require(k in tolerances, f"tolerances.{k} es obligatorio")
        _as_float(tolerances[k], f"tolerances.{k}")

    selection = cfg["selection"]
    _require(isinstance(selection, dict), "selection debe ser un objeto")
    weights = selection.get("weights")
    _require(isinstance(weights, dict), "selection.weights debe ser un objeto")
    for k in ("kcal", "protein", "fat", "carbs"):
        _require(k in weights, f"selection.weights.{k} es obligatorio")
        _as_float(weights[k], f"selection.weights.{k}")
    for k in ("recent_penalty_days", "top_candidates"):
        _require(k in selection, f"selection.{k} es obligatorio")
        _as_positive_int(selection[k], f"selection.{k}")
    for k in ("recent_penalty", "same_main_protein_penalty", "protein_variety_bonus"):
        _require(k in selection, f"selection.{k} es obligatorio")
        _as_float(selection[k], f"selection.{k}")

    foods = cfg["foods"]
    _require(isinstance(foods, dict) and foods, "foods debe ser un objeto no vacío")
    for food_id, food in foods.items():
        _require(isinstance(food_id, str) and food_id.strip(), "Cada food_id debe ser un string no vacío")
        _require(isinstance(food, dict), f"foods.{food_id} debe ser un objeto")
        _require(isinstance(food.get("name"), str) and food["name"].strip(), f"foods.{food_id}.name es obligatorio")
        per_100g = food.get("per_100g")
        _require(isinstance(per_100g, dict), f"foods.{food_id}.per_100g es obligatorio")
        for macro in REQUIRED_MACROS:
            _require(macro in per_100g, f"foods.{food_id}.per_100g.{macro} es obligatorio")
            _as_float(per_100g[macro], f"foods.{food_id}.per_100g.{macro}")
        if "unit_g" in food:
            _as_float(food["unit_g"], f"foods.{food_id}.unit_g")
            _require(float(food["unit_g"]) > 0, f"foods.{food_id}.unit_g debe ser > 0")

    fixed_meals = cfg["fixed_meals"]
    _require(isinstance(fixed_meals, list) and fixed_meals, "fixed_meals debe ser una lista no vacía")
    seen_fixed = set()
    for meal in fixed_meals:
        _require(isinstance(meal, dict), "Cada comida fija debe ser un objeto")
        meal_id = meal.get("id")
        _require(isinstance(meal_id, str) and meal_id, "fixed_meals[].id es obligatorio")
        _require(meal_id not in seen_fixed, f"fixed_meals id duplicado: {meal_id}")
        seen_fixed.add(meal_id)
        _require(isinstance(meal.get("name"), str) and meal["name"].strip(), f"fixed_meals.{meal_id}.name es obligatorio")
        items = meal.get("items")
        _require(isinstance(items, list) and items, f"fixed_meals.{meal_id}.items debe ser una lista no vacía")
        for idx, item in enumerate(items):
            _validate_item(item, foods, f"fixed_meals.{meal_id}.items[{idx}]")

    recipes = cfg["recipes"]
    _require(isinstance(recipes, dict), "recipes debe ser un objeto")
    for cat in ("lunch", "dinner"):
        _require(isinstance(recipes.get(cat), list) and recipes[cat], f"recipes.{cat} debe ser una lista no vacía")

    seen_recipe_ids: set[str] = set()
    for cat in ("lunch", "dinner"):
        for rec in recipes[cat]:
            _validate_recipe(rec, foods, cat, seen_recipe_ids)

    restrictions = cfg["frequency_restrictions"]
    _require(isinstance(restrictions, list), "frequency_restrictions debe ser una lista")
    seen_restr = set()
    for i, rule in enumerate(restrictions):
        _require(isinstance(rule, dict), f"frequency_restrictions[{i}] debe ser un objeto")
        rid = rule.get("id")
        _require(isinstance(rid, str) and rid, f"frequency_restrictions[{i}].id es obligatorio")
        _require(rid not in seen_restr, f"frequency_restrictions id duplicado: {rid}")
        seen_restr.add(rid)
        rtype = rule.get("type")
        _require(rtype in {"ingredient_max_per_week"}, f"frequency_restrictions.{rid}.type no soportado: {rtype}")
        if rtype == "ingredient_max_per_week":
            ing = rule.get("ingredient_id")
            _require(isinstance(ing, str) and ing in foods, f"frequency_restrictions.{rid}.ingredient_id inválido")
            _as_positive_int(rule.get("max_per_week"), f"frequency_restrictions.{rid}.max_per_week")


def _validate_item(item: Any, foods: dict[str, Any], ctx: str) -> None:
    _require(isinstance(item, dict), f"{ctx} debe ser un objeto")
    food_id = item.get("food_id")
    _require(isinstance(food_id, str) and food_id in foods, f"{ctx}.food_id inválido: {food_id!r}")
    has_grams = "grams" in item
    has_units = "units" in item
    has_unit = "unit" in item
    if has_units or has_unit:
        # unit-based: needs units (count) and a per-unit gram source
        if has_units:
            _as_float(item["units"], f"{ctx}.units")
            _require(float(item["units"]) > 0, f"{ctx}.units debe ser > 0")
        # allow either {"grams":...} OR {"units":n} OR {"unit":"pieza","unit_g":...}
        if "unit_g" in item:
            _as_float(item["unit_g"], f"{ctx}.unit_g")
            _require(float(item["unit_g"]) > 0, f"{ctx}.unit_g debe ser > 0")
        elif has_units:
            food = foods[food_id]
            _require("unit_g" in food, f"{ctx}: para usar 'units' el alimento {food_id} debe definir unit_g (o el item debe definir unit_g)")
        elif not has_grams:
            raise DietConfigError(f"{ctx}: item con 'unit' debe definir 'unit_g' o 'grams'")
    if has_grams:
        _as_float(item["grams"], f"{ctx}.grams")
        _require(float(item["grams"]) > 0, f"{ctx}.grams debe ser > 0")
    if not has_grams and not has_units and not has_unit:
        raise DietConfigError(f"{ctx}: debe definir 'grams' o 'units'/'unit'")


def _validate_recipe(rec: Any, foods: dict[str, Any], expected_cat: str, seen_ids: set[str]) -> None:
    _require(isinstance(rec, dict), "Cada receta debe ser un objeto")
    rid = rec.get("id")
    _require(isinstance(rid, str) and rid.strip(), "recipes[].id es obligatorio")
    _require(rid not in seen_ids, f"ID de receta duplicado: {rid}")
    seen_ids.add(rid)
    _require(isinstance(rec.get("name"), str) and rec["name"].strip(), f"recipes.{rid}.name es obligatorio")
    cat = rec.get("category")
    _require(cat == expected_cat, f"recipes.{rid}.category debe ser '{expected_cat}'")
    ingredients = rec.get("ingredients")
    _require(isinstance(ingredients, list) and ingredients, f"recipes.{rid}.ingredients debe ser una lista no vacía")
    for idx, item in enumerate(ingredients):
        _validate_item(item, foods, f"recipes.{rid}.ingredients[{idx}]")
    instructions = rec.get("instructions")
    _require(isinstance(instructions, str) and instructions.strip(), f"recipes.{rid}.instructions es obligatorio")
    if "prep_minutes" in rec and rec["prep_minutes"] is not None:
        _as_positive_int(rec["prep_minutes"], f"recipes.{rid}.prep_minutes")
    tags = rec.get("tags", [])
    _require(isinstance(tags, list) and all(isinstance(t, str) and t for t in tags), f"recipes.{rid}.tags debe ser lista de strings")
    if "max_per_week" in rec and rec["max_per_week"] is not None:
        _as_positive_int(rec["max_per_week"], f"recipes.{rid}.max_per_week")


# -------- Macro computation --------

def macros_for_food(cfg: dict[str, Any], food_id: str, grams: float) -> Macros:
    food = cfg["foods"][food_id]
    p = food["per_100g"]
    factor = grams / 100.0
    return Macros(
        kcal=float(p["kcal"]) * factor,
        protein_g=float(p["protein_g"]) * factor,
        fat_g=float(p["fat_g"]) * factor,
        carbs_g=float(p["carbs_g"]) * factor,
    )


def resolve_item_grams(item: dict[str, Any], food: dict[str, Any]) -> float:
    if "grams" in item:
        return float(item["grams"])
    if "units" in item:
        unit_g = float(item.get("unit_g", food.get("unit_g", 0)))
        return float(item["units"]) * unit_g
    if "unit" in item:
        # "1 pieza" style with explicit unit_g
        if "unit_g" in item:
            count = float(item.get("count", 1))
            return count * float(item["unit_g"])
        if "grams" in item:
            return float(item["grams"])
    raise DietConfigError(f"No se pudo resolver gramos para item: {item!r}")


def item_macros(cfg: dict[str, Any], item: dict[str, Any]) -> Macros:
    food_id = item["food_id"]
    food = cfg["foods"][food_id]
    grams = resolve_item_grams(item, food)
    return macros_for_food(cfg, food_id, grams)


def describe_item(cfg: dict[str, Any], item: dict[str, Any]) -> str:
    food = cfg["foods"][item["food_id"]]
    name = food["name"]
    grams = resolve_item_grams(item, food)
    if "unit" in item and "units" not in item and "grams" not in item and "unit_g" in item:
        count = int(item.get("count", 1))
        unit = item["unit"]
        label = f"{count} {unit}" if count == 1 else f"{count} {unit}s"
        return f"{label} de {name.lower()} ({grams:.0f} g comestible)"
    if "units" in item and "grams" not in item:
        units = item["units"]
        if isinstance(units, float) and units.is_integer():
            units = int(units)
        return f"{units} ud. de {name.lower()} ({grams:.0f} g)"
    # default grams
    g = grams
    if float(g).is_integer():
        g = int(g)
    return f"{g} g de {name.lower()}" if not _starts_with_vowel_sound(name) else f"{g} g de {name.lower()}"


def _starts_with_vowel_sound(_name: str) -> bool:
    # kept simple; not used for now but harmless
    return False


def format_ingredient_line(cfg: dict[str, Any], item: dict[str, Any]) -> str:
    food = cfg["foods"][item["food_id"]]
    name = food["name"]
    grams = resolve_item_grams(item, food)
    g_txt = f"{grams:.0f}" if float(grams).is_integer() else f"{grams:.1f}"
    if "unit" in item and "units" not in item and "grams" not in item:
        count = item.get("count", 1)
        unit = item["unit"]
        # nicer singular/plural for pieza
        if unit == "pieza":
            label = f"{count} pieza" if count == 1 else f"{count} piezas"
        else:
            label = f"{count} {unit}"
        return f"- {label} de {name.lower()} (~{g_txt} g)"
    if "units" in item and "grams" not in item:
        units = item["units"]
        if isinstance(units, float) and units.is_integer():
            units = int(units)
        return f"- {units} ud. de {name.lower()} ({g_txt} g)"
    return f"- {g_txt} g de {name.lower()}"


def compute_fixed_meals(cfg: dict[str, Any]) -> list[FixedMeal]:
    meals: list[FixedMeal] = []
    for m in cfg["fixed_meals"]:
        total = Macros()
        for item in m["items"]:
            total = total + item_macros(cfg, item)
        meals.append(FixedMeal(id=m["id"], name=m["name"], items=m["items"], macros=total))
    return meals


def round_to_step(value: float, step: int = 1) -> float:
    """Round a number to nearest step (step>=1)."""
    try:
        step = int(step)
    except Exception:
        step = 1
    if step <= 0:
        return float(value)
    return float(int(round(float(value) / step)) * step)


def fixed_meals_total(cfg: dict[str, Any]) -> Macros:
    total = Macros()
    for meal in compute_fixed_meals(cfg):
        total = total + meal.macros
    return total


def _main_protein_source(cfg: dict[str, Any], recipe_raw: dict[str, Any]) -> str | None:
    # Heuristic: ingredient with highest protein contribution.
    best_food = None
    best_protein = -1.0
    for item in recipe_raw.get("ingredients", []):
        macros = item_macros(cfg, item)
        if macros.protein_g > best_protein:
            best_protein = macros.protein_g
            best_food = item["food_id"]
    return best_food


def build_recipe(cfg: dict[str, Any], raw: dict[str, Any]) -> Recipe:
    ingredients: list[Ingredient] = []
    total = Macros()
    for item in raw["ingredients"]:
        grams = resolve_item_grams(item, cfg["foods"][item["food_id"]])
        macros = item_macros(cfg, item)
        total = total + macros
        ingredients.append(Ingredient(food_id=item["food_id"], grams=grams, display=format_ingredient_line(cfg, item)))
    return Recipe(
        id=raw["id"],
        name=raw["name"],
        category=raw["category"],
        ingredients=ingredients,
        instructions=raw["instructions"],
        prep_minutes=raw.get("prep_minutes"),
        tags=list(raw.get("tags", [])),
        max_per_week=raw.get("max_per_week"),
        raw=raw,
        macros=total,
        main_protein_source=_main_protein_source(cfg, raw),
    )


def get_recipes(cfg: dict[str, Any], category: str) -> list[Recipe]:
    _require(category in ("lunch", "dinner"), f"Categoría inválida: {category}")
    return [build_recipe(cfg, r) for r in cfg["recipes"][category]]


def get_recipe_by_id(cfg: dict[str, Any], recipe_id: str) -> Recipe | None:
    for cat in ("lunch", "dinner"):
        for r in cfg["recipes"][cat]:
            if r["id"] == recipe_id:
                return build_recipe(cfg, r)
    return None


def recipe_contains_ingredient(raw_recipe: dict[str, Any], ingredient_id: str) -> bool:
    return any(item.get("food_id") == ingredient_id for item in raw_recipe.get("ingredients", []))


# -------- Restrictions & selection --------

def _week_start(d: date) -> date:
    # ISO week starts Monday
    return d - timedelta(days=d.weekday())


def _count_ingredient_in_week(confirmed_menus: list[dict[str, Any]], ingredient_id: str, target_date: date) -> int:
    start = _week_start(target_date)
    end = start + timedelta(days=6)
    count = 0
    for row in confirmed_menus:
        row_date = row.get("date")
        if row_date is None:
            continue
        if isinstance(row_date, str):
            row_date = date.fromisoformat(row_date)
        if not (start <= row_date <= end):
            continue
        for key in ("lunch", "dinner"):
            rec = row.get(key)
            if not rec:
                continue
            if recipe_contains_ingredient(rec, ingredient_id):
                count += 1
                # count once per menu occurrence? No, count recipe occurrences in week.
                # A menu can contain liver in dinner only; if somehow both had it, count both.
    return count


def _recipe_weekly_limit(raw_recipe: dict[str, Any]) -> int | None:
    val = raw_recipe.get("max_per_week")
    if val is None:
        return None
    return int(val)


def recipe_allowed(
    cfg: dict[str, Any],
    raw_recipe: dict[str, Any],
    confirmed_menus: list[dict[str, Any]],
    target_date: date,
    ignore_recipe_ids: set[str] | None = None,
) -> tuple[bool, str | None]:
    ignore_recipe_ids = ignore_recipe_ids or set()
    rid = raw_recipe["id"]
    # Per-recipe limit
    limit = _recipe_weekly_limit(raw_recipe)
    if limit is not None:
        start = _week_start(target_date)
        end = start + timedelta(days=6)
        used = 0
        for row in confirmed_menus:
            row_date = row.get("date")
            if isinstance(row_date, str):
                row_date = date.fromisoformat(row_date)
            if row_date is None or not (start <= row_date <= end):
                continue
            if row.get("lunch_id") == rid or row.get("dinner_id") == rid:
                # Don't count the slot we are replacing (handled by caller via ignore_recipe_ids context)
                used += 1
        # If this recipe is already the one in the slot being replaced, caller should pass adjusted history.
        if used >= limit and rid not in ignore_recipe_ids:
            return False, f"{raw_recipe['name']}: máximo {limit}/semana"

    # Ingredient restrictions
    for rule in cfg.get("frequency_restrictions", []):
        if rule.get("type") != "ingredient_max_per_week":
            continue
        ing = rule["ingredient_id"]
        if not recipe_contains_ingredient(raw_recipe, ing):
            continue
        max_per_week = int(rule["max_per_week"])
        used = _count_ingredient_in_week(confirmed_menus, ing, target_date)
        # If replacing a slot that already used this ingredient today, caller should adjust history.
        if used >= max_per_week and rid not in ignore_recipe_ids:
            ing_name = cfg["foods"].get(ing, {}).get("name", ing)
            return False, f"{ing_name}: máximo {max_per_week}/semana"
    return True, None


def _filter_history_for_replacement(
    confirmed_menus: list[dict[str, Any]],
    target_date: date,
    keep_lunch_id: str | None,
    keep_dinner_id: str | None,
) -> list[dict[str, Any]]:
    """When replacing one slot, ignore the current day's slot being replaced for restriction counting."""
    out = []
    for row in confirmed_menus:
        row_date = row.get("date")
        if isinstance(row_date, str):
            row_date = date.fromisoformat(row_date)
        if row_date == target_date:
            # clone without the slot(s) being replaced
            cloned = dict(row)
            if keep_lunch_id is None:
                cloned["lunch_id"] = None
                cloned["lunch"] = None
            else:
                cloned["lunch_id"] = keep_lunch_id
            if keep_dinner_id is None:
                cloned["dinner_id"] = None
                cloned["dinner"] = None
            else:
                cloned["dinner_id"] = keep_dinner_id
            out.append(cloned)
        else:
            out.append(row)
    return out


def _recent_recipe_penalty(recipe_id: str, recent_ids: list[str], penalty: float) -> float:
    # more recent => larger penalty
    if recipe_id not in recent_ids:
        return 0.0
    # last occurrence index from end
    indices = [i for i, rid in enumerate(recent_ids) if rid == recipe_id]
    if not indices:
        return 0.0
    last = indices[-1]
    age = (len(recent_ids) - 1) - last  # 0 = most recent
    # scale: most recent gets full penalty, older gets less
    return penalty / (1 + age)


def _protein_source_recent_bonus(source: str | None, recent_sources: list[str | None], bonus: float) -> float:
    if not source:
        return 0.0
    if source in recent_sources:
        return 0.0
    return -bonus  # negative score is better


def score_combination(
    cfg: dict[str, Any],
    lunch: Recipe,
    dinner: Recipe,
    fixed: Macros,
    recent_lunch_ids: list[str],
    recent_dinner_ids: list[str],
    recent_protein_sources: list[str | None],
) -> tuple[float, bool, dict[str, float], Macros]:
    targets = cfg["targets"]
    tolerances = cfg["tolerances"]
    weights = cfg["selection"]["weights"]

    total = fixed + lunch.macros + dinner.macros
    deviations = {
        "kcal": total.kcal - float(targets["kcal"]),
        "protein_g": total.protein_g - float(targets["protein_g"]),
        "fat_g": total.fat_g - float(targets["fat_g"]),
        "carbs_g": total.carbs_g - float(targets["carbs_g"]),
    }

    # normalized absolute deviations (kcal relative to target, grams relative to target)
    score = 0.0
    score += float(weights["kcal"]) * abs(deviations["kcal"]) / float(targets["kcal"]) * 100
    score += float(weights["protein"]) * abs(deviations["protein_g"]) / float(targets["protein_g"]) * 100
    score += float(weights["fat"]) * abs(deviations["fat_g"]) / max(float(targets["fat_g"]), 1.0) * 100
    score += float(weights["carbs"]) * abs(deviations["carbs_g"]) / max(float(targets["carbs_g"]), 1.0) * 100

    # extra penalty for under-protein (usually worse for the stated goal)
    if deviations["protein_g"] < 0:
        score += abs(deviations["protein_g"]) / float(targets["protein_g"]) * 20

    # recent repetition
    recent_penalty = float(cfg["selection"]["recent_penalty"])
    score += _recent_recipe_penalty(lunch.id, recent_lunch_ids, recent_penalty)
    score += _recent_recipe_penalty(dinner.id, recent_dinner_ids, recent_penalty)

    # same main protein in lunch and dinner
    if lunch.main_protein_source and lunch.main_protein_source == dinner.main_protein_source:
        score += float(cfg["selection"]["same_main_protein_penalty"])

    # variety bonus for protein sources not seen recently
    variety_bonus = float(cfg["selection"]["protein_variety_bonus"])
    score += _protein_source_recent_bonus(lunch.main_protein_source, recent_protein_sources, variety_bonus)
    score += _protein_source_recent_bonus(dinner.main_protein_source, recent_protein_sources, variety_bonus)

    within = abs(deviations["kcal"]) <= float(tolerances["kcal"]) and abs(deviations["protein_g"]) <= float(tolerances["protein_g"])
    return score, within, deviations, total


def select_menu(
    cfg: dict[str, Any],
    target_date: date | None = None,
    confirmed_menus: list[dict[str, Any]] | None = None,
    keep_lunch_id: str | None = None,
    keep_dinner_id: str | None = None,
    seed: int | None = None,
) -> MenuSelection:
    """Select best menu combination.

    confirmed_menus: list of dicts with keys date, lunch_id, dinner_id, lunch(raw), dinner(raw)
    keep_lunch_id/keep_dinner_id: force one side (used for "cambiar comida/cena").
    """
    target_date = target_date or today_local_date(cfg)
    confirmed_menus = confirmed_menus or []
    rng = random.Random(seed)

    fixed = fixed_meals_total(cfg)
    lunches = get_recipes(cfg, "lunch")
    dinners = get_recipes(cfg, "dinner")

    if keep_lunch_id:
        lunches = [r for r in lunches if r.id == keep_lunch_id]
        _require(bool(lunches), f"No se encontró la comida seleccionada: {keep_lunch_id}")
    if keep_dinner_id:
        dinners = [r for r in dinners if r.id == keep_dinner_id]
        _require(bool(dinners), f"No se encontró la cena seleccionada: {keep_dinner_id}")

    # Adjust history for replacement: don't count the slot being replaced on target day.
    hist = _filter_history_for_replacement(
        confirmed_menus,
        target_date,
        keep_lunch_id=keep_lunch_id if keep_lunch_id else (None if keep_dinner_id is None else _find_menu_recipe_id(confirmed_menus, target_date, "lunch")),
        keep_dinner_id=keep_dinner_id if keep_dinner_id else (None if keep_lunch_id is None else _find_menu_recipe_id(confirmed_menus, target_date, "dinner")),
    )
    # Simpler: when replacing one side, ignore that side on target day.
    if keep_lunch_id or keep_dinner_id:
        adjusted = []
        for row in confirmed_menus:
            row_date = row.get("date")
            if isinstance(row_date, str):
                row_date = date.fromisoformat(row_date)
            if row_date == target_date:
                cloned = dict(row)
                if not keep_lunch_id:
                    # lunch is being changed
                    cloned["lunch_id"] = None
                    cloned["lunch"] = None
                if not keep_dinner_id:
                    cloned["dinner_id"] = None
                    cloned["dinner"] = None
                adjusted.append(cloned)
            else:
                adjusted.append(row)
        hist = adjusted
    else:
        hist = confirmed_menus

    allowed_lunches = []
    for r in lunches:
        ok, _reason = recipe_allowed(cfg, r.raw, hist, target_date, ignore_recipe_ids={r.id} if keep_lunch_id else set())
        if ok:
            allowed_lunches.append(r)
    allowed_dinners = []
    for r in dinners:
        ok, _reason = recipe_allowed(cfg, r.raw, hist, target_date, ignore_recipe_ids={r.id} if keep_dinner_id else set())
        if ok:
            allowed_dinners.append(r)

    # Fallback: if restrictions leave nothing, allow all (but still report deviations)
    if not allowed_lunches:
        logger.warning("Ninguna comida cumple restricciones; usando catálogo completo de comidas")
        allowed_lunches = lunches
    if not allowed_dinners:
        logger.warning("Ninguna cena cumple restricciones; usando catálogo completo de cenas")
        allowed_dinners = dinners

    recent_days = int(cfg["selection"]["recent_penalty_days"])
    recent_lunch_ids = _recent_recipe_ids(confirmed_menus, "lunch_id", target_date, recent_days)
    recent_dinner_ids = _recent_recipe_ids(confirmed_menus, "dinner_id", target_date, recent_days)
    recent_sources = _recent_protein_sources(cfg, confirmed_menus, target_date, recent_days)

    candidates: list[tuple[float, bool, Recipe, Recipe, dict[str, float], Macros]] = []
    for l in allowed_lunches:
        for d in allowed_dinners:
            score, within, deviations, total = score_combination(
                cfg, l, d, fixed, recent_lunch_ids, recent_dinner_ids, recent_sources
            )
            candidates.append((score, within, l, d, deviations, total))

    _require(bool(candidates), "No hay combinaciones posibles de comida/cena")

    # Prefer within-tolerance candidates
    within_candidates = [c for c in candidates if c[1]]
    pool = within_candidates if within_candidates else candidates
    pool.sort(key=lambda x: x[0])

    top_n = min(int(cfg["selection"]["top_candidates"]), len(pool))
    top = pool[:top_n]
    chosen = rng.choice(top)

    score, within, lunch, dinner, deviations, total = chosen
    return MenuSelection(
        lunch=lunch,
        dinner=dinner,
        fixed_macros=fixed,
        total_macros=total,
        targets={k: float(cfg["targets"][k]) for k in ("kcal", "protein_g", "fat_g", "carbs_g")},
        score=score,
        within_tolerance=within,
        deviations=deviations,
    )


def _find_menu_recipe_id(confirmed_menus: list[dict[str, Any]], target_date: date, slot: str) -> str | None:
    key = f"{slot}_id"
    for row in confirmed_menus:
        row_date = row.get("date")
        if isinstance(row_date, str):
            row_date = date.fromisoformat(row_date)
        if row_date == target_date:
            return row.get(key)
    return None


def _recent_recipe_ids(confirmed_menus: list[dict[str, Any]], key: str, target_date: date, days: int) -> list[str]:
    cutoff = target_date - timedelta(days=days)
    rows = []
    for row in confirmed_menus:
        row_date = row.get("date")
        if isinstance(row_date, str):
            row_date = date.fromisoformat(row_date)
        if row_date is None:
            continue
        if cutoff <= row_date < target_date:
            rid = row.get(key)
            if rid:
                rows.append((row_date, rid))
    rows.sort(key=lambda x: x[0])
    return [rid for _, rid in rows]


def _recent_protein_sources(cfg: dict[str, Any], confirmed_menus: list[dict[str, Any]], target_date: date, days: int) -> list[str | None]:
    cutoff = target_date - timedelta(days=days)
    rows = []
    for row in confirmed_menus:
        row_date = row.get("date")
        if isinstance(row_date, str):
            row_date = date.fromisoformat(row_date)
        if row_date is None or not (cutoff <= row_date < target_date):
            continue
        for slot in ("lunch", "dinner"):
            raw = row.get(slot)
            if raw:
                rows.append((row_date, slot, _main_protein_source(cfg, raw)))
    rows.sort(key=lambda x: (x[0], x[1]))
    return [src for _, _, src in rows]


# -------- Formatting --------

def format_macros_line(macros: Macros) -> str:
    return f"{macros.kcal:.0f} kcal | P {macros.protein_g:.1f} g | G {macros.fat_g:.1f} g | C {macros.carbs_g:.1f} g"


def format_recipe_block(cfg: dict[str, Any], recipe: Recipe, title: str) -> str:
    lines = [f"**{title}: {recipe.name}**", "", "Ingredientes:"]
    for ing in recipe.raw["ingredients"]:
        lines.append(format_ingredient_line(cfg, ing))
    lines.append("")
    lines.append("Preparación:")
    lines.append(recipe.instructions)
    if recipe.prep_minutes:
        lines.append(f"Tiempo estimado: {recipe.prep_minutes} min.")
    lines.append("")
    lines.append(f"Valores: {format_macros_line(recipe.macros)}")
    return "\n".join(lines)


def format_totals(selection: MenuSelection, cfg: dict[str, Any] | None = None) -> str:
    t = selection.targets
    total = selection.total_macros
    lines = [
        "**Totales diarios (incluyendo comidas fijas)**",
        f"- Calorías: {total.kcal:.0f} / {t['kcal']:.0f} kcal ({total.kcal - t['kcal']:+.0f})",
        f"- Proteínas: {total.protein_g:.1f} / {t['protein_g']:.0f} g ({total.protein_g - t['protein_g']:+.1f})",
        f"- Grasas: {total.fat_g:.1f} / {t['fat_g']:.0f} g ({total.fat_g - t['fat_g']:+.1f})",
        f"- Carbohidratos: {total.carbs_g:.1f} / {t['carbs_g']:.0f} g ({total.carbs_g - t['carbs_g']:+.1f})",
    ]
    if not selection.within_tolerance:
        lines.append("")
        lines.append("⚠️ Ninguna combinación cumple las tolerancias configuradas; se muestra la mejor opción disponible.")
    return "\n".join(lines)


def format_daily_menu(cfg: dict[str, Any], selection: MenuSelection) -> str:
    parts = [
        "**MENÚ DE HOY**",
        "",
        format_recipe_block(cfg, selection.lunch, "Comida"),
        "",
        format_recipe_block(cfg, selection.dinner, "Cena"),
        "",
        format_totals(selection, cfg),
    ]
    return "\n".join(parts)


def format_fixed_meals(cfg: dict[str, Any]) -> str:
    meals = compute_fixed_meals(cfg)
    lines = ["**Comidas fijas del día**", ""]
    for meal in meals:
        lines.append(f"**{meal.name}**")
        for item in meal.items:
            lines.append(format_ingredient_line(cfg, item))
        lines.append(f"Subtotal: {format_macros_line(meal.macros)}")
        lines.append("")
    total = fixed_meals_total(cfg)
    lines.append(f"**Total comidas fijas:** {format_macros_line(total)}")
    return "\n".join(lines)


def format_targets(cfg: dict[str, Any]) -> str:
    t = cfg["targets"]
    tol = cfg["tolerances"]
    return (
        "**Objetivos diarios**\n"
        f"- Calorías: {t['kcal']:.0f} kcal\n"
        f"- Proteínas: {t['protein_g']:.0f} g\n"
        f"- Grasas: {t['fat_g']:.0f} g\n"
        f"- Carbohidratos: {t['carbs_g']:.0f} g\n"
        f"- Pasos: {t['steps']:.0f}\n"
        f"- Tolerancia selección: ±{tol['kcal']:.0f} kcal / ±{tol['protein_g']:.0f} g proteína"
    )


def today_local_date(cfg: dict[str, Any]) -> date:
    tz = pytz.timezone(cfg.get("timezone", "Europe/Madrid"))
    return datetime.now(tz).date()


def today_local_iso(cfg: dict[str, Any]) -> str:
    return today_local_date(cfg).isoformat()


def load_and_select_for_date(
    target_date: date | None = None,
    confirmed_menus: list[dict[str, Any]] | None = None,
    keep_lunch_id: str | None = None,
    keep_dinner_id: str | None = None,
    seed: int | None = None,
    cfg: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], MenuSelection]:
    cfg = cfg or load_config()
    selection = select_menu(
        cfg,
        target_date=target_date,
        confirmed_menus=confirmed_menus,
        keep_lunch_id=keep_lunch_id,
        keep_dinner_id=keep_dinner_id,
        seed=seed,
    )
    return cfg, selection


# -------- Dynamic calorie adjustment (config-driven) --------

def weekly_weight_trend(entries: list[dict[str, Any]], min_days: int = 21, window: int = 7) -> dict[str, Any] | None:
    """Compute weekly trend using 7-day moving averages.

    entries: list of {"fecha": "YYYY-MM-DD", "peso": float}.
    Returns None if insufficient data/span.
    """
    if not entries:
        return None
    # one weight per day (last wins)
    by_day: dict[str, float] = {}
    for r in sorted(entries, key=lambda x: x["fecha"]):
        by_day[str(r["fecha"])] = float(r["peso"])
    days = sorted(by_day.keys())
    if len(days) < window:
        return None
    # build daily series in chronological order
    series = [(d, by_day[d]) for d in days]
    # moving averages over calendar-ordered records (ignore punctual fluctuations by averaging)
    ma = []
    for i in range(len(series)):
        start = max(0, i - window + 1)
        chunk = [p for _, p in series[start:i + 1]]
        if len(chunk) == window:
            ma.append((series[i][0], sum(chunk) / window))
    if len(ma) < 2:
        # fallback to simple first/last windows when we have enough points
        if len(series) < window * 2:
            return None
        first_avg = sum(p for _, p in series[:window]) / window
        last_avg = sum(p for _, p in series[-window:]) / window
        ma = [(series[window - 1][0], first_avg), (series[-1][0], last_avg)]

    first_date = date.fromisoformat(ma[0][0])
    last_date = date.fromisoformat(ma[-1][0])
    span_days = (last_date - first_date).days
    if span_days < min_days - 1:
        # allow if enough calendar span from raw records
        raw_span = (date.fromisoformat(series[-1][0]) - date.fromisoformat(series[0][0])).days
        if raw_span < min_days - 1:
            return None
    if span_days <= 0:
        return None
    avg_first = float(ma[0][1])
    avg_last = float(ma[-1][1])
    delta_kg = avg_last - avg_first
    weekly_kg = delta_kg / (span_days / 7.0)
    return {
        "avg_first_7d": avg_first,
        "avg_last_7d": avg_last,
        "first_date": ma[0][0],
        "last_date": ma[-1][0],
        "span_days": span_days,
        "delta_kg": delta_kg,
        "weekly_kg": weekly_kg,
        "entries": len(series),
        "method": "7d_moving_average",
    }


def calculate_calorie_adjustment(
    cfg: dict[str, Any],
    trend: dict[str, Any],
    adherence: dict[str, Any] | None = None,
    abdomen_trend: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return proposed adjustment dict or None.

    Statuses: proposed_reduction, no_change, suggest_increase_review, blocked
    """
    adj = cfg.get("adjustment", {})
    if not bool(adj.get("enabled", False)):
        return None
    if not trend or trend.get("span_days", 0) < int(adj.get("evaluation_days", 21)) - 1:
        return None
    entries = int(trend.get("entries", 0))
    if entries < int(adj.get("min_weight_records", 10)):
        return None

    weekly_loss_kg = -float(trend["weekly_kg"])  # positive when losing weight
    loss_min = float(adj.get("weekly_loss_min_kg", 0.3))
    loss_max = float(adj.get("weekly_loss_max_kg", 0.5))
    current = {k: float(cfg["targets"][k]) for k in ("kcal", "protein_g", "fat_g", "carbs_g")}

    # Guardrails: insufficient adherence / not enough real data quality
    if adherence is not None:
        if not adherence.get("sufficient", False):
            return {
                "status": "no_change",
                "reason": "Adherencia insuficiente o poco registrada en el periodo; se recopilan más datos antes de ajustar.",
                "current": current,
                "proposed": current,
                "weekly_loss_kg": weekly_loss_kg,
            }
        if adherence.get("poor", False):
            return {
                "status": "no_change",
                "reason": "Adherencia baja en el periodo evaluado; no se propone reducción calórica automática.",
                "current": current,
                "proposed": current,
                "weekly_loss_kg": weekly_loss_kg,
            }

    if weekly_loss_kg < 0:
        return {
            "status": "suggest_increase_review",
            "reason": "Tendencia al alza en el periodo evaluado; revisar adherencia antes de subir calorías.",
            "current": current,
            "proposed": current,
            "weekly_loss_kg": weekly_loss_kg,
        }

    abdomen_decreasing = bool(abdomen_trend and float(abdomen_trend.get("delta_cm", 0)) <= -1.0)

    if loss_min <= weekly_loss_kg <= loss_max:
        return {
            "status": "no_change",
            "reason": f"Pérdida media {weekly_loss_kg:.2f} kg/semana (dentro de {loss_min:.2f}-{loss_max:.2f}).",
            "current": current,
            "proposed": current,
            "weekly_loss_kg": weekly_loss_kg,
        }

    if weekly_loss_kg > loss_max:
        return {
            "status": "suggest_increase_review",
            "reason": (
                f"Pérdida media {weekly_loss_kg:.2f} kg/semana (> {loss_max:.2f}). "
                "Considerar revisión al alza por rendimiento/hambre/recuperación (no automático)."
            ),
            "current": current,
            "proposed": current,
            "weekly_loss_kg": weekly_loss_kg,
        }

    # loss too slow
    if abdomen_decreasing and abs(weekly_loss_kg) < 0.15:
        return {
            "status": "no_change",
            "reason": "Peso estable pero abdomen disminuyendo; mantener objetivo temporalmente y recopilar más datos.",
            "current": current,
            "proposed": current,
            "weekly_loss_kg": weekly_loss_kg,
        }

    # propose reduction
    min_kcal = float(adj.get("min_kcal_limit", 0))
    if min_kcal <= 0:
        return {
            "status": "blocked",
            "reason": "Límite calórico inferior no definido por el usuario (adjustment.min_kcal_limit).",
            "current": current,
            "proposed": current,
            "weekly_loss_kg": weekly_loss_kg,
        }

    reduction_pct = float(adj.get("calorie_reduction_pct", 0.05))
    new_kcal = round_to_step(current["kcal"] * (1.0 - reduction_pct), int(adj.get("rounding_kcal_step", 5)))
    if new_kcal < min_kcal:
        return {
            "status": "blocked",
            "reason": f"La reducción del {reduction_pct*100:.0f}% bajaría de {min_kcal:.0f} kcal (límite inferior configurado).",
            "current": current,
            "proposed": current,
            "weekly_loss_kg": weekly_loss_kg,
        }

    delta_kcal = new_kcal - current["kcal"]  # negative
    delta_carbs_g = delta_kcal / 4.0
    new_carbs = round_to_step(current["carbs_g"] + delta_carbs_g, 1)
    proposed = {
        "kcal": float(new_kcal),
        "protein_g": float(current["protein_g"]),
        "fat_g": float(current["fat_g"]),
        "carbs_g": float(new_carbs),
    }
    return {
        "status": "proposed_reduction",
        "reason": f"Pérdida media {weekly_loss_kg:.2f} kg/semana (< {loss_min:.2f} kg/semana).",
        "current": current,
        "proposed": proposed,
        "delta_kcal": float(delta_kcal),
        "delta_carbs_g": float(delta_carbs_g),
        "weekly_loss_kg": weekly_loss_kg,
    }


def apply_carb_reduction_to_recipes(cfg: dict[str, Any], carb_reduction_g_total_per_day: float) -> dict[str, Any]:
    """Return a NEW config with carbs reduced in lunch/dinner recipes (fixed meals intact).

    Distributes reduction across lunch and dinner carb sources proportionally.
    """
    new_cfg = copy.deepcopy(cfg)
    reduction = float(carb_reduction_g_total_per_day)
    if reduction <= 0:
        return new_cfg

    # Split reduction equally between lunch and dinner (simple and predictable).
    per_category = reduction / 2.0
    carb_foods = {
        "arroz_blanco", "pasta", "cuscus", "lentejas_secas", "patata", "boniato", "tortilla_trigo", "pan_integral"
    }
    for cat in ("lunch", "dinner"):
        recipes = new_cfg.get("recipes", {}).get(cat, [])
        if not recipes:
            continue
        per_recipe = per_category / len(recipes)
        for recipe in recipes:
            # reduce primary carb ingredient grams by equivalent of per_recipe carbs
            carb_items = [it for it in recipe.get("ingredients", []) if it.get("food_id") in carb_foods]
            if not carb_items:
                continue
            item = carb_items[0]
            food = new_cfg["foods"][item["food_id"]]
            carbs_per_100 = float(food["per_100g"]["carbs_g"]) or 1.0
            grams_delta = (per_recipe / carbs_per_100) * 100.0
            if "grams" in item:
                new_grams = max(30.0, float(item["grams"]) - grams_delta)
                # round to 5g
                item["grams"] = int(round(new_grams / 5.0) * 5)
    return new_cfg


def validate_all_recipe_combinations(cfg: dict[str, Any]) -> dict[str, Any]:
    fixed = fixed_meals_total(cfg)
    lunches = get_recipes(cfg, "lunch")
    dinners = get_recipes(cfg, "dinner")
    tol = cfg.get("tolerances", {})
    targets = cfg.get("targets", {})
    failures = []
    max_abs = {"kcal": 0.0, "protein_g": 0.0, "fat_g": 0.0, "carbs_g": 0.0}
    for lunch in lunches:
        for dinner in dinners:
            total = fixed + lunch.macros + dinner.macros
            devs = {
                "kcal": total.kcal - float(targets["kcal"]),
                "protein_g": total.protein_g - float(targets["protein_g"]),
                "fat_g": total.fat_g - float(targets["fat_g"]),
                "carbs_g": total.carbs_g - float(targets["carbs_g"]),
            }
            for k, v in devs.items():
                max_abs[k] = max(max_abs[k], abs(v))
            ok = all(abs(devs[k]) <= float(tol[k]) for k in ("kcal", "protein_g", "fat_g", "carbs_g"))
            if not ok:
                failures.append({"lunch": lunch.id, "dinner": dinner.id, "total": total.as_dict(), "deviations": devs})
    total_count = len(lunches) * len(dinners)
    return {
        "total_combinations": total_count,
        "valid_combinations": total_count - len(failures),
        "invalid_combinations": len(failures),
        "valid_pct": ((total_count - len(failures)) / total_count * 100.0) if total_count else 0.0,
        "max_abs_deviations": max_abs,
        "failures": failures,
        "fixed_macros": fixed.as_dict(),
        "remaining_for_lunch_dinner": (Macros(
            kcal=float(targets["kcal"]) - fixed.kcal,
            protein_g=float(targets["protein_g"]) - fixed.protein_g,
            fat_g=float(targets["fat_g"]) - fixed.fat_g,
            carbs_g=float(targets["carbs_g"]) - fixed.carbs_g,
        )).as_dict(),
    }

def save_config(cfg: dict[str, Any], config_path: str | Path | None = None) -> Path:
    path = Path(config_path) if config_path else (Path(__file__).resolve().parent / "diet.json")
    validate_config(cfg)
    tmp = path.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)
    return path


def apply_calorie_adjustment_to_config(cfg: dict[str, Any], adjustment: dict[str, Any]) -> dict[str, Any]:
    """Apply proposed adjustment to a config copy: update targets and reduce carbs in recipes.

    Only supports reduction (carbs only) as per spec. Keeps fixed meals intact.
    Re-validates config and recipe combo tolerances.
    """
    if adjustment.get("status") != "proposed_reduction":
        raise DietConfigError(f"No se puede aplicar ajuste con status={adjustment.get('status')}")
    new_cfg = copy.deepcopy(cfg)
    proposed = adjustment["proposed"]
    # update targets (protein/fat unchanged by spec)
    new_cfg["targets"]["kcal"] = float(proposed["kcal"])
    new_cfg["targets"]["protein_g"] = float(proposed["protein_g"])
    new_cfg["targets"]["fat_g"] = float(proposed["fat_g"])
    new_cfg["targets"]["carbs_g"] = float(proposed["carbs_g"])

    carb_reduction_g = float(cfg["targets"]["carbs_g"]) - float(proposed["carbs_g"])
    new_cfg = apply_carb_reduction_to_recipes(new_cfg, carb_reduction_g)
    validate_config(new_cfg)
    check = validate_all_recipe_combinations(new_cfg)
    if check["invalid_combinations"] > 0:
        raise DietConfigError(
            "El ajuste rompería la tolerancia nutricional de "
            f"{check['invalid_combinations']}/{check['total_combinations']} combinaciones. "
            "Ajusta las recetas manualmente antes de aplicar."
        )
    return new_cfg

