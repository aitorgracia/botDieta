import logging
import json
import os
from datetime import datetime, timedelta

import pytz
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes, ConversationHandler

import db
import diet
from copy import deepcopy

logger = logging.getLogger(__name__)

# Configuraciones globales
ALLOWED_USER_ID = int(os.getenv("ALLOWED_USER_ID", "0"))
TZ_MADRID = pytz.timezone("Europe/Madrid")

# --- DECORADOR DE SEGURIDAD ---


def solo_yo(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        user_id = user.id if user else None
        if ALLOWED_USER_ID and user_id != ALLOWED_USER_ID:
            logger.warning(f"Acceso denegado a user_id={user_id}")
            if update.message:
                await update.message.reply_text("⛔ No tienes permiso para usar este bot.")
            elif update.callback_query:
                await update.callback_query.answer("⛔ No tienes permiso.", show_alert=True)
            return
        return await func(update, context)

    return wrapper


def _menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Cambiar comida", callback_data="menu:cambiar_comida"),
                InlineKeyboardButton("Cambiar cena", callback_data="menu:cambiar_cena"),
            ],
            [
                InlineKeyboardButton("Cambiar ambas", callback_data="menu:cambiar_ambas"),
                InlineKeyboardButton("Confirmar menú", callback_data="menu:confirmar"),
            ],
            [InlineKeyboardButton("Ver comidas fijas", callback_data="menu:ver_fijas")],
        ]
    )


def _load_cfg_safe():
    return diet.load_config()


def _selection_from_saved(cfg: dict, menu_row: dict) -> diet.MenuSelection:
    lunch = diet.build_recipe(cfg, menu_row["lunch_snapshot"])
    dinner = diet.build_recipe(cfg, menu_row["dinner_snapshot"])
    fixed = diet.fixed_meals_total(cfg)
    totals = menu_row.get("totals") or {}
    targets = menu_row.get("targets") or {k: float(cfg["targets"][k]) for k in ("kcal", "protein_g", "fat_g", "carbs_g")}
    deviations = menu_row.get("deviations") or {}
    total_macros = diet.Macros(
        kcal=float(totals.get("kcal", 0)),
        protein_g=float(totals.get("protein_g", 0)),
        fat_g=float(totals.get("fat_g", 0)),
        carbs_g=float(totals.get("carbs_g", 0)),
    )
    return diet.MenuSelection(
        lunch=lunch,
        dinner=dinner,
        fixed_macros=fixed,
        total_macros=total_macros,
        targets={k: float(v) for k, v in targets.items()},
        score=0.0,
        within_tolerance=bool(menu_row.get("within_tolerance")),
        deviations={k: float(v) for k, v in deviations.items()},
    )


def _menu_status_line(menu_row: dict | None) -> str:
    if not menu_row:
        return ""
    status = menu_row.get("status")
    if status == "confirmed":
        confirmed_at = menu_row.get("confirmed_at") or ""
        return f"\n\n✅ Menú confirmado{f' ({confirmed_at})' if confirmed_at else ''}."
    return "\n\n📝 Menú recomendado (pendiente de confirmar)."


def _format_menu_message(cfg: dict, menu_row: dict) -> str:
    selection = _selection_from_saved(cfg, menu_row)
    text = diet.format_daily_menu(cfg, selection)
    return text + _menu_status_line(menu_row)


def _save_selection(fecha_local: str, cfg: dict, selection: diet.MenuSelection) -> dict:
    return db.guardar_menu_recomendado(
        fecha_local=fecha_local,
        lunch_recipe_id=selection.lunch.id,
        dinner_recipe_id=selection.dinner.id,
        lunch_snapshot=selection.lunch.raw,
        dinner_snapshot=selection.dinner.raw,
        fixed_snapshot={"meals": cfg["fixed_meals"]},
        totals=selection.total_macros.as_dict(),
        targets={k: float(selection.targets[k]) for k in ("kcal", "protein_g", "fat_g", "carbs_g")},
        deviations={k: float(v) for k, v in selection.deviations.items()},
        within_tolerance=selection.within_tolerance,
    )


def _ensure_menu_for_date(fecha_local: str, cfg: dict | None = None) -> tuple[dict, dict]:
    cfg = cfg or _effective_diet_config()
    existing = db.obtener_menu_por_fecha(fecha_local)
    if existing:
        return cfg, existing

    context_menus = db.obtener_menus_para_contexto(fecha_local, dias_atras=45)
    selection = diet.select_menu(cfg, target_date=datetime.fromisoformat(fecha_local).date(), confirmed_menus=context_menus)
    saved = _save_selection(fecha_local, cfg, selection)
    return cfg, saved


def _regenerate_menu(fecha_local: str, keep_lunch: bool, keep_dinner: bool) -> tuple[dict, dict]:
    cfg = _effective_diet_config()
    current = db.obtener_menu_por_fecha(fecha_local)
    context_menus = db.obtener_menus_para_contexto(fecha_local, dias_atras=45)

    keep_lunch_id = current["lunch_recipe_id"] if (current and keep_lunch) else None
    keep_dinner_id = current["dinner_recipe_id"] if (current and keep_dinner) else None

    selection = diet.select_menu(
        cfg,
        target_date=datetime.fromisoformat(fecha_local).date(),
        confirmed_menus=context_menus,
        keep_lunch_id=keep_lunch_id,
        keep_dinner_id=keep_dinner_id,
    )
    saved = _save_selection(fecha_local, cfg, selection)
    return cfg, saved


def _peso_pendiente_key(fecha: str) -> str:
    return f"pending_weight:{fecha}"


def _peso_confirm_keyboard(fecha: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Sí, sustituir", callback_data=f"peso:replace:{fecha}"),
         InlineKeyboardButton("No", callback_data=f"peso:cancel:{fecha}")]
    ])


# --- HANDLERS DE MENSAJES Y TEXTO ---


@solo_yo
async def guardar_peso_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    texto = (update.message.text or "").strip()

    # Si hay flujo de medidas activo, este texto no es un peso.
    if await manejar_flujo_medidas(update, context):
        return

    try:
        peso = float(texto.replace(",", "."))
        if not (30 < peso < 300):
            raise ValueError()

        ahora = datetime.now(TZ_MADRID)
        fecha_hoy = ahora.strftime("%Y-%m-%d")
        anio_actual, semana_actual, _ = ahora.isocalendar()

        result = db.guardar_peso(peso, fecha=fecha_hoy, sustituir=False)
        if result["status"] == "duplicate":
            context.user_data[_peso_pendiente_key(fecha_hoy)] = {"peso": peso, "fecha": fecha_hoy}
            await update.message.reply_text(
                f"Ya hay un peso registrado hoy ({fecha_hoy}): *{result['previous']:.2f} kg*.\n"
                f"¿Quieres sustituirlo por *{peso:.2f} kg*?",
                parse_mode="Markdown",
                reply_markup=_peso_confirm_keyboard(fecha_hoy),
            )
            return

        # Recalcular semana actual (idempotente) tras guardar/sustituir.
        db.recalcular_historico_semana(anio_actual, semana_actual)
        db.cerrar_semanas_pendientes(anio_actual, semana_actual)

        pesos = db.pesos_semana_actual()
        media = sum(pesos) / len(pesos) if pesos else peso
        es_domingo = ahora.weekday() == 6
        trend = calcular_tendencia_peso()

        if es_domingo:
            cierre = db.recalcular_historico_semana(anio_actual, semana_actual)
            media_final = cierre["media_peso"] if cierre else media
            msg = (
                f"✅ *{peso:.2f} kg* guardado.\n\n"
                f"🏁 *Cierre de semana (ISO)*\n"
                f"📊 Media semanal: *{media_final:.2f} kg* ({len(pesos)} días con registro)."
            )
        else:
            msg = (
                f"✅ *{peso:.2f} kg* guardado.\n"
                f"📊 Media provisional de la semana ({len(pesos)} registros): *{media:.2f} kg*"
            )
        if trend:
            msg += f"\n\n{trend}"
        await update.message.reply_text(msg, parse_mode="Markdown")

    except ValueError:
        await update.message.reply_text("❌ Número no válido. Envía solo el peso (ej: `96.2`) o usa /medidas para registrar medidas.", parse_mode="Markdown")
    except diet.DietConfigError as e:
        logger.error(f"Error de configuración de dieta: {e}")
        await update.message.reply_text(
            f"⚠️ Peso guardado, pero la configuración de dieta tiene un error: {e}",
        )


