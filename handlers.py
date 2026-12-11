import logging
import json
import os
from datetime import datetime, timedelta

import pytz
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

import collage as col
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


# --- HANDLERS DE MENSAJES Y TEXTO ---


@solo_yo
async def guardar_peso_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    texto = update.message.text.strip()
    try:
        peso = float(texto.replace(",", "."))
        if not (30 < peso < 300):
            raise ValueError()

        db.guardar_peso(peso)
        pesos = db.pesos_semana_actual()
        media = sum(pesos) / len(pesos)

        # Obtenemos el día de la semana según el reloj de Madrid
        ahora = datetime.now(TZ_MADRID)
        es_domingo = ahora.weekday() == 6

        # Tendencia de peso (extra, no intrusiva)
        trend = calcular_tendencia_peso()

        if es_domingo:
            fecha_hoy = ahora.strftime("%Y-%m-%d")
            db.guardar_historico(fecha_hoy, media)

            msg = (
                f"✅ *{peso} kg* guardado.\n\n"
                f"🏁 *¡CIERRE DE SEMANA AUTOMÁTICO!*\n"
                f"📊 Media final guardada: *{media:.2f} kg* ({len(pesos)} días)."
            )
            if trend:
                msg += f"\n\n{trend}"
            msg += "\n\n📸 Ahora envíame las *3 fotos de progreso* seguidas (frente, perfil, espalda) para montar el collage."
            await update.message.reply_text(msg, parse_mode="Markdown")
        else:
            msg = (
                f"✅ *{peso} kg* guardado.\n"
                f"📊 Media provisional de la semana ({len(pesos)} registros): *{media:.2f} kg*"
            )
            if trend:
                msg += f"\n\n{trend}"
            await update.message.reply_text(msg, parse_mode="Markdown")
    except ValueError:
        await update.message.reply_text("❌ Número no válido. Envía solo el peso (ej: `96.2`)", parse_mode="Markdown")
    except diet.DietConfigError as e:
        logger.error(f"Error de configuración de dieta: {e}")
        await update.message.reply_text(
            f"⚠️ Peso guardado, pero la configuración de dieta tiene un error: {e}",
        )


