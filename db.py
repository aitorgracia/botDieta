import sqlite3
import logging
import json
from datetime import datetime, timedelta, date
from typing import Any

import pytz

DB_FILE = "dieta.db"
logger = logging.getLogger(__name__)

# Definimos la zona horaria de Madrid de forma global
TZ_MADRID = pytz.timezone("Europe/Madrid")


def get_conn():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    """Crea las tablas si no existen y aplica migraciones ligeras/no destructivas."""
    with get_conn() as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS pesos (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                fecha     TEXT NOT NULL,
                semana    INTEGER NOT NULL,
                anio      INTEGER NOT NULL,
                peso      REAL NOT NULL,
                creado_en TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS historico (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                fecha_cierre TEXT NOT NULL,
                media_peso   REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS daily_menus (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                fecha_local          TEXT NOT NULL UNIQUE,
                lunch_recipe_id      TEXT NOT NULL,
                dinner_recipe_id     TEXT NOT NULL,
                lunch_snapshot_json  TEXT NOT NULL,
                dinner_snapshot_json TEXT NOT NULL,
                fixed_snapshot_json  TEXT NOT NULL,
                totals_json          TEXT NOT NULL,
                targets_json         TEXT NOT NULL,
                deviations_json      TEXT NOT NULL,
                within_tolerance     INTEGER NOT NULL DEFAULT 0,
                status               TEXT NOT NULL DEFAULT 'recommended',
                confirmed_at         TEXT,
                created_at           TEXT NOT NULL,
                updated_at           TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_daily_menus_fecha ON daily_menus(fecha_local);
            CREATE INDEX IF NOT EXISTS idx_daily_menus_status ON daily_menus(status);

            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS nutrition_adjustments (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                fecha                TEXT NOT NULL,
                reason               TEXT NOT NULL,
                old_targets_json     TEXT NOT NULL,
                new_targets_json     TEXT NOT NULL,
                weight_trend_json    TEXT NOT NULL,
                status               TEXT NOT NULL DEFAULT 'proposed',
                applied_at           TEXT,
                user_confirmed       INTEGER NOT NULL DEFAULT 0,
                notes                TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_nutrition_adjustments_fecha ON nutrition_adjustments(fecha);

            -- Medidas corporales (valores NULL = omitido/no registrado; nunca 0 por ausencia)
            CREATE TABLE IF NOT EXISTS body_measurements (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                fecha      TEXT NOT NULL UNIQUE,
                abdomen_cm REAL,
                cintura_cm REAL,
                cadera_cm  REAL,
                pecho_cm   REAL,
                brazo_cm   REAL,
                muslo_cm   REAL,
                cuello_cm  REAL,
                notas      TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_body_measurements_fecha ON body_measurements(fecha);

            -- Adherencia diaria a dieta (separada de confirmación de menú planificado)
            CREATE TABLE IF NOT EXISTS diet_adherence (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                fecha      TEXT NOT NULL UNIQUE,
                status     TEXT NOT NULL, -- cumplido | cambios | no_cumplido
                notes      TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_diet_adherence_fecha ON diet_adherence(fecha);
        """)

        # Migraciones suaves para BDs existentes (idempotentes)
        # pesos: índice único por día lógico (fecha). Si hay duplicados históricos, conservamos el más reciente.
        peso_dups = conn.execute(
            """
            SELECT fecha, COUNT(*) AS c
            FROM pesos
            GROUP BY fecha
            HAVING COUNT(*) > 1
            """
        ).fetchall()
        if peso_dups:
            for row in peso_dups:
                fecha = row["fecha"]
                keep = conn.execute(
                    "SELECT id FROM pesos WHERE fecha = ? ORDER BY id DESC LIMIT 1",
                    (fecha,),
                ).fetchone()
                if keep:
                    conn.execute(
                        "DELETE FROM pesos WHERE fecha = ? AND id <> ?",
                        (fecha, keep["id"]),
                    )
            logger.warning("Migración pesos: duplicados por fecha consolidados al último registro (%s fechas).", len(peso_dups))

        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_pesos_fecha_unique ON pesos(fecha)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pesos_anio_semana ON pesos(anio, semana)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pesos_fecha ON pesos(fecha)")

        # historico: evitar duplicados por fecha_cierre manteniendo el último id
        hist_dups = conn.execute(
            """
            SELECT fecha_cierre, COUNT(*) AS c FROM historico
            GROUP BY fecha_cierre HAVING COUNT(*) > 1
            """
        ).fetchall()
        for row in hist_dups:
            keep = conn.execute(
                "SELECT id FROM historico WHERE fecha_cierre = ? ORDER BY id DESC LIMIT 1",
                (row["fecha_cierre"],),
            ).fetchone()
            if keep:
                conn.execute("DELETE FROM historico WHERE fecha_cierre = ? AND id <> ?", (row["fecha_cierre"], keep["id"]))
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_historico_fecha_cierre_unique ON historico(fecha_cierre)")
    logger.info("Base de datos inicializada correctamente.")


# --- CAPA DE PESOS DIARIOS ---

def guardar_peso(peso: float, fecha: str | None = None, sustituir: bool = False):
    """Guarda un peso. Si ya existe uno ese día, no duplica salvo confirmación (sustituir=True)."""
    ahora = datetime.now(TZ_MADRID)
    fecha_hoy = fecha or ahora.strftime("%Y-%m-%d")
    dt = datetime.strptime(fecha_hoy, "%Y-%m-%d")
    anio_actual, semana_actual, _ = dt.isocalendar()
    creado_en = ahora.strftime("%Y-%m-%d %H:%M:%S")

    with get_conn() as conn:
        existente = conn.execute(
            "SELECT id, peso FROM pesos WHERE fecha = ? ORDER BY id DESC LIMIT 1",
            (fecha_hoy,),
        ).fetchone()

        if existente and not sustituir:
            return {"status": "duplicate", "fecha": fecha_hoy, "previous": float(existente["peso"]), "new": float(peso)}

        if existente and sustituir:
            conn.execute(
                "UPDATE pesos SET peso = ?, semana = ?, anio = ?, creado_en = ? WHERE id = ?",
                (float(peso), semana_actual, anio_actual, creado_en, existente["id"]),
            )
            conn.execute("DELETE FROM pesos WHERE fecha = ? AND id <> ?", (fecha_hoy, existente["id"]))
            logger.info("Peso sustituido: %s kg — %s (id=%s)", peso, fecha_hoy, existente["id"])
            return {"status": "replaced", "fecha": fecha_hoy, "previous": float(existente["peso"]), "new": float(peso)}

        conn.execute(
            "INSERT INTO pesos (fecha, semana, anio, peso, creado_en) VALUES (?, ?, ?, ?, ?)",
            (fecha_hoy, semana_actual, anio_actual, peso, creado_en)
        )
    logger.info("Peso guardado: %s kg — %s Semana %s (%s Madrid)", peso, fecha_hoy, semana_actual, creado_en)
    return {"status": "saved", "fecha": fecha_hoy, "previous": None, "new": float(peso)}


def _iso_week_start(anio: int, semana: int) -> date:
    return datetime.fromisocalendar(anio, semana, 1).date()


def _iso_week_end(anio: int, semana: int) -> date:
    return datetime.fromisocalendar(anio, semana, 7).date()


def _iter_iso_weeks(start_anio: int, start_semana: int, end_anio: int, end_semana: int):
    cur = _iso_week_start(start_anio, start_semana)
    end = _iso_week_start(end_anio, end_semana)
    while cur <= end:
        iso = cur.isocalendar()
        yield iso.year, iso.week
        cur += timedelta(days=7)


def recalcular_historico_semana(anio: int, semana: int) -> dict[str, Any] | None:
    """Recalcula y upserta la media semanal desde pesos diarios (sin borrar pesos)."""
    pesos = pesos_por_semana(semana, anio)
    fecha_cierre = _iso_week_end(anio, semana).isoformat()
    with get_conn() as conn:
        if not pesos:
            # No inventar semanas vacías; si no hay datos, no crear/actualizar media ficticia.
            conn.execute("DELETE FROM historico WHERE fecha_cierre = ? AND media_peso = 0.0", (fecha_cierre,))
            return None
        media = round(sum(pesos) / len(pesos), 2)
        conn.execute(
            """
            INSERT INTO historico (fecha_cierre, media_peso) VALUES (?, ?)
            ON CONFLICT(fecha_cierre) DO UPDATE SET media_peso = excluded.media_peso
            """,
            (fecha_cierre, media),
        )
    return {"anio": anio, "semana": semana, "fecha_cierre": fecha_cierre, "media_peso": media, "n": len(pesos)}


def cerrar_semanas_pendientes(anio_actual: int | None = None, semana_actual: int | None = None) -> list[dict[str, Any]]:
    """Cierra/actualiza semanas ISO anteriores a la actual de forma idempotente.

    - No borra pesos diarios.
    - No crea semanas vacías con 0 kg.
    - Funciona aunque no haya pesaje el domingo.
    """
    ahora = datetime.now(TZ_MADRID)
    if anio_actual is None or semana_actual is None:
        iso = ahora.isocalendar()
        anio_actual, semana_actual = iso.year, iso.week

    with get_conn() as conn:
        bounds = conn.execute("SELECT MIN(fecha) AS min_fecha, MAX(fecha) AS max_fecha FROM pesos").fetchone()
    if not bounds or not bounds["min_fecha"]:
        return []

    min_fecha = datetime.strptime(bounds["min_fecha"], "%Y-%m-%d").date()
    max_fecha = datetime.strptime(bounds["max_fecha"], "%Y-%m-%d").date()
    # solo semanas completas/anteriores a la actual
    current_start = _iso_week_start(anio_actual, semana_actual)
    end_fecha = min(max_fecha, current_start - timedelta(days=1))
    if end_fecha < min_fecha:
        return []

    start_iso = min_fecha.isocalendar()
    end_iso = end_fecha.isocalendar()
    cerradas = []
    for anio, semana in _iter_iso_weeks(start_iso.year, start_iso.week, end_iso.year, end_iso.week):
        res = recalcular_historico_semana(anio, semana)
        if res:
            cerradas.append(res)
    if cerradas:
        logger.info("Semanas recalculadas/cerradas (idempotente): %s", len(cerradas))
    return cerradas


def pesos_semana_actual() -> list[float]:
    """Devuelve todos los pesos registrados en la semana ISO en curso."""
    anio, semana, _ = datetime.now(TZ_MADRID).isocalendar()
    return pesos_por_semana(semana, anio)


def pesos_por_semana(semana: int, anio: int) -> list[float]:
    """Recupera los pesos de cualquier combinación de semana/año específica."""
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT peso FROM pesos
            WHERE semana = ? AND anio = ?
            ORDER BY id ASC
        """, (semana, anio)).fetchall()
    return [r["peso"] for r in rows]


def borrar_ultimo_peso() -> float | None:
    """Elimina el último registro de peso de la tabla pesos."""
    with get_conn() as conn:
        row = conn.execute("SELECT id, peso FROM pesos ORDER BY id DESC LIMIT 1").fetchone()
        if not row:
            return None
        conn.execute("DELETE FROM pesos WHERE id = ?", (row["id"],))
    return row["peso"]


# --- CAPA HISTÓRICA ---

def guardar_historico(fecha_cierre: str, media: float):
    """Interfaz estándar usada desde handlers.py para el cierre manual del domingo."""
    guardar_historico_automatico(fecha_cierre, media)


def guardar_historico_automatico(fecha_cierre: str, media: float):
    """Upsert idempotente de media semanal. Conserva histórico indefinidamente."""
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO historico (fecha_cierre, media_peso) VALUES (?, ?)
            ON CONFLICT(fecha_cierre) DO UPDATE SET media_peso = excluded.media_peso
            """,
            (fecha_cierre, round(float(media), 2))
        )
    logger.info("Histórico guardado: %.2f kg — %s", float(media), fecha_cierre)


def obtener_historico(semanas: int = 12) -> list[sqlite3.Row]:
    """Devuelve los cierres guardados para pintarlos en el comando /historico."""
    with get_conn() as conn:
        return conn.execute(
            "SELECT fecha_cierre, media_peso FROM historico ORDER BY id DESC LIMIT ?",
            (semanas,)
        ).fetchall()


# --- CAPA DE MENÚS DIARIOS ---

def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _json_loads(value: str | None) -> Any:
    if value is None:
        return None
    return json.loads(value)


def _row_to_menu(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    for key in ("lunch_snapshot_json", "dinner_snapshot_json", "fixed_snapshot_json", "totals_json", "targets_json", "deviations_json"):
        d[key.replace("_json", "")] = _json_loads(d.get(key))
    return d


def obtener_menu_por_fecha(fecha_local: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM daily_menus WHERE fecha_local = ?",
            (fecha_local,),
        ).fetchone()
    return _row_to_menu(row)


def guardar_menu_recomendado(
    fecha_local: str,
    lunch_recipe_id: str,
    dinner_recipe_id: str,
    lunch_snapshot: dict[str, Any],
    dinner_snapshot: dict[str, Any],
    fixed_snapshot: dict[str, Any],
    totals: dict[str, Any],
    targets: dict[str, Any],
    deviations: dict[str, Any],
    within_tolerance: bool,
) -> dict[str, Any]:
    now = datetime.now(TZ_MADRID).strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        existing = conn.execute("SELECT id FROM daily_menus WHERE fecha_local = ?", (fecha_local,)).fetchone()
        payload = (
            lunch_recipe_id,
            dinner_recipe_id,
            _json_dumps(lunch_snapshot),
            _json_dumps(dinner_snapshot),
            _json_dumps(fixed_snapshot),
            _json_dumps(totals),
            _json_dumps(targets),
            _json_dumps(deviations),
            1 if within_tolerance else 0,
            "recommended",
            None,
            now,
            fecha_local,
        )
        if existing:
            conn.execute(
                """
                UPDATE daily_menus
                SET lunch_recipe_id=?, dinner_recipe_id=?, lunch_snapshot_json=?, dinner_snapshot_json=?,
                    fixed_snapshot_json=?, totals_json=?, targets_json=?, deviations_json=?, within_tolerance=?,
                    status=?, confirmed_at=?, updated_at=?
                WHERE fecha_local=?
                """,
                payload,
            )
        else:
            conn.execute(
                """
                INSERT INTO daily_menus (
                    lunch_recipe_id, dinner_recipe_id, lunch_snapshot_json, dinner_snapshot_json,
                    fixed_snapshot_json, totals_json, targets_json, deviations_json, within_tolerance,
                    status, confirmed_at, updated_at, fecha_local, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lunch_recipe_id,
                    dinner_recipe_id,
                    _json_dumps(lunch_snapshot),
                    _json_dumps(dinner_snapshot),
                    _json_dumps(fixed_snapshot),
                    _json_dumps(totals),
                    _json_dumps(targets),
                    _json_dumps(deviations),
                    1 if within_tolerance else 0,
                    "recommended",
                    None,
                    now,
                    fecha_local,
                    now,
                ),
            )
    return obtener_menu_por_fecha(fecha_local)  # type: ignore[return-value]


def confirmar_menu(fecha_local: str) -> dict[str, Any] | None:
    now = datetime.now(TZ_MADRID).strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        row = conn.execute("SELECT id, status FROM daily_menus WHERE fecha_local = ?", (fecha_local,)).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE daily_menus SET status='confirmed', confirmed_at=?, updated_at=? WHERE fecha_local=?",
            (now, now, fecha_local),
        )
    return obtener_menu_por_fecha(fecha_local)


def obtener_historial_menus(limite: int = 14) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM daily_menus
            ORDER BY fecha_local DESC
            LIMIT ?
            """,
            (limite,),
        ).fetchall()
    return [m for m in (_row_to_menu(r) for r in rows) if m]


def obtener_menus_confirmados(desde_fecha: str | None = None, hasta_fecha: str | None = None) -> list[dict[str, Any]]:
    query = "SELECT * FROM daily_menus WHERE status='confirmed'"
    params: list[Any] = []
    if desde_fecha:
        query += " AND fecha_local >= ?"
        params.append(desde_fecha)
    if hasta_fecha:
        query += " AND fecha_local <= ?"
        params.append(hasta_fecha)
    query += " ORDER BY fecha_local ASC"
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
    menus: list[dict[str, Any]] = []
    for r in rows:
        menu = _row_to_menu(r)
        if not menu:
            continue
        # convenience fields for diet selection logic
        menu["date"] = menu["fecha_local"]
        menu["lunch_id"] = menu["lunch_recipe_id"]
        menu["dinner_id"] = menu["dinner_recipe_id"]
        menu["lunch"] = menu.get("lunch_snapshot")
        menu["dinner"] = menu.get("dinner_snapshot")
        menus.append(menu)
    return menus


def obtener_menus_para_contexto(target_date: str, dias_atras: int = 30) -> list[dict[str, Any]]:
    """Devuelve menús confirmados recientes para restricciones/variedad."""
    desde = (date.fromisoformat(target_date) - timedelta(days=dias_atras)).isoformat()
    return obtener_menus_confirmados(desde_fecha=desde, hasta_fecha=target_date)


# --- ESTADÍSTICAS DE PESO ---

def obtener_pesos_recientes(dias: int = 30) -> list[dict[str, Any]]:
    """Devuelve pesos de los últimos N días (por fecha local almacenada)."""
    cutoff = (datetime.now(TZ_MADRID).date() - timedelta(days=dias - 1)).isoformat()
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT fecha, peso, creado_en
            FROM pesos
            WHERE fecha >= ?
            ORDER BY fecha ASC, id ASC
            """,
            (cutoff,),
        ).fetchall()
    return [dict(r) for r in rows]


def obtener_pesos_diarios_ordenados(limit_days: int = 60) -> list[dict[str, Any]]:
    """Devuelve un peso por día (el último del día) para métricas de tendencia."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT p.fecha, p.peso
            FROM pesos p
            JOIN (
                SELECT fecha, MAX(id) AS max_id
                FROM pesos
                GROUP BY fecha
            ) last ON p.id = last.max_id
            ORDER BY p.fecha DESC
            LIMIT ?
            """,
            (limit_days,),
        ).fetchall()
    out = [dict(r) for r in rows]
    out.reverse()
    return out


# --- SETTINGS / PREFERENCIAS ---

def get_setting(key: str, default: str | None = None) -> str | None:
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if not row:
        return default
    return str(row["value"])


def set_setting(key: str, value: str) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )


def get_daily_notifications_enabled() -> bool:
    return get_setting("daily_notifications_enabled", "1") != "0"


def set_daily_notifications_enabled(enabled: bool) -> None:
    set_setting("daily_notifications_enabled", "1" if enabled else "0")

# --- AJUSTES DINÁMICOS DE NUTRICIÓN ---

def add_nutrition_adjustment(fecha: str, reason: str, old_targets: dict[str, Any], new_targets: dict[str, Any], weight_trend: dict[str, Any], status: str = "proposed", notes: str | None = None) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO nutrition_adjustments
            (fecha, reason, old_targets_json, new_targets_json, weight_trend_json, status, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (str(fecha), reason, json.dumps(old_targets, ensure_ascii=False), json.dumps(new_targets, ensure_ascii=False), json.dumps(weight_trend, ensure_ascii=False), status, notes),
        )
        return int(cur.lastrowid)


def _row_to_adjustment(row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "fecha": row["fecha"],
        "reason": row["reason"],
        "old_targets": json.loads(row["old_targets_json"]),
        "new_targets": json.loads(row["new_targets_json"]),
        "weight_trend": json.loads(row["weight_trend_json"]),
        "status": row["status"],
        "applied_at": row["applied_at"],
        "user_confirmed": bool(row["user_confirmed"]),
        "notes": row["notes"],
    }