@solo_yo
async def callback_peso(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    await query.answer()
    data = query.data or ""
    if not data.startswith("peso:"):
        return
    _, action, fecha = data.split(":", 2)
    key = _peso_pendiente_key(fecha)
    pending = context.user_data.get(key)
    if action == "cancel":
        context.user_data.pop(key, None)
        await query.edit_message_text("Operación cancelada. Se mantiene el peso original.")
        return
    if action == "replace":
        if not pending:
            await query.edit_message_text("No hay un peso pendiente de confirmar (puede haber caducado). Envía el peso de nuevo.")
            return
        peso = float(pending["peso"])
        result = db.guardar_peso(peso, fecha=fecha, sustituir=True)
        context.user_data.pop(key, None)
        dt = datetime.strptime(fecha, "%Y-%m-%d")
        anio, semana, _ = dt.isocalendar()
        db.recalcular_historico_semana(anio, semana)
        db.cerrar_semanas_pendientes()
        pesos = db.pesos_por_semana(semana, anio)
        media = sum(pesos) / len(pesos) if pesos else peso
        trend = calcular_tendencia_peso()
        msg = (
            f"✅ Peso de {fecha} sustituido: *{result['previous']:.2f} kg* → *{result['new']:.2f} kg*.\n"
            f"📊 Media de la semana ({len(pesos)} registros): *{media:.2f} kg*"
        )
        if trend:
            msg += f"\n\n{trend}"
        await query.edit_message_text(msg, parse_mode="Markdown")
        return


# --- HANDLERS DE COMANDOS (PESO) ---


@solo_yo
async def comando_semana(update: Update, context: ContextTypes.DEFAULT_TYPE):
    pesos = db.pesos_semana_actual()
    if not pesos:
        await update.message.reply_text("No hay registros esta semana.")
        return
    media = sum(pesos) / len(pesos)
    lista = "\n".join([f"  • {p} kg" for p in pesos])
    trend = calcular_tendencia_peso()
    msg = f"📋 *Pesos de esta semana:*\n{lista}\n\n📉 *Media provisional:* {media:.2f} kg"
    if trend:
        msg += f"\n\n{trend}"
    await update.message.reply_text(msg, parse_mode="Markdown")


@solo_yo
async def comando_historico(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Cierre/recalculo idempotente hasta la semana anterior a la actual
    db.cerrar_semanas_pendientes()
    historico = db.obtener_historico(12)
    if not historico:
        await update.message.reply_text("No hay semanas cerradas todavía.")
        return

    lineas = []
    for r in reversed(historico):
        lineas.append(f"  • {r['fecha_cierre']}: *{r['media_peso']} kg*")

    trend = calcular_tendencia_peso()
    msg = "📉 *Histórico (últimas semanas):*\n" + "\n".join(lineas)
    if trend:
        msg += f"\n\n{trend}"
    await update.message.reply_text(msg, parse_mode="Markdown")


@solo_yo
async def comando_borrar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    eliminado = db.borrar_ultimo_peso()
    if eliminado:
        try:
            db.cerrar_semanas_pendientes()
        except Exception:
            pass
        await update.message.reply_text(f"🗑️ Último peso registrado ({eliminado} kg) eliminado. Se ha recalculado el histórico semanal.")
    else:
        await update.message.reply_text("No hay pesos que borrar.")


@solo_yo
async def comando_backup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if os.path.exists(db.DB_FILE):
        # Evitamos fugas de descriptores de archivo cerrando el flujo con 'with'
        with open(db.DB_FILE, "rb") as f_db:
            await update.message.reply_document(document=f_db, filename=db.DB_FILE, caption="💾 Copia de seguridad.")
    else:
        await update.message.reply_text("No se encuentra el archivo de base de datos.")


@solo_yo
async def comando_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🤖 *Comandos disponibles:*\n\n"
        "📝 *Registro diario*\n"
        "  Envía un número (ej: `96.2`) para guardar tu peso del día\n\n"
        "📋 /semana — Ver pesos de la semana en curso\n"
        "🗑️ /borrar — Elimina el último peso registrado\n"
        "📉 /historico — Medias de peso de las últimas 12 semanas\n"
        "💾 /backup — Recibe el archivo dieta.db\n"
        "🏓 /ping — Comprueba el sistema de envio de mensajes\n"
        "🔔 /avisos — Activa/desactiva avisos diarios (peso + menú)\n"
        "⚖️ /ajuste — Evalúa tendencia y propone ajuste calórico (si habilitado)\n"
        "📏 /medidas — Registrar/consultar/editar medidas corporales\n"
        "📈 /progreso — Gráficas de peso y medidas\n"
        "✅ /adherencia — Registrar/consultar adherencia (hoy/ayer/fecha, cumplido|cambios|no, resumen, on|off)\n\n"
        "🥗 *Nutrición*\n"
        "  /dieta — Objetivos y comidas fijas\n"
        "  /menu — Menú del día (comida + cena)\n"
        "  /comer — Comida recomendada de hoy\n"
        "  /cena — Cena recomendada de hoy\n"
        "  /recetas — Consulta el catálogo de recetas\n"
        "  /macros — Totales nutricionales del menú del día\n"
        "  /historial — Historial de menús confirmados\n",
        parse_mode="Markdown",
    )


@solo_yo
async def comando_ping(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await context.bot.send_message(
        chat_id=update.effective_user.id,
        text="🏓 Pong! El bot puede enviarte mensajes.",
    )


@solo_yo
async def comando_avisos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Activa/desactiva avisos diarios (peso + menú)."""
    args = [a.strip().lower() for a in (context.args or []) if a.strip()]
    enabled_now = db.get_daily_notifications_enabled()

    if not args:
        estado = "activados ✅" if enabled_now else "desactivados 🔕"
        await update.message.reply_text(
            f"🔔 Avisos diarios: *{estado}*\n\n"
            "Uso:\n"
            "• `/avisos off` — desactivar recordatorio diario y menú automático\n"
            "• `/avisos on` — volver a activarlos\n",
            parse_mode="Markdown",
        )
        return

    action = args[0]
    if action in {"off", "0", "no", "false", "desactivar", "silenciar"}:
        db.set_daily_notifications_enabled(False)
        await update.message.reply_text("🔕 Avisos diarios desactivados. No enviaré recordatorio de peso ni menú automático hasta que uses `/avisos on`.", parse_mode="Markdown")
        return
    if action in {"on", "1", "si", "sí", "true", "activar"}:
        db.set_daily_notifications_enabled(True)
        await update.message.reply_text("🔔 Avisos diarios activados. Volveré a enviar el recordatorio diario y el menú automático.", parse_mode="Markdown")
        return

    await update.message.reply_text("Uso: `/avisos on` o `/avisos off`", parse_mode="Markdown")


@solo_yo
async def comando_ajuste(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Evalúa tendencia de peso y propone ajuste calórico (si procede)."""
    try:
        cfg = _effective_diet_config()
        adj_cfg = cfg.get("adjustment", {})
        args = [a.strip().lower() for a in (context.args or [])]
        if args and args[0] == "revertir":
            last = db.get_last_nutrition_adjustment(statuses=["applied"])
            if not last:
                await update.message.reply_text("No hay un ajuste aplicado para revertir.")
                return
            old_targets = last.get("old_targets")
            if not old_targets:
                await update.message.reply_text("El ajuste no tiene objetivos anteriores guardados.")
                return
            # revert: restore targets from base+old targets; keep recipes from base diet.json
            base = diet.load_config()
            base["targets"] = {**base.get("targets", {}), **old_targets}
            db.set_setting("diet_effective_config_json", json.dumps(base, ensure_ascii=False))
            _set_effective_targets(base["targets"], {"reverted_adjustment_id": last["id"], "reverted_at": datetime.now(TZ_MADRID).isoformat()})
            db.update_nutrition_adjustment_status(last["id"], "reverted", user_confirmed=True, notes="Revertido por usuario", applied_at=datetime.now(TZ_MADRID).isoformat())
            await update.message.reply_text(
                "✅ Ajuste revertido. Se han restaurado los objetivos anteriores.\n"
                f"Objetivos: {float(base['targets']['kcal']):.0f} kcal | P {float(base['targets']['protein_g']):.0f} | G {float(base['targets']['fat_g']):.0f} | C {float(base['targets']['carbs_g']):.0f}"
            )
            return

        if not adj_cfg.get("enabled", False):
            await update.message.reply_text(
                "⚖️ El ajuste dinámico está desactivado (`adjustment.enabled=false`).\n"
                "Para habilitarlo: define `adjustment.min_kcal_limit` explícitamente en diet.json y pon `enabled=true`.\n"
                "Uso: /ajuste (evaluar) o /ajuste revertir (deshacer último ajuste aplicado)."
            )
            return
        if float(adj_cfg.get("min_kcal_limit", 0)) <= 0:
            await update.message.reply_text("⚠️ Define `adjustment.min_kcal_limit` (>0) en diet.json antes de usar ajustes automáticos.")
            return

        pending = db.get_pending_nutrition_adjustment()
        if pending:
            trend = pending.get("weight_trend", {})
            # reconstruct proposal view
            prop = {"status":"proposed_reduction","reason":pending.get("reason"),"current":pending.get("old_targets"),"proposed":pending.get("new_targets"),"weekly_loss_kg": -float(trend.get("weekly_kg",0.0))}
            await update.message.reply_text(_format_adjustment_proposal(prop, trend), parse_mode="Markdown", reply_markup=_adjustment_keyboard(pending["id"]))
            return

        proposal = _maybe_create_adjustment_proposal(cfg, force=True)
        if proposal:
            trend = proposal.get("weight_trend", {})
            prop = {"status":"proposed_reduction","reason":proposal.get("reason"),"current":proposal.get("old_targets"),"proposed":proposal.get("new_targets"),"weekly_loss_kg": -float(trend.get("weekly_kg",0.0))}
            await update.message.reply_text(_format_adjustment_proposal(prop, trend), parse_mode="Markdown", reply_markup=_adjustment_keyboard(proposal["id"]))
            return

        # no proposal created: explain why
        eval_days = int(adj_cfg.get("evaluation_days", 21))
        min_records = int(adj_cfg.get("min_weight_records", 10))
        desde = (datetime.now(TZ_MADRID).date() - timedelta(days=max(eval_days + 14, eval_days))).isoformat()
        entries = db.get_weight_entries_since(desde)
        trend = diet.weekly_weight_trend(entries, min_days=eval_days, window=7)
        if len(entries) < min_records or not trend:
            await update.message.reply_text(
                "⚖️ Aún no hay datos suficientes para evaluar ajuste.\n"
                f"Registros: {len(entries)}/{min_records}. Se requieren medias móviles 7 días y {eval_days} días de evaluación."
            )
            return
        result = diet.calculate_calorie_adjustment(cfg, trend)
        if not result:
            await update.message.reply_text("No se pudo calcular el ajuste.")
            return
        status = result.get("status")
        if status == "no_change":
            await update.message.reply_text(f"✅ Sin ajuste: {result.get('reason')}")
        elif status == "suggest_increase_review":
            await update.message.reply_text(f"📈 {result.get('reason')} (sin cambio automático).")
        elif status == "blocked":
            await update.message.reply_text(f"⚠️ Ajuste bloqueado: {result.get('reason')}")
        else:
            await update.message.reply_text(f"ℹ️ Estado de ajuste: {status}. {result.get('reason','')}")
    except diet.DietConfigError as e:
        await update.message.reply_text(f"❌ Error en diet.json: {e}")
    except Exception as e:
        logger.exception("Error en /ajuste")
        await update.message.reply_text(f"❌ Error evaluando ajuste: {e}")



# --- MEDIDAS CORPORALES ---

MEASURE_STATE_KEY = "measure_flow"

def _measurement_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Registrar medidas", callback_data="meas:record")],
        [InlineKeyboardButton("Ver último", callback_data="meas:last"), InlineKeyboardButton("Ver histórico", callback_data="meas:history")],
        [InlineKeyboardButton("Editar registro", callback_data="meas:edit"), InlineKeyboardButton("Eliminar registro", callback_data="meas:delete")],
        [InlineKeyboardButton("Configurar medidas", callback_data="meas:config")],
    ])

