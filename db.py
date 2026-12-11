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
    """Crea las tablas si no existen y aplica migraciones ligeras."""
    with get_conn() as conn:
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
        """)

        # Migraciones suaves para BDs existentes
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(daily_menus)").fetchall()}
        # (por ahora no hay migraciones adicionales; la tabla es nueva)
        _ = cols
    logger.info("Base de datos inicializada correctamente.")


# --- CAPA DE PESOS DIARIOS ---

def guardar_peso(peso: float):
    # Cogemos la hora exacta actual en Madrid
    ahora = datetime.now(TZ_MADRID)
    fecha_hoy = ahora.strftime("%Y-%m-%d")
    anio_actual, semana_actual, _ = ahora.isocalendar()
    creado_en = ahora.strftime("%Y-%m-%d %H:%M:%S")

    # 1. Procesar cierres antiguos y rellenar huecos vacíos
    cerrar_semanas_pendientes(anio_actual, semana_actual)

    # 2. Guardar el peso en la semana actual
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO pesos (fecha, semana, anio, peso, creado_en) VALUES (?, ?, ?, ?, ?)",
            (fecha_hoy, semana_actual, anio_actual, peso, creado_en)
        )
    logger.info(f"Peso guardado: {peso} kg — Semana {semana_actual} ({creado_en} Madrid)")


def cerrar_semanas_pendientes(anio_actual: int, semana_actual: int):
    """Bucle que recorre el calendario y cierra de forma limpia el pasado pendiente."""
    with get_conn() as conn:
        primer_registro = conn.execute("""
            SELECT anio, semana FROM pesos
            ORDER BY anio ASC, semana ASC LIMIT 1
        """).fetchone()

        ultimo_historico = conn.execute("""
            SELECT fecha_cierre FROM historico
            ORDER BY id DESC LIMIT 1
        """).fetchone()

    if not primer_registro and not ultimo_historico:
        return

    if ultimo_historico:
        fecha_u = datetime.strptime(ultimo_historico["fecha_cierre"], "%Y-%m-%d")
        fecha_inicio = fecha_u + timedelta(days=7)
        anio_p, semana_p, _ = fecha_inicio.isocalendar()
    else:
        anio_p = primer_registro["anio"]
        semana_p = primer_registro["semana"]

    while anio_p < anio_actual or (anio_p == anio_actual and semana_p < semana_actual):
        pesos_antiguos = pesos_por_semana(semana_p, anio_p)
        fecha_cierre_estimada = datetime.fromisocalendar(anio_p, semana_p, 7).strftime("%Y-%m-%d")

        if pesos_antiguos:
            media = sum(pesos_antiguos) / len(pesos_antiguos)
            guardar_historico_automatico(fecha_cierre_estimada, media)
            with get_conn() as conn:
                conn.execute("DELETE FROM pesos WHERE semana = ? AND anio = ?", (semana_p, anio_p))
            logger.info(f"Archivada semana vieja automáticamente: Semana {semana_p}-{anio_p} -> Media: {media:.2f} kg")
        else:
            guardar_historico_automatico(fecha_cierre_estimada, 0.0)
            logger.info(f"Rellenado hueco vacío: Semana {semana_p}-{anio_p} -> Registrado con 0.0 kg")

        fecha_siguiente = datetime.fromisocalendar(anio_p, semana_p, 7) + timedelta(days=7)
        anio_p, semana_p, _ = fecha_siguiente.isocalendar()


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
    """Inserta registros en el histórico controlando duplicados y manteniendo el límite de 52 filas."""
    with get_conn() as conn:
        # Evitamos re-procesar si ya existe el cierre exacto para ese domingo
        existe = conn.execute("SELECT 1 FROM historico WHERE fecha_cierre = ?", (fecha_cierre,)).fetchone()
        if not existe:
            conn.execute(
                "INSERT INTO historico (fecha_cierre, media_peso) VALUES (?, ?)",
                (fecha_cierre, round(media, 2))
            )
            # Mantenemos limpia la base de datos limitándola a un año de histórico (52 semanas)
            conn.execute("""
                DELETE FROM historico WHERE id NOT IN (
                    SELECT id FROM historico ORDER BY id DESC LIMIT 52
                )
            """)
    logger.info(f"Histórico guardado: {media:.2f} kg — {fecha_cierre}")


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