def get_last_nutrition_adjustment(statuses: list[str] | None = None) -> dict[str, Any] | None:
    query = "SELECT * FROM nutrition_adjustments"
    params: list[Any] = []
    if statuses:
        placeholders = ",".join("?" for _ in statuses)
        query += f" WHERE status IN ({placeholders})"
        params.extend(statuses)
    query += " ORDER BY id DESC LIMIT 1"
    with get_conn() as conn:
        row = conn.execute(query, params).fetchone()
    return _row_to_adjustment(row) if row else None


def get_pending_nutrition_adjustment() -> dict[str, Any] | None:
    return get_last_nutrition_adjustment(statuses=["proposed"])


def update_nutrition_adjustment_status(adjustment_id: int, status: str, user_confirmed: bool | None = None, notes: str | None = None, applied_at: str | None = None) -> bool:
    fields = ["status = ?"]
    params: list[Any] = [status]
    if user_confirmed is not None:
        fields.append("user_confirmed = ?")
        params.append(1 if user_confirmed else 0)
    if notes is not None:
        fields.append("notes = ?")
        params.append(notes)
    if applied_at is not None:
        fields.append("applied_at = ?")
        params.append(str(applied_at))
    params.append(int(adjustment_id))
    with get_conn() as conn:
        cur = conn.execute(f"UPDATE nutrition_adjustments SET {', '.join(fields)} WHERE id = ?", params)
        return cur.rowcount > 0