def _measurement_fields_for_user():
    return db.get_enabled_measurement_fields()

def _parse_measure_value(text: str):
    t = text.strip().lower().replace(",", ".")
    if t in {"saltar", "skip", "-", "x"}:
        return ("skip", None)
    if t in {"cancelar", "/cancelar", "/cancel"}:
        return ("cancel", None)
    try:
        v = float(t)
    except ValueError:
        return ("invalid", None)
    if v <= 0 or v > 400:
        return ("invalid", None)
    return ("ok", round(v, 2))

def _format_measurement_row(row: dict, include_date=True) -> str:
    if not row:
        return "No hay registros de medidas."
    parts = []
    if include_date:
        parts.append(f"*{row['fecha']}*")
    labels = dict(db.MEASUREMENT_FIELDS)
    for k, _ in db.MEASUREMENT_FIELDS:
        val = row.get(k)
        if val is not None:
            parts.append(f"- {labels[k]}: {float(val):.2f} cm")
    if not any(row.get(k) is not None for k,_ in db.MEASUREMENT_FIELDS):
        parts.append("- Sin valores registrados")
    if row.get("notas"):
        parts.append(f"- Notas: {row['notas']}")
    return "\n".join(parts)

async def _start_measure_flow(update: Update, context: ContextTypes.DEFAULT_TYPE, mode: str, fecha: str):
    fields = _measurement_fields_for_user()
    context.user_data[MEASURE_STATE_KEY] = {
        "mode": mode, # new/edit
        "fecha": fecha,
        "fields": fields,
        "index": 0,
        "values": {},
    }
    await _prompt_next_measure(update, context)