@solo_yo
async def recibir_foto_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    foto_file = await update.message.photo[-1].get_file()
    foto_bytes = await foto_file.download_as_bytearray()

    # Guardamos en disco y comprobamos el estado de la cola
    col.guardar_foto(bytes(foto_bytes))
    num_fotos = col.fotos_recibidas()

    if num_fotos < 3:
        await update.message.reply_text(f"📸 Foto guardada ({num_fotos}/3). Mándame la siguiente.")
    else:
        await update.message.reply_text("⏳ ¡Tercera foto recibida! Procesando tu edit semanal...")
        pesos = db.pesos_semana_actual()

        # Si por casualidad procesas las fotos el lunes por retraso, pasamos un fallback de seguridad
        ruta_edit = col.generar_collage(pesos if pesos else [0.0])

        if ruta_edit and os.path.exists(ruta_edit):
            # Usamos 'with' para cerrar correctamente el descriptor del archivo y evitar fugas en el VPS
            with open(ruta_edit, "rb") as foto_archivo:
                await update.message.reply_photo(
                    photo=foto_archivo,
                    caption="🔥 *¡Tu progreso de la semana está listo!*\nLas fotos temporales han sido eliminadas del VPS.",
                    parse_mode="Markdown",
                )
            col.limpiar_fotos()
        else:
            await update.message.reply_text("❌ Error o faltan fotos temporales para generar el collage.")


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
    historico = db.obtener_historico(12)
    if not historico:
        await update.message.reply_text("El historial está vacío.")
        return

    lineas = []
    for r in reversed(historico):
        # Si la media es 0.0 significa que es una semana fantasma auto-rellenada
        if r["media_peso"] == 0.0:
            lineas.append(f"  • {r['fecha_cierre']}: ❌ *Sin registros*")
        else:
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
        await update.message.reply_text(f"🗑️ Último peso registrado ({eliminado} kg) eliminado.")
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
async def comando_resetfotos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    col.limpiar_fotos()
    await update.message.reply_text("🗑️ Contenedor de fotos temporales vaciado.")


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
        "🗑️ /resetfotos — Limpia la cola de fotos temporales\n"
        "🏓 /ping — Comprueba el sistema de envio de mensajes\n"
        "🔔 /avisos — Activa/desactiva avisos diarios (peso + menú)\n"
        "⚖️ /ajuste — Evalúa tendencia y propone ajuste calórico (si habilitado)\n\n"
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
        if not adj_cfg.get("enabled", False):
            await update.message.reply_text(
                "⚖️ El ajuste dinámico está desactivado (`adjustment.enabled=false`).\n"
                "Para habilitarlo: define `adjustment.min_kcal_limit` explícitamente en diet.json y pon `enabled=true`."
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


# --- NUTRICIÓN / MENÚS ---


def _hoy_iso() -> str:
    try:
        cfg = _effective_diet_config()
        return diet.today_local_iso(cfg)
    except Exception:
        return datetime.now(TZ_MADRID).date().isoformat()


def _effective_diet_config() -> dict:
    """Carga diet.json y aplica objetivos efectivos persistidos (si existen)."""
    cfg = _effective_diet_config()
    override = db.get_setting("diet_targets_override")
    if not override:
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

    proposal = diet.calculate_calorie_adjustment(cfg, trend)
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
            # Persist effective targets (do not overwrite diet.json structure except targets snapshot override)
            _set_effective_targets(new_cfg["targets"], {
                "applied_adjustment_id": adj_id,
                "applied_at": datetime.now(TZ_MADRID).isoformat(),
                "previous_targets": proposal["current"],
            })
            # Also persist adapted recipe quantities into diet.json? safer to persist full config so menu generation uses it.
            diet.save_config(new_cfg)
            # Keep override in sync (not required but harmless)
            _set_effective_targets(new_cfg["targets"], {
                "applied_adjustment_id": adj_id,
                "applied_at": datetime.now(TZ_MADRID).isoformat(),
                "previous_targets": proposal["current"],
            })
            db.update_nutrition_adjustment_status(adj_id, "applied", user_confirmed=True, notes="Aplicado por usuario", applied_at=datetime.now(TZ_MADRID).isoformat())
            await query.edit_message_text(
                "✅ Ajuste aplicado.\n\n"
                f"Nuevos objetivos: {new_cfg['targets']['kcal']:.0f} kcal | P {new_cfg['targets']['protein_g']:.0f} | G {new_cfg['targets']['fat_g']:.0f} | C {new_cfg['targets']['carbs_g']:.0f}\n"
                "Se actualizaron cantidades de carbohidratos en recetas (comidas fijas intactas)."
            )
        except Exception as e:
            logger.exception("Error aplicando ajuste")
            db.update_nutrition_adjustment_status(adj_id, "error", user_confirmed=True, notes=str(e))
            await query.edit_message_text(f"❌ No se pudo aplicar el ajuste: {e}")
        return

    await query.answer("Acción no reconocida", show_alert=True)


# --- TAREAS DE CONTEXTO / CRON ---


async def recordatorio_diario(context: ContextTypes.DEFAULT_TYPE):
    """Recordatorio diario: pregunta de peso + menú del día (si avisos activos)."""
    if not db.get_daily_notifications_enabled():
        logger.info("Recordatorio diario omitido: avisos diarios desactivados.")
        return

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

    # 3) Aviso de fotos los domingos
    if es_domingo:
        await context.bot.send_message(
            chat_id=context.job.chat_id,
            text="📸 *¡Dia de fotos!*, envia las 3 fotos despues del peso para hacer el collage",
            parse_mode="Markdown",
        )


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