def get_weight_entries_since(fecha_desde: str) -> list[dict[str, Any]]:
    """Pesos diarios (último registro por día) desde una fecha ISO."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT p.fecha, p.peso
            FROM pesos p
            JOIN (
                SELECT fecha, MAX(id) AS max_id
                FROM pesos
                WHERE fecha >= ?
                GROUP BY fecha
            ) last ON p.id = last.max_id
            ORDER BY p.fecha ASC
            """,
            (str(fecha_desde),),
        ).fetchall()
    return [{"fecha": row["fecha"], "peso": float(row["peso"])} for row in rows]


# --- MEDIDAS CORPORALES ---

MEASUREMENT_FIELDS = [
    ("abdomen_cm", "Abdomen (ombligo)"),
    ("cintura_cm", "Cintura (punto más estrecho)"),
    ("cadera_cm", "Cadera"),
    ("pecho_cm", "Pecho"),
    ("brazo_cm", "Brazo"),
    ("muslo_cm", "Muslo"),
    ("cuello_cm", "Cuello"),
]


def upsert_body_measurement(fecha: str, values: dict[str, float | None], notas: str | None = None) -> dict[str, Any]:
    now = datetime.now(TZ_MADRID).strftime("%Y-%m-%d %H:%M:%S")
    cols = [k for k, _ in MEASUREMENT_FIELDS]
    clean = {k: (float(values[k]) if values.get(k) is not None else None) for k in cols}
    with get_conn() as conn:
        existing = conn.execute("SELECT id FROM body_measurements WHERE fecha = ?", (fecha,)).fetchone()
        if existing:
            sets = ", ".join([f"{k} = ?" for k in cols] + ["notas = ?", "updated_at = ?"])
            conn.execute(
                f"UPDATE body_measurements SET {sets} WHERE fecha = ?",
                (*[clean[k] for k in cols], notas, now, fecha),
            )
        else:
            conn.execute(
                f"""
                INSERT INTO body_measurements (fecha, {', '.join(cols)}, notas, created_at, updated_at)
                VALUES (?, {', '.join(['?']*len(cols))}, ?, ?, ?)
                """,
                (fecha, *[clean[k] for k in cols], notas, now, now),
            )
        row = conn.execute("SELECT * FROM body_measurements WHERE fecha = ?", (fecha,)).fetchone()
    return dict(row)