async def _prompt_next_measure(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data.get(MEASURE_STATE_KEY)
    if not state:
        return
    fields = state["fields"]
    idx = state["index"]
    msg_target = update.effective_message
    if idx >= len(fields):
        # summary
        fecha = state["fecha"]
        lines = [f"Resumen de medidas para *{fecha}*:", ""]
        labels = dict(db.MEASUREMENT_FIELDS)
        for k, _ in db.MEASUREMENT_FIELDS:
            if k in state["values"]:
                v = state["values"][k]
                lines.append(f"- {labels[k]}: {'(omitido)' if v is None else f'{v:.2f} cm'}")
        lines.append("")
        lines.append("Responde con: *confirmar*, *cancelar* o el nombre de una medida para corregirla (abdomen/cintura/cadera/pecho/brazo/muslo/cuello).")
        await msg_target.reply_text("\n".join(lines), parse_mode="Markdown")
        return
    key, label = fields[idx]
    await msg_target.reply_text(
        f"Medida {idx+1}/{len(fields)}: *{label}* (cm).\n"
        "Envía el valor (ej. `82.5`) o escribe `saltar` para omitir. `cancelar` para salir.",
        parse_mode="Markdown",
    )

@solo_yo
async def comando_medidas(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Menú de medidas corporales."""
    context.user_data.pop(MEASURE_STATE_KEY, None)
    await update.message.reply_text(
        "Medidas corporales\n\nElige una opción:",
        reply_markup=_measurement_keyboard(),
    )

@solo_yo
async def callback_medidas(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    await query.answer()
    data = query.data or ""
    if not data.startswith("meas:"):
        return
    action = data.split(":", 1)[1]

    if action == "record":
        today = _hoy_iso()
        existing = db.get_body_measurement_by_date(today)
        mode = "edit" if existing else "new"
        # prefill with existing values only in edit mode? for simplicity new starts empty
        state = {"mode": mode, "fecha": today, "fields": _measurement_fields_for_user(), "index": 0, "values": {}}
        if existing:
            for k,_ in state["fields"]:
                if existing.get(k) is not None:
                    state["values"][k] = float(existing[k])
        context.user_data[MEASURE_STATE_KEY] = state
        await query.message.reply_text(
            f"{'Editando' if mode=='edit' else 'Registrando'} medidas de *{today}*.\n"
            "Te pediré cada medida una por una. Puedes escribir `saltar`.",
            parse_mode="Markdown",
        )
        await _prompt_next_measure(update, context)
        return

    if action == "last":
        row = db.get_latest_body_measurement()
        if not row:
            await query.message.reply_text("No hay medidas registradas todavía.")
            return
        await query.message.reply_text(_format_measurement_row(row), parse_mode="Markdown")
        return

    if action == "history":
        rows = db.get_body_measurements(limit=10)
        if not rows:
            await query.message.reply_text("No hay medidas registradas todavía.")
            return
        lines = ["*Histórico de medidas (últimos 10)*", ""]
        for r in rows:
            vals = []
            labels = dict(db.MEASUREMENT_FIELDS)
            for k,_ in db.MEASUREMENT_FIELDS:
                if r.get(k) is not None:
                    vals.append(f"{labels[k].split()[0]} {float(r[k]):.1f}")
            lines.append(f"• *{r['fecha']}*: " + (", ".join(vals) if vals else "sin valores"))
        lines.append("\nUsa /medidas para registrar, editar o eliminar.")
        await query.message.reply_text("\n".join(lines), parse_mode="Markdown")
        return

    if action == "edit":
        rows = db.get_body_measurements(limit=8)
        if not rows:
            await query.message.reply_text("No hay registros para editar.")
            return
        kb = [[InlineKeyboardButton(r["fecha"], callback_data=f"meas:editdate:{r['fecha']}")] for r in rows]
        await query.message.reply_text("Selecciona la fecha a editar:", reply_markup=InlineKeyboardMarkup(kb))
        return

    if action.startswith("editdate:"):
        fecha = action.split(":", 1)[1]
        existing = db.get_body_measurement_by_date(fecha)
        if not existing:
            await query.message.reply_text("No encontré ese registro.")
            return
        state = {"mode": "edit", "fecha": fecha, "fields": _measurement_fields_for_user(), "index": 0, "values": {}}
        for k,_ in state["fields"]:
            if existing.get(k) is not None:
                state["values"][k] = float(existing[k])
        context.user_data[MEASURE_STATE_KEY] = state
        await query.message.reply_text(f"Editando medidas de *{fecha}*.", parse_mode="Markdown")
        await _prompt_next_measure(update, context)
        return

    if action == "delete":
        rows = db.get_body_measurements(limit=8)
        if not rows:
            await query.message.reply_text("No hay registros para eliminar.")
            return
        kb = [[InlineKeyboardButton(r["fecha"], callback_data=f"meas:delask:{r['fecha']}")] for r in rows]
        await query.message.reply_text("Selecciona el registro a eliminar:", reply_markup=InlineKeyboardMarkup(kb))
        return

    if action.startswith("delask:"):
        fecha = action.split(":", 1)[1]
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("Sí, eliminar", callback_data=f"meas:delconfirm:{fecha}"),
             InlineKeyboardButton("Cancelar", callback_data="meas:cancel")],
        ])
        await query.message.reply_text(f"¿Eliminar el registro de medidas de *{fecha}*?", parse_mode="Markdown", reply_markup=kb)
        return

    if action.startswith("delconfirm:"):
        fecha = action.split(":", 1)[1]
        ok = db.delete_body_measurement(fecha)
        await query.message.reply_text("Registro eliminado." if ok else "No se encontró ese registro.")
        return

    if action == "config":
        enabled = {k for k,_ in _measurement_fields_for_user()}
        kb = []
        for k,label in db.MEASUREMENT_FIELDS:
            mark = "✅" if k in enabled else "⬜"
            kb.append([InlineKeyboardButton(f"{mark} {label}", callback_data=f"meas:toggle:{k}")])
        kb.append([InlineKeyboardButton("Listo", callback_data="meas:config_done")])
        context.user_data["measure_config_enabled"] = list(enabled)
        await query.message.reply_text("Selecciona qué medidas quieres registrar:", reply_markup=InlineKeyboardMarkup(kb))
        return

    if action.startswith("toggle:"):
        key = action.split(":",1)[1]
        enabled = set(context.user_data.get("measure_config_enabled") or {k for k,_ in _measurement_fields_for_user()})
        if key in enabled:
            if len(enabled) == 1:
                await query.answer("Debe quedar al menos una medida activa.", show_alert=True)
                return
            enabled.remove(key)
        else:
            enabled.add(key)
        context.user_data["measure_config_enabled"] = list(enabled)
        kb = []
        for k,label in db.MEASUREMENT_FIELDS:
            mark = "✅" if k in enabled else "⬜"
            kb.append([InlineKeyboardButton(f"{mark} {label}", callback_data=f"meas:toggle:{k}")])
        kb.append([InlineKeyboardButton("Listo", callback_data="meas:config_done")])
        await query.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup(kb))
        return

    if action == "config_done":
        enabled = context.user_data.get("measure_config_enabled")
        if enabled:
            db.set_enabled_measurement_fields(enabled)
        context.user_data.pop("measure_config_enabled", None)
        await query.message.reply_text("Configuración de medidas guardada.")
        return

    if action == "cancel":
        context.user_data.pop(MEASURE_STATE_KEY, None)
        await query.message.reply_text("Operación cancelada.")
        return

    await query.answer("Acción no reconocida", show_alert=True)

async def manejar_flujo_medidas(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Gestiona mensajes de texto cuando hay un flujo de medidas activo. Devuelve True si consumió el mensaje."""
    state = context.user_data.get(MEASURE_STATE_KEY)
    if not state or not update.message or not update.message.text:
        return False
    text = update.message.text.strip()
    lower = text.lower().strip()

    # confirm/cancel at summary stage
    fields = state["fields"]
    idx = state["index"]
    if lower in {"cancelar", "/cancelar", "/cancel"}:
        context.user_data.pop(MEASURE_STATE_KEY, None)
        await update.message.reply_text("Registro de medidas cancelado.")
        return True

    if idx >= len(fields):
        if lower in {"confirmar", "guardar", "si", "sí"}:
            db.upsert_body_measurement(state["fecha"], state["values"])
            context.user_data.pop(MEASURE_STATE_KEY, None)
            await update.message.reply_text(f"Medidas guardadas para {state['fecha']}.")
            return True
        # correction by field name
        name_map = {
            "abdomen": "abdomen_cm", "cintura": "cintura_cm", "cadera": "cadera_cm",
            "pecho": "pecho_cm", "brazo": "brazo_cm", "muslo": "muslo_cm", "cuello": "cuello_cm",
        }
        for name, key in name_map.items():
            if lower == name or lower.startswith(name + " "):
                # ask for specific correction
                # if value included, apply directly
                parts = lower.split(None, 1)
                if len(parts) == 2:
                    status, val = _parse_measure_value(parts[1])
                    if status == "ok":
                        state["values"][key] = val
                        await update.message.reply_text(f"{name.capitalize()} actualizado a {val:.2f} cm. Escribe *confirmar* o corrige otra medida.", parse_mode="Markdown")
                        return True
                    if status == "skip":
                        state["values"][key] = None
                        await update.message.reply_text(f"{name.capitalize()} omitido. Escribe *confirmar* o corrige otra medida.", parse_mode="Markdown")
                        return True
                state["correction_key"] = key
                await update.message.reply_text(f"Envía nuevo valor para {name} en cm (o `saltar`).")
                return True
        if "correction_key" in state:
            status, val = _parse_measure_value(lower)
            key = state.pop("correction_key")
            if status == "invalid":
                await update.message.reply_text("Valor no válido. Envía un número en cm o `saltar`.")
                return True
            state["values"][key] = val
            await update.message.reply_text("Valor actualizado. Escribe *confirmar*, *cancelar* o otra medida para corregir.", parse_mode="Markdown")
            return True
        await update.message.reply_text("Responde *confirmar*, *cancelar* o el nombre de la medida a corregir (abdomen, cintura, cadera, pecho, brazo, muslo, cuello).", parse_mode="Markdown")
        return True

    # receiving current field
    if "correction_key" in state:
        status, val = _parse_measure_value(lower)
        key = state.pop("correction_key")
        if status == "invalid":
            await update.message.reply_text("Valor no válido. Envía un número en cm o `saltar`.")
            return True
        state["values"][key] = val
        await update.message.reply_text("Valor actualizado.")
        await _prompt_next_measure(update, context)
        return True

    status, val = _parse_measure_value(text)
    if status == "invalid":
        await update.message.reply_text("Valor no válido. Envía un número en cm (ej. 82.5) o `saltar`. Para salir: `cancelar`.")
        return True
    key, _label = fields[idx]
    state["values"][key] = val
    state["index"] += 1
    await _prompt_next_measure(update, context)
    return True

# --- ADHERENCIA ---

def _adherence_keyboard(fecha: str):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("He cumplido el menú", callback_data=f"adh:set:{fecha}:cumplido")],
        [InlineKeyboardButton("He hecho algunos cambios", callback_data=f"adh:set:{fecha}:cambios")],
        [InlineKeyboardButton("No he cumplido el menú", callback_data=f"adh:set:{fecha}:no_cumplido")],
    ])

def _adherence_label(status: str | None) -> str:
    return {
        "cumplido": "Cumplido",
        "cambios": "Algunos cambios",
        "no_cumplido": "No cumplido",
        None: "Sin respuesta",
    }.get(status, str(status))

def _adherence_prompt_enabled() -> bool:
    return db.get_setting("adherence_prompt_enabled", "1") != "0"


def _set_adherence_prompt_enabled(enabled: bool) -> None:
    db.set_setting("adherence_prompt_enabled", "1" if enabled else "0")


@solo_yo
async def comando_adherencia(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Registra o consulta la adherencia diaria."""
    args = [a.strip().lower() for a in (context.args or []) if a.strip()]
    fecha = _hoy_iso()
    status_map = {
        "cumplido": "cumplido",
        "ok": "cumplido",
        "si": "cumplido",
        "sí": "cumplido",
        "cambios": "cambios",
        "parcial": "cambios",
        "no": "no_cumplido",
        "nocumplido": "no_cumplido",
        "no_cumplido": "no_cumplido",
        "fallo": "no_cumplido",
    }

    if args:
        action = args[0]

        if action in {"on", "activar"}:
            _set_adherence_prompt_enabled(True)
            await update.message.reply_text("Pregunta diaria de adherencia activada.")
            return
        if action in {"off", "desactivar"}:
            _set_adherence_prompt_enabled(False)
            await update.message.reply_text("Pregunta diaria de adherencia desactivada.")
            return

        if action in {"resumen", "historial", "semana"}:
            resumen = db.get_adherence_summary(days=7)
            rows = db.get_diet_adherence_since(resumen["desde"])
            lines = [
                "*Adherencia (últimos 7 días)*",
                f"Cumplido: {resumen['counts']['cumplido']} | Cambios: {resumen['counts']['cambios']} | No cumplido: {resumen['counts']['no_cumplido']} | Sin respuesta: {resumen['missing']}",
                "",
            ]
            if rows:
                for r in rows[-14:]:
                    lines.append(f"- {r['fecha']}: {_adherence_label(r['status'])}")
            else:
                lines.append("No hay registros en este periodo.")
            lines.append("")
            lines.append(f"Pregunta diaria automática: {'activada' if _adherence_prompt_enabled() else 'desactivada'}")
            await update.message.reply_text("\n".join(lines), parse_mode="Markdown")
            return

        if action == "ayer":
            fecha = (datetime.now(TZ_MADRID).date() - timedelta(days=1)).isoformat()
            args = args[1:]
        elif len(action) == 10:
            try:
                datetime.strptime(action, "%Y-%m-%d")
                fecha = action
                args = args[1:]
            except ValueError:
                pass

        # allow: /adherencia cumplido  OR /adherencia ayer cumplido OR /adherencia 2026-12-11 cambios
        if args:
            status = status_map.get(args[0])
            if status:
                row = db.upsert_diet_adherence(fecha, status)
                await update.message.reply_text(
                    f"Adherencia guardada para {fecha}: *{_adherence_label(row['status'])}*.",
                    parse_mode="Markdown",
                    reply_markup=_adherence_keyboard(fecha),
                )
                return

        if action in status_map and action not in {"ayer"}:
            row = db.upsert_diet_adherence(fecha, status_map[action])
            await update.message.reply_text(
                f"Adherencia guardada para {fecha}: *{_adherence_label(row['status'])}*.",
                parse_mode="Markdown",
                reply_markup=_adherence_keyboard(fecha),
            )
            return

        if action not in {"ayer"} and len(action) != 10:
            await update.message.reply_text(
                "Uso: /adherencia [ayer|YYYY-MM-DD] [cumplido|cambios|no]\n"
                "También: /adherencia resumen | /adherencia on | /adherencia off"
            )
            return

    current = db.get_diet_adherence(fecha)
    resumen = db.get_adherence_summary(days=7)
    msg = (
        f"Adherencia dieta ({fecha})\n"
        f"Estado actual: *{_adherence_label(current['status'] if current else None)}*\n\n"
        f"Últimos 7 días: cumplido {resumen['counts']['cumplido']}, cambios {resumen['counts']['cambios']}, "
        f"no cumplido {resumen['counts']['no_cumplido']}, sin respuesta {resumen['missing']}.\n"
        f"Pregunta diaria: {'activada' if _adherence_prompt_enabled() else 'desactivada'}\n\n"
        "Puedes usar: /adherencia ayer, /adherencia resumen, /adherencia off"
    )
    await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=_adherence_keyboard(fecha))

@solo_yo
async def callback_adherencia(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    await query.answer()
    data = query.data or ""
    if not data.startswith("adh:"):
        return
    parts = data.split(":")
    # adh:set:YYYY-MM-DD:status
    if len(parts) != 4 or parts[1] != "set":
        await query.answer("Acción no válida", show_alert=True)
        return
    _, _, fecha, status = parts
    try:
        row = db.upsert_diet_adherence(fecha, status)
        await query.edit_message_text(
            f"Adherencia guardada para {fecha}: *{_adherence_label(row['status'])}*.\n"
            "Puedes cambiarla volviendo a pulsar otra opción o usando /adherencia.",
            parse_mode="Markdown",
            reply_markup=_adherence_keyboard(fecha),
        )
    except Exception as e:
        await query.edit_message_text(f"No se pudo guardar la adherencia: {e}")


# --- PROGRESO / GRÁFICAS ---

def _progress_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Peso diario", callback_data="prog:metric:weight_daily"),
         InlineKeyboardButton("Media 7 días", callback_data="prog:metric:weight_ma7")],
        [InlineKeyboardButton("Medias semanales", callback_data="prog:metric:weight_weekly")],
        [InlineKeyboardButton("Medidas corporales", callback_data="prog:metric:measure_menu")],
    ])

def _progress_period_keyboard(metric: str):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("30 días", callback_data=f"prog:period:{metric}:30"),
         InlineKeyboardButton("90 días", callback_data=f"prog:period:{metric}:90")],
        [InlineKeyboardButton("180 días", callback_data=f"prog:period:{metric}:180"),
         InlineKeyboardButton("Histórico completo", callback_data=f"prog:period:{metric}:all")],
        [InlineKeyboardButton("Volver", callback_data="prog:back")],
    ])

def _measurement_metric_keyboard():
    rows = []
    for k,label in db.get_enabled_measurement_fields():
        rows.append([InlineKeyboardButton(label, callback_data=f"prog:metric:m:{k}")])
    rows.append([InlineKeyboardButton("Volver", callback_data="prog:back")])
    return InlineKeyboardMarkup(rows)

def _metric_label(metric: str) -> str:
    if metric == "weight_daily": return "Peso diario"
    if metric == "weight_ma7": return "Media móvil 7 días"
    if metric == "weight_weekly": return "Medias semanales"
    if metric.startswith("m:"):
        key = metric.split(":",1)[1]
        labels = dict(db.MEASUREMENT_FIELDS)
        return labels.get(key, key)
    return metric

def _collect_metric_series(metric: str, period_days: int | None):
    if metric == "weight_daily":
        rows = db.obtener_pesos_diarios_ordenados(limit_days=5000)
        series = [(r["fecha"], float(r["peso"])) for r in rows]
    elif metric == "weight_ma7":
        rows = db.obtener_pesos_diarios_ordenados(limit_days=5000)
        vals = [float(r["peso"]) for r in rows]
        series = []
        for i, r in enumerate(rows):
            window = vals[max(0,i-6):i+1]
            if len(window) == 7:
                series.append((r["fecha"], sum(window)/7.0))
    elif metric == "weight_weekly":
        db.cerrar_semanas_pendientes()
        hist = db.obtener_historico(5000)
        # historico is DESC
        series = [(r["fecha_cierre"], float(r["media_peso"])) for r in reversed(hist)]
    elif metric.startswith("m:"):
        key = metric.split(":",1)[1]
        series = [(r["fecha"], float(r["value"])) for r in db.get_measurement_series(key, days=None)]
    else:
        series = []

    if period_days and series:
        cutoff = (datetime.now(TZ_MADRID).date() - timedelta(days=period_days - 1)).isoformat()
        series = [(d,v) for d,v in series if d >= cutoff]
    return series

def _render_progress_chart(metric: str, period_days: int | None):
    from progress_chart import render_line_chart

    series = _collect_metric_series(metric, period_days)
    if len(series) < 2:
        return None, "No hay datos suficientes para generar la gráfica (mínimo 2 puntos).", series

    vals = [v for _, v in series]
    unit = "kg" if metric.startswith("weight") else "cm"
    title = _metric_label(metric)
    buf = render_line_chart(series, title, unit)
    if not buf:
        return None, "No se pudo generar la gráfica en este entorno.", series

    start = vals[0]; end = vals[-1]; delta = end-start
    pct = (delta/start*100.0) if start else None
    caption = (
        f"{_metric_label(metric)}\n"
        f"Inicial: {start:.2f} {unit} | Último: {end:.2f} {unit}\n"
        f"Variación: {delta:+.2f} {unit}" + (f" ({pct:+.2f}%)" if pct is not None else "")
    )
    return buf, caption, series

@solo_yo
async def comando_progreso(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Progreso\n\nElige qué quieres ver:", reply_markup=_progress_keyboard())

@solo_yo
async def callback_progreso(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    await query.answer()
    data = query.data or ""
    if not data.startswith("prog:"):
        return
    parts = data.split(":")
    if len(parts) == 2 and parts[1] == "back":
        await query.edit_message_text("Progreso\n\nElige qué quieres ver:", reply_markup=_progress_keyboard())
        return
    if len(parts) >= 3 and parts[1] == "metric":
        metric = ":".join(parts[2:])
        if metric == "measure_menu":
            await query.edit_message_text("Elige una medida corporal:", reply_markup=_measurement_metric_keyboard())
            return
        await query.edit_message_text(f"{_metric_label(metric)}\n\nElige periodo:", reply_markup=_progress_period_keyboard(metric))
        return
    if parts[1] == "period":
        period = parts[-1]
        metric = ":".join(parts[2:-1])
        period_days = None if period == "all" else int(period)
        buf, caption, _series = _render_progress_chart(metric, period_days)
        if not buf:
            await query.message.reply_text(caption)
            return
        await query.message.reply_photo(photo=buf, caption=caption)
        return

# --- NUTRICIÓN / MENÚS ---


def _hoy_iso() -> str:
    try:
        cfg = _effective_diet_config()
        return diet.today_local_iso(cfg)
    except Exception:
        return datetime.now(TZ_MADRID).date().isoformat()


def _effective_diet_config() -> dict:
    """Carga config efectiva: diet.json base + override de config/objetivos en DB."""
    cfg = diet.load_config()
    full = db.get_setting("diet_effective_config_json")
    if full:
        try:
            data = json.loads(full)
            if isinstance(data, dict):
                if "targets" in data:
                    cfg["targets"] = data["targets"]
                if "recipes" in data:
                    cfg["recipes"] = data["recipes"]
                cfg["_effective_source"] = "db"
        except Exception as e:
            logger.warning(f"No se pudo aplicar diet_effective_config_json: {e}")

    override = db.get_setting("diet_targets_override")
    if override:
        try:
            data = json.loads(override)
            targets = data.get("targets", data)
            for k in ("kcal", "protein_g", "fat_g", "carbs_g", "steps"):
                if k in targets:
                    cfg["targets"][k] = float(targets[k]) if k != "steps" else int(targets[k])
            cfg["_targets_override_meta"] = data
        except Exception as e:
            logger.warning(f"No se pudo aplicar diet_targets_override: {e}")
    return cfg
    try:
        data = json.loads(override)
        targets = data.get("targets", data)
        for k in ("kcal", "protein_g", "fat_g", "carbs_g", "steps"):
            if k in targets:
                cfg["targets"][k] = float(targets[k]) if k != "steps" else int(targets[k])
        cfg["_targets_override_meta"] = data
    except Exception as e:
        logger.warning(f"No se pudo aplicar diet_targets_override: {e}")
    return cfg


def _set_effective_targets(targets: dict, meta: dict | None = None) -> None:
    payload = {"targets": targets}
    if meta:
        payload.update(meta)
    db.set_setting("diet_targets_override", json.dumps(payload, ensure_ascii=False))


def _adjustment_keyboard(adjustment_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Aceptar ajuste", callback_data=f"adj:accept:{adjustment_id}"),
            InlineKeyboardButton("❌ Rechazar", callback_data=f"adj:reject:{adjustment_id}"),
        ]
    ])


def _format_adjustment_proposal(adj: dict, trend: dict) -> str:
    cur = adj["current"]
    prop = adj["proposed"]
    return (
        "⚖️ *Propuesta de ajuste calórico*\n\n"
        f"Periodo analizado: {trend.get('first_date')} → {trend.get('last_date')} ({trend.get('span_days')} días, {trend.get('entries')} registros)\n"
        f"Peso medio 7d inicial: {float(trend.get('avg_first_7d',0)):.2f} kg\n"
        f"Peso medio 7d final: {float(trend.get('avg_last_7d',0)):.2f} kg\n"
        f"Cambio: {float(trend.get('delta_kg',0)):+.2f} kg ({(-float(trend.get('weekly_kg',0.0))):+.2f} kg/semana de pérdida)\n\n"
        f"*Objetivos actuales:* {float(cur['kcal']):.0f} kcal | P {float(cur['protein_g']):.0f} | G {float(cur['fat_g']):.0f} | C {float(cur['carbs_g']):.0f}\n"
        f"*Objetivos propuestos:* {float(prop['kcal']):.0f} kcal | P {float(prop['protein_g']):.0f} | G {float(prop['fat_g']):.0f} | C {float(prop['carbs_g']):.0f}\n\n"
        f"Motivo: {adj.get('reason')}\n"
        "Cambio: -5% kcal aplicado solo a carbohidratos (proteína y grasa se mantienen). Comidas fijas intactas; se recalculan cantidades de carbohidratos en recetas.\n\n"
        "¿Aplicar este ajuste?"
    )


def _maybe_create_adjustment_proposal(cfg: dict, force: bool = False) -> dict | None:
    """Evalúa y crea propuesta pendiente si procede. Devuelve fila propuesta o None."""
    adj_cfg = cfg.get("adjustment", {})
    if not bool(adj_cfg.get("enabled", False)) and not force:
        return None

    min_limit = float(adj_cfg.get("min_kcal_limit", 0))
    if min_limit <= 0 and not force:
        # Explicit user-defined lower calorie limit required before enabling adjustments.
        return None

    pending = db.get_pending_nutrition_adjustment()
    if pending:
        return pending

    eval_days = int(adj_cfg.get("evaluation_days", 21))
    min_records = int(adj_cfg.get("min_weight_records", 10))
    min_days_since = int(adj_cfg.get("min_days_since_last_adjustment", eval_days))

    # No next adjustment until >= min_days_since after previous applied adjustment.
    last_applied = db.get_last_nutrition_adjustment(statuses=["applied"])
    if last_applied and not force:
        try:
            last_date = datetime.fromisoformat(str(last_applied.get("applied_at") or last_applied["fecha"]).replace("Z", "+00:00")).date()
        except Exception:
            last_date = datetime.fromisoformat(str(last_applied["fecha"])[:10]).date()
        if (datetime.now(TZ_MADRID).date() - last_date).days < min_days_since:
            return None

    # Throttle auto-evaluations: one evaluation/proposal attempt per evaluation window.
    last_any = db.get_last_nutrition_adjustment()
    if last_any and not force:
        try:
            last_any_date = datetime.fromisoformat(str(last_any.get("applied_at") or last_any["fecha"])[:10]).date()
        except Exception:
            last_any_date = None
        if last_any_date and (datetime.now(TZ_MADRID).date() - last_any_date).days < eval_days:
            return None

    desde = (datetime.now(TZ_MADRID).date() - timedelta(days=max(eval_days + 14, eval_days))).isoformat()
    entries = db.get_weight_entries_since(desde)
    if len(entries) < min_records and not force:
        return None

    trend = diet.weekly_weight_trend(entries, min_days=eval_days, window=7)
    if not trend and not force:
        return None
    if not trend:
        trend = {"avg_first_7d": 0, "avg_last_7d": 0, "first_date": desde, "last_date": datetime.now(TZ_MADRID).date().isoformat(), "span_days": 0, "delta_kg": 0, "weekly_kg": 0, "entries": len(entries), "method": "insufficient"}

    adherence = db.get_weekly_adherence_for_adjustment(days=max(eval_days, 21))
    abdomen = db.get_abdomen_trend(days=max(30, eval_days))
    proposal = diet.calculate_calorie_adjustment(cfg, trend, adherence=adherence, abdomen_trend=abdomen)
    if not proposal:
        return None

    status = proposal.get("status")
    old_targets = {k: cfg["targets"].get(k) for k in ("kcal", "protein_g", "fat_g", "carbs_g", "steps")}
    new_targets = proposal.get("proposed", old_targets)

    # Persist actionable reduction as pending proposal (requires user confirmation).
    if status == "proposed_reduction":
        db.add_nutrition_adjustment(
            fecha=datetime.now(TZ_MADRID).date().isoformat(),
            reason=proposal.get("reason", ""),
            old_targets=old_targets,
            new_targets=new_targets,
            weight_trend=trend,
            status="proposed",
            notes=status,
        )
        row = db.get_last_nutrition_adjustment(statuses=["proposed"])
        if row:
            row["proposal"] = proposal
            return row
        return None

    # For manual /ajuste we may want to record evaluation; avoid noisy auto rows.
    if force:
        db.add_nutrition_adjustment(
            fecha=datetime.now(TZ_MADRID).date().isoformat(),
            reason=proposal.get("reason", ""),
            old_targets=old_targets,
            new_targets=new_targets,
            weight_trend=trend,
            status="evaluated",
            notes=status,
        )
    return None


@solo_yo
async def comando_dieta(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        cfg = _effective_diet_config()
        text = diet.format_targets(cfg) + "\n\n" + diet.format_fixed_meals(cfg)
        await update.message.reply_text(text, parse_mode="Markdown")
    except diet.DietConfigError as e:
        await update.message.reply_text(f"❌ Error en diet.json: {e}")


@solo_yo
async def comando_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        fecha = _hoy_iso()
        cfg, menu_row = _ensure_menu_for_date(fecha)
        await update.message.reply_text(
            _format_menu_message(cfg, menu_row),
            parse_mode="Markdown",
            reply_markup=_menu_keyboard(),
        )
    except diet.DietConfigError as e:
        await update.message.reply_text(f"❌ Error en diet.json: {e}")
    except Exception as e:
        logger.exception("Error en /menu")
        await update.message.reply_text(f"❌ No se pudo generar el menú: {e}")


@solo_yo
async def comando_comer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        fecha = _hoy_iso()
        cfg, menu_row = _ensure_menu_for_date(fecha)
        sel = _selection_from_saved(cfg, menu_row)
        await update.message.reply_text(diet.format_recipe_block(cfg, sel.lunch, "Comida"), parse_mode="Markdown")
    except diet.DietConfigError as e:
        await update.message.reply_text(f"❌ Error en diet.json: {e}")


@solo_yo
async def comando_cena(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        fecha = _hoy_iso()
        cfg, menu_row = _ensure_menu_for_date(fecha)
        sel = _selection_from_saved(cfg, menu_row)
        await update.message.reply_text(diet.format_recipe_block(cfg, sel.dinner, "Cena"), parse_mode="Markdown")
    except diet.DietConfigError as e:
        await update.message.reply_text(f"❌ Error en diet.json: {e}")


@solo_yo
async def comando_macros(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        fecha = _hoy_iso()
        cfg, menu_row = _ensure_menu_for_date(fecha)
        sel = _selection_from_saved(cfg, menu_row)
        fixed = diet.fixed_meals_total(cfg)
        text = (
            "**Macros del menú de hoy**\n\n"
            f"Comidas fijas: {diet.format_macros_line(fixed)}\n"
            f"Comida: {diet.format_macros_line(sel.lunch.macros)}\n"
            f"Cena: {diet.format_macros_line(sel.dinner.macros)}\n\n"
            f"{diet.format_totals(sel, cfg)}"
        )
        await update.message.reply_text(text, parse_mode="Markdown")
    except diet.DietConfigError as e:
        await update.message.reply_text(f"❌ Error en diet.json: {e}")


@solo_yo
async def comando_recetas(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        cfg = _effective_diet_config()
        args = [a.strip().lower() for a in (context.args or []) if a.strip()]
        # Optional filter: /recetas comida|cena|all or recipe id/name fragment
        cat = None
        query = None
        for a in args:
            if a in {"comida", "lunch", "comidas"}:
                cat = "lunch"
            elif a in {"cena", "dinner", "cenas"}:
                cat = "dinner"
            else:
                query = a

        recipes = []
        for c in ([cat] if cat else ["lunch", "dinner"]):
            for r in cfg["recipes"][c]:
                recipes.append(r)

        if query:
            recipes = [r for r in recipes if query in r["id"].lower() or query in r["name"].lower()]

        if not recipes:
            await update.message.reply_text("No se encontraron recetas con ese filtro.")
            return

        # If a single recipe matches, show full detail
        if len(recipes) == 1:
            recipe = diet.build_recipe(cfg, recipes[0])
            text = diet.format_recipe_block(cfg, recipe, "Comida" if recipe.category == "lunch" else "Cena")
            text += f"\nID: `{recipe.id}`"
            await update.message.reply_text(text, parse_mode="Markdown")
            return

        lines = ["**Catálogo de recetas**", "Usa `/recetas comida`, `/recetas cena` o `/recetas <texto>` para filtrar.", ""]
        current_cat = None
        for r in recipes:
            if r["category"] != current_cat:
                current_cat = r["category"]
                lines.append("**Comidas**" if current_cat == "lunch" else "**Cenas**")
            recipe = diet.build_recipe(cfg, r)
            lines.append(f"- `{r['id']}`: {r['name']} ({recipe.macros.kcal:.0f} kcal, P {recipe.macros.protein_g:.0f}g)")
        # Telegram message limit safety
        msg = "\n".join(lines)
        if len(msg) > 3800:
            msg = msg[:3800] + "\n\n… (filtra con /recetas para ver más detalle)"
        await update.message.reply_text(msg, parse_mode="Markdown")
    except diet.DietConfigError as e:
        await update.message.reply_text(f"❌ Error en diet.json: {e}")


@solo_yo
async def comando_historial_menus(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # /historial -> menus confirmados (nuevo). Mantiene /historico para pesos.
    rows = db.obtener_historial_menus(limite=14)
    if not rows:
        await update.message.reply_text("No hay menús guardados todavía. Usa /menu para generar el de hoy.")
        return
    lines = ["**Historial de menús (últimos 14 días)**", ""]
    for row in rows:
        status = "✅" if row.get("status") == "confirmed" else "📝"
        lunch = (row.get("lunch_snapshot") or {}).get("name", row.get("lunch_recipe_id"))
        dinner = (row.get("dinner_snapshot") or {}).get("name", row.get("dinner_recipe_id"))
        totals = row.get("totals") or {}
        kcal = totals.get("kcal")
        prot = totals.get("protein_g")
        kcal_txt = f"{float(kcal):.0f} kcal" if kcal is not None else "?"
        prot_txt = f"P {float(prot):.0f}g" if prot is not None else "P ?"
        lines.append(f"{status} *{row['fecha_local']}*: {lunch} / {dinner} ({kcal_txt}, {prot_txt})")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


@solo_yo
async def callback_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    await query.answer()
    data = query.data or ""
    if not data.startswith("menu:"):
        return

    action = data.split(":", 1)[1]
    fecha = _hoy_iso()

    try:
        cfg = _effective_diet_config()
        if action == "ver_fijas":
            await query.message.reply_text(diet.format_fixed_meals(cfg), parse_mode="Markdown")
            return

        if action == "confirmar":
            # Ensure menu exists before confirming
            _cfg, existing = _ensure_menu_for_date(fecha, cfg)
            confirmed = db.confirmar_menu(fecha)
            if not confirmed:
                await query.message.reply_text("No hay menú para confirmar hoy.")
                return
            await query.edit_message_text(_format_menu_message(cfg, confirmed), parse_mode="Markdown", reply_markup=_menu_keyboard())
            await query.answer("Menú confirmado")
            return

        if action == "cambiar_comida":
            cfg, saved = _regenerate_menu(fecha, keep_lunch=False, keep_dinner=True)
        elif action == "cambiar_cena":
            cfg, saved = _regenerate_menu(fecha, keep_lunch=True, keep_dinner=False)
        elif action == "cambiar_ambas":
            cfg, saved = _regenerate_menu(fecha, keep_lunch=False, keep_dinner=False)
        else:
            await query.answer("Acción no reconocida", show_alert=True)
            return

        await query.edit_message_text(_format_menu_message(cfg, saved), parse_mode="Markdown", reply_markup=_menu_keyboard())
    except diet.DietConfigError as e:
        logger.error(f"Error diet.json en callback: {e}")
        await query.message.reply_text(f"❌ Error en diet.json: {e}")
    except Exception as e:
        logger.exception("Error en callback de menú")
        try:
            await query.message.reply_text(f"❌ No se pudo actualizar el menú: {e}")
        except Exception:
            pass


@solo_yo
async def callback_ajuste(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    await query.answer()
    data = query.data or ""
    if not data.startswith("adj:"):
        return
    try:
        _, action, adj_id_str = data.split(":", 2)
        adj_id = int(adj_id_str)
    except Exception:
        await query.answer("Acción inválida", show_alert=True)
        return

    pending = db.get_pending_nutrition_adjustment()
    if not pending or int(pending["id"]) != adj_id:
        await query.edit_message_text("⚠️ Esta propuesta ya no está pendiente.")
        return

    if action == "reject":
        db.update_nutrition_adjustment_status(adj_id, "rejected", user_confirmed=False, notes="Rechazado por usuario", applied_at=datetime.now(TZ_MADRID).isoformat())
        await query.edit_message_text("❌ Ajuste rechazado. Se mantendrán los objetivos actuales.")
        return

    if action == "accept":
        cfg = _effective_diet_config()
        # rebuild proposal from stored row
        trend = pending.get("weight_trend") or {}
        proposal = diet.calculate_calorie_adjustment(cfg, trend)
        if not proposal or proposal.get("status") != "proposed_reduction":
            db.update_nutrition_adjustment_status(adj_id, "blocked", user_confirmed=False, notes=f"No aplicable: {(proposal or {}).get('status')}")
            await query.edit_message_text(f"⚠️ No se pudo aplicar el ajuste: {(proposal or {}).get('reason','estado no aplicable')}")
            return

        # Safety: require explicit min_kcal_limit
        min_limit = float(cfg.get("adjustment", {}).get("min_kcal_limit", 0))
        if min_limit <= 0:
            db.update_nutrition_adjustment_status(adj_id, "blocked", user_confirmed=False, notes="min_kcal_limit no definido")
            await query.edit_message_text("⚠️ Ajuste bloqueado: define `adjustment.min_kcal_limit` en diet.json antes de habilitar/aplicar ajustes.")
            return

        try:
            new_cfg = diet.apply_calorie_adjustment_to_config(cfg, proposal)
            # Persistir config efectiva en DB (no sobrescribir diet.json personal)
            db.set_setting("diet_effective_config_json", json.dumps(new_cfg, ensure_ascii=False))
            _set_effective_targets(new_cfg["targets"], {
                "applied_adjustment_id": adj_id,
                "applied_at": datetime.now(TZ_MADRID).isoformat(),
                "previous_targets": proposal["current"],
            })
            db.update_nutrition_adjustment_status(adj_id, "applied", user_confirmed=True, notes="Aplicado por usuario", applied_at=datetime.now(TZ_MADRID).isoformat())
            await query.edit_message_text(
                "✅ Ajuste aplicado.\n\n"
                f"Nuevos objetivos: {new_cfg['targets']['kcal']:.0f} kcal | P {new_cfg['targets']['protein_g']:.0f} | G {new_cfg['targets']['fat_g']:.0f} | C {new_cfg['targets']['carbs_g']:.0f}\n"
                "Se actualizaron cantidades de carbohidratos en recetas (comidas fijas intactas).\n"
                "La configuración personal diet.json no se ha sobrescrito; el ajuste se guarda en la base de datos."
            )
        except Exception as e:
            logger.exception("Error aplicando ajuste")
            db.update_nutrition_adjustment_status(adj_id, "error", user_confirmed=True, notes=str(e))
            await query.edit_message_text(f"❌ No se pudo aplicar el ajuste: {e}")
        return

    await query.answer("Acción no reconocida", show_alert=True)



def generar_informe_semanal() -> str | None:
    """Genera informe semanal (semana ISO anterior cerrada vs previa)."""
    db.cerrar_semanas_pendientes()
    hist = db.obtener_historico(10)  # DESC
    if len(hist) < 1:
        return None
    actual = dict(hist[0])
    prev = dict(hist[1]) if len(hist) > 1 else None

    # peso actual semana = última semana cerrada
    lines = ["📊 *Informe semanal*", ""]
    if prev:
        delta = float(actual["media_peso"]) - float(prev["media_peso"])
        pct = (delta / float(prev["media_peso"]) * 100.0) if prev["media_peso"] else 0.0
        lines.append(f"Peso medio semana anterior ({prev['fecha_cierre']}): *{float(prev['media_peso']):.2f} kg*")
        lines.append(f"Peso medio semana actual ({actual['fecha_cierre']}): *{float(actual['media_peso']):.2f} kg*")
        lines.append(f"Variación: *{delta:+.2f} kg* ({pct:+.2f}%)")
    else:
        lines.append(f"Peso medio semana ({actual['fecha_cierre']}): *{float(actual['media_peso']):.2f} kg*")
        lines.append("No hay semana previa para comparar.")

    # días con pesaje en la semana informada
    cierre = datetime.strptime(actual["fecha_cierre"], "%Y-%m-%d").date()
    iso = cierre.isocalendar()
    start = datetime.fromisocalendar(iso.year, iso.week, 1).date().isoformat()
    end = datetime.fromisocalendar(iso.year, iso.week, 7).date().isoformat()
    with db.get_conn() as conn:
        n = conn.execute("SELECT COUNT(*) AS c FROM (SELECT fecha FROM pesos WHERE fecha >= ? AND fecha <= ? GROUP BY fecha)", (start, end)).fetchone()["c"]
    lines.append(f"Días con pesaje: *{int(n)}/7*")

    # tendencia
    trend = calcular_tendencia_peso()
    if trend:
        lines.append("")
        lines.append(trend)

    # medidas corporales
    medidas = db.get_body_measurements(limit=2)
    if medidas:
        lines.append("")
        lines.append("*Medidas corporales*")
        latest = medidas[0]
        prev_m = medidas[1] if len(medidas) > 1 else None
        labels = dict(db.MEASUREMENT_FIELDS)
        for k,label in db.MEASUREMENT_FIELDS:
            v = latest.get(k)
            if v is None:
                continue
            line = f"- {label}: {float(v):.2f} cm (último {latest['fecha']})"
            if prev_m and prev_m.get(k) is not None:
                delta_m = float(v) - float(prev_m[k])
                line += f" | Δ {delta_m:+.2f} cm vs {prev_m['fecha']}"
            lines.append(line)
        lines.append("_La variación de perímetros es orientativa; no confirma por sí sola pérdida de grasa._")
    else:
        lines.append("")
        lines.append("*Medidas corporales*: sin registros.")

    # objetivos nutricionales vigentes
    try:
        cfg = _effective_diet_config()
        t = cfg["targets"]
        lines.append("")
        lines.append("*Objetivos nutricionales vigentes*")
        lines.append(f"- {float(t['kcal']):.0f} kcal | P {float(t['protein_g']):.0f} g | G {float(t['fat_g']):.0f} g | C {float(t['carbs_g']):.0f} g")
    except Exception:
        pass

    # adherencia (solo datos reales)
    adh = db.get_adherence_summary(days=7)
    if adh["answered"] > 0:
        lines.append("")
        lines.append("*Adherencia (últimos 7 días, datos registrados)*")
        lines.append(
            f"- Cumplido: {adh['counts']['cumplido']} | Cambios: {adh['counts']['cambios']} | No cumplido: {adh['counts']['no_cumplido']} | Sin respuesta: {adh['missing']}"
        )
        if adh["answered"] < 4:
            lines.append("- Datos insuficientes para conclusiones firmes.")

    return "\n".join(lines)

# --- TAREAS DE CONTEXTO / CRON ---


async def recordatorio_diario(context: ContextTypes.DEFAULT_TYPE):
    """Recordatorio diario: pregunta de peso + menú del día (si avisos activos)."""
    if not db.get_daily_notifications_enabled():
        logger.info("Recordatorio diario omitido: avisos diarios desactivados.")
        return

    # Cierre/recalculo idempotente de semanas pasadas (no depende del pesaje del domingo)
    try:
        db.cerrar_semanas_pendientes()
    except Exception:
        logger.exception("Error cerrando semanas pendientes")

    hoy_date = datetime.now(TZ_MADRID).date()
    hoy = hoy_date.strftime("%Y-%m-%d")
    es_domingo = hoy_date.weekday() == 6

    with db.get_conn() as conn:
        ya_pesado = conn.execute("SELECT 1 FROM pesos WHERE fecha = ?", (hoy,)).fetchone()

    # 1) Pregunta de peso (solo si falta el peso de hoy)
    if not ya_pesado:
        await context.bot.send_message(
            chat_id=context.job.chat_id,
            text="⏰ ¡Recuerda pesarte hoy! Envíame el número cuando puedas.",
        )

    # 2) Menú diario (todos los días, además del recordatorio de peso)
    try:
        cfg = _effective_diet_config()
        fecha = diet.today_local_iso(cfg)
        cfg, menu_row = _ensure_menu_for_date(fecha, cfg)
        text = _format_menu_message(cfg, menu_row)
        await context.bot.send_message(
            chat_id=context.job.chat_id,
            text=text,
            parse_mode="Markdown",
            reply_markup=_menu_keyboard(),
        )
        logger.info(f"Menú diario enviado para {fecha}")

        # 2a) Pregunta diaria de adherencia (configurable)
        try:
            if db.get_setting("adherence_prompt_enabled", "1") != "0":
                ya = db.get_diet_adherence(fecha)
                if not ya:
                    await context.bot.send_message(
                        chat_id=context.job.chat_id,
                        text="¿Has seguido la dieta hoy? (puedes cambiar la respuesta más tarde con /adherencia)",
                        reply_markup=_adherence_keyboard(fecha),
                    )
        except Exception:
            logger.exception("Error enviando pregunta de adherencia")

        # 2b) Evaluación automática de ajuste (si habilitado y toca)
        try:
            proposal = _maybe_create_adjustment_proposal(cfg, force=False)
            if proposal and proposal.get("status") == "proposed":
                trend = proposal.get("weight_trend", {})
                prop = {"status":"proposed_reduction","reason":proposal.get("reason"),"current":proposal.get("old_targets"),"proposed":proposal.get("new_targets"),"weekly_loss_kg": -float(trend.get("weekly_kg",0.0))}
                await context.bot.send_message(
                    chat_id=context.job.chat_id,
                    text=_format_adjustment_proposal(prop, trend),
                    parse_mode="Markdown",
                    reply_markup=_adjustment_keyboard(proposal["id"]),
                )
        except Exception:
            logger.exception("Error evaluando/enviando propuesta de ajuste")
    except diet.DietConfigError as e:
        logger.error(f"No se pudo enviar menú diario: error en diet.json: {e}")
        try:
            await context.bot.send_message(
                chat_id=context.job.chat_id,
                text=f"⚠️ No se pudo enviar el menú diario porque diet.json tiene un error: {e}",
            )
        except Exception:
            pass
    except Exception:
        logger.exception("Error enviando menú diario")

    # 3) Recordatorio semanal de medidas (domingo) si faltan esta semana ISO
    if es_domingo:
        iso = hoy_date.isocalendar()
        week_start = datetime.fromisocalendar(iso.year, iso.week, 1).date().isoformat()
        if not db.has_body_measurement_on_or_after(week_start):
            await context.bot.send_message(
                chat_id=context.job.chat_id,
                text="📏 Recordatorio semanal: registra tus medidas con /medidas cuando puedas.",
            )

    # 4) Informe semanal automático (lunes) con semana anterior cerrada
    if hoy_date.weekday() == 0:
        try:
            report = generar_informe_semanal()
            if report:
                await context.bot.send_message(chat_id=context.job.chat_id, text=report, parse_mode="Markdown")
        except Exception:
            logger.exception("Error enviando informe semanal")



async def enviar_menu_diario(context: ContextTypes.DEFAULT_TYPE):
    """Compatibilidad: envía solo el menú diario si los avisos están activos."""
    if not db.get_daily_notifications_enabled():
        logger.info("Envío de menú omitido: avisos diarios desactivados.")
        return
    try:
        cfg = _effective_diet_config()
        fecha = diet.today_local_iso(cfg)
        cfg, menu_row = _ensure_menu_for_date(fecha, cfg)
        text = _format_menu_message(cfg, menu_row)
        await context.bot.send_message(
            chat_id=context.job.chat_id,
            text=text,
            parse_mode="Markdown",
            reply_markup=_menu_keyboard(),
        )
        logger.info(f"Menú diario enviado para {fecha}")
    except diet.DietConfigError as e:
        logger.error(f"No se pudo enviar menú diario: error en diet.json: {e}")
        try:
            await context.bot.send_message(
                chat_id=context.job.chat_id,
                text=f"⚠️ No se pudo enviar el menú diario porque diet.json tiene un error: {e}",
            )
        except Exception:
            pass
    except Exception:
        logger.exception("Error enviando menú diario")


# --- TENDENCIA DE PESO ---


def calcular_tendencia_peso() -> str | None:
    """Devuelve un texto corto con tendencia de peso, o None si no hay datos suficientes."""
    puntos = db.obtener_pesos_diarios_ordenados(limit_days=60)
    if len(puntos) < 2:
        return None

    # Media móvil 7 días (sobre últimos 7 registros diarios disponibles)
    ultimos_7 = puntos[-7:]
    media_7 = sum(p["peso"] for p in ultimos_7) / len(ultimos_7)

    # Evolución semanal: comparar media 7 días actual vs 7 días anteriores si hay datos
    prev_7 = puntos[-14:-7] if len(puntos) >= 14 else []
    linea = f"📈 *Tendencia peso (7 días)*: {media_7:.2f} kg"
    if prev_7:
        media_prev = sum(p["peso"] for p in prev_7) / len(prev_7)
        delta = media_7 - media_prev
        direccion = "bajando" if delta < -0.05 else ("subiendo" if delta > 0.05 else "estable")
        linea += f" ({direccion}, {delta:+.2f} kg vs semana anterior)"

    # Revisión nutricional tras >=21 días de datos suficientes (al menos 10 registros en 21 días)
    recientes_21 = [p for p in puntos if p["fecha"] >= (datetime.now(TZ_MADRID).date() - timedelta(days=20)).isoformat()]
    if len(recientes_21) >= 10 and len(puntos) >= 21 and prev_7:
        # ritmo semanal estimado con medias de 7 días
        delta_semana = media_7 - (sum(p["peso"] for p in prev_7) / len(prev_7))
        if delta_semana < -0.7:
            linea += "\n⚠️ Ritmo de pérdida alto (>0.7 kg/semana). Revisa adherencia y considera revisar calorías si se mantiene."
        elif delta_semana > -0.2 and delta_semana < 0.2:
            linea += "\nℹ️ Peso estable. Si el objetivo es definición, revisa la adherencia antes de cambiar calorías."
        elif delta_semana > 0.2:
            linea += "\nℹ️ Tendencia al alza. Revisa adherencia/fin de semana; si persiste 2-3 semanas, valora revisar calorías."
        else:
            linea += "\n✅ Ritmo de pérdida dentro del rango orientativo (0.3-0.5 kg/semana aprox.)."
        linea += "\n_No se ajustan calorías automáticamente; usa esta info como revisión._"
    elif len(puntos) >= 7:
        # poca info para revisión fuerte
        pass

    return linea