def get_body_measurement_by_date(fecha: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM body_measurements WHERE fecha = ?", (fecha,)).fetchone()
    return dict(row) if row else None


def get_latest_body_measurement() -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM body_measurements ORDER BY fecha DESC, id DESC LIMIT 1").fetchone()
    return dict(row) if row else None


def get_body_measurements(limit: int = 30) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM body_measurements ORDER BY fecha DESC, id DESC LIMIT ?", (int(limit),)).fetchall()
    return [dict(r) for r in rows]


def delete_body_measurement(fecha: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM body_measurements WHERE fecha = ?", (fecha,))
        return cur.rowcount > 0


def get_enabled_measurement_fields() -> list[tuple[str, str]]:
    raw = get_setting("measurement_fields_enabled")
    if not raw:
        return MEASUREMENT_FIELDS[:]
    try:
        enabled = set(json.loads(raw))
        out = [(k, label) for k, label in MEASUREMENT_FIELDS if k in enabled]
        return out or MEASUREMENT_FIELDS[:]
    except Exception:
        return MEASUREMENT_FIELDS[:]


def set_enabled_measurement_fields(keys: list[str]) -> None:
    valid = {k for k, _ in MEASUREMENT_FIELDS}
    filtered = [k for k in keys if k in valid]
    if not filtered:
        raise ValueError("Debe quedar al menos una medida activa")
    set_setting("measurement_fields_enabled", json.dumps(filtered, ensure_ascii=False))


def has_body_measurement_on_or_after(fecha_iso: str) -> bool:
    with get_conn() as conn:
        row = conn.execute("SELECT 1 FROM body_measurements WHERE fecha >= ? LIMIT 1", (fecha_iso,)).fetchone()
    return bool(row)


def get_measurement_series(field: str, days: int | None = None) -> list[dict[str, Any]]:
    valid = {k for k, _ in MEASUREMENT_FIELDS}
    if field not in valid:
        raise ValueError("Campo de medida no válido")
    params = []
    where = f"WHERE {field} IS NOT NULL"
    if days:
        cutoff = (datetime.now(TZ_MADRID).date() - timedelta(days=days - 1)).isoformat()
        where += " AND fecha >= ?"
        params.append(cutoff)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT fecha, {field} AS value FROM body_measurements {where} ORDER BY fecha ASC, id ASC",
            tuple(params),
        ).fetchall()
    return [{"fecha": r["fecha"], "value": float(r["value"])} for r in rows]


# --- ADHERENCIA DIETA ---

def upsert_diet_adherence(fecha: str, status: str, notes: str | None = None) -> dict[str, Any]:
    if status not in {"cumplido", "cambios", "no_cumplido"}:
        raise ValueError("Estado de adherencia no válido")
    now = datetime.now(TZ_MADRID).strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO diet_adherence (fecha, status, notes, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(fecha) DO UPDATE SET status=excluded.status, notes=excluded.notes, updated_at=excluded.updated_at
            """,
            (fecha, status, notes, now, now),
        )
        row = conn.execute("SELECT * FROM diet_adherence WHERE fecha = ?", (fecha,)).fetchone()
    return dict(row)


def get_diet_adherence(fecha: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM diet_adherence WHERE fecha = ?", (fecha,)).fetchone()
    return dict(row) if row else None


def get_diet_adherence_since(fecha_desde: str) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM diet_adherence WHERE fecha >= ? ORDER BY fecha ASC",
            (fecha_desde,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_adherence_summary(days: int = 7) -> dict[str, Any]:
    desde = (datetime.now(TZ_MADRID).date() - timedelta(days=days - 1)).isoformat()
    rows = get_diet_adherence_since(desde)
    counts = {"cumplido": 0, "cambios": 0, "no_cumplido": 0}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    answered = len(rows)
    return {
        "days": days,
        "desde": desde,
        "answered": answered,
        "missing": max(0, days - answered),
        "counts": counts,
        "rows": rows,
    }


def get_weekly_adherence_for_adjustment(days: int = 21) -> dict[str, Any]:
    summary = get_adherence_summary(days=days)
    answered = summary["answered"]
    cumplido = summary["counts"]["cumplido"]
    no_cumplido = summary["counts"]["no_cumplido"]
    cambios = summary["counts"]["cambios"]
    # "insufficient" if too few answers
    sufficient = answered >= max(5, days // 3)
    good_ratio = (cumplido / answered) if answered else 0.0
    poor = answered > 0 and (no_cumplido >= max(3, answered // 2))
    return {**summary, "sufficient": sufficient, "good_ratio": good_ratio, "poor": poor, "cambios": cambios}


def get_abdomen_trend(days: int = 30) -> dict[str, Any] | None:
    rows = get_measurement_series("abdomen_cm", days=days)
    if len(rows) < 2:
        return None
    first = rows[0]["value"]
    last = rows[-1]["value"]
    delta = last - first
    span_days = (datetime.strptime(rows[-1]["fecha"], "%Y-%m-%d") - datetime.strptime(rows[0]["fecha"], "%Y-%m-%d")).days
    return {"first": first, "last": last, "delta_cm": delta, "span_days": span_days, "points": len(rows), "first_date": rows[0]["fecha"], "last_date": rows[-1]["fecha"]}

