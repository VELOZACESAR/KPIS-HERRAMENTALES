"""Indicadores de aceros a partir de cesar.aceros_consolidado / aceros_rechazos / pedidos_corte / x5_inventario.
Las reglas son las mismas del tablero original de Herramentales; solo cambió de dónde salen los datos.
Fabricados (fecha y matricero) y capacidad vienen del Planificador y de la app de Fabricación (fuentes_planificador)."""
import datetime as dt
import logging
import re
from collections import defaultdict

from . import db
from . import cumplimiento_plan
from . import fuentes_planificador as planificador
from .excel import norm

log = logging.getLogger("tablero.aceros")

PUESTOS = [("01CORTE", "Corte"), ("02CNC", "CNC"), ("03SERIG", "Serigrafía"), ("04SER_VT", "Vitrificado"),
           ("05EMPAL", "Empalme"), ("06CURVAD", "Curvado"), ("07RECORT", "Recorte")]


def _cancelado(v):
    """En Operario del consolidado se escribe "Pedido Cancelado" (también "Cancelado" / "Pieza cancelada"): no es un
    matricero ni producción; en el cumplimiento cierra la fecha comprometida sin contar como cumplido ni incumplido."""
    return "CANCELAD" in norm(v)


def _fuera_de_meta(v):
    t = norm(v)
    return "CIERRE TECNICO" in t or "AVANZADA SIN MOTIVO" in t


def calcular(hoy, R):
    meta_dia = R.entero("meta_aceros_dia", 50)
    meta_turno = R.entero("meta_aceros_turno", 20)
    dias_prom = R.entero("dias_promedio_productividad", 7)
    es_laboral = R.es_laboral

    filas = db.consultar("""SELECT fila, orden, zhal, acero, vehiculo, pieza, corte, material, entrega_produccion,
                                   puesto_trabajo, fecha_fabricacion, operario
                            FROM cesar.aceros_consolidado ORDER BY fila""")
    reglas_pts = planificador.reglas_puntos()
    sobrantes, fab_info = _unir_fabricacion(filas, hoy)
    fab_events, fila_pend, compromisos, comp_detalle = [], [], [], []
    # fechas de fabricación en el futuro (ej. 19/12 digitado en vez de 19/11): no cuentan en ningún día, se avisan
    fechas_raras = defaultdict(list)
    fila_nmi = 0
    # Fila por fecha de compromiso y material (como la tabla dinámica del reporte de Full Kit); material vacío = "(en blanco)"
    fila_tabla = defaultdict(lambda: defaultdict(int))
    por_orden = defaultdict(list)
    for r in filas:
        mat = R.material(r["material"])
        corte = r["corte"] or ""
        nmi = "NMI" in corte.upper()
        entrega, fab = r["entrega_produccion"], r["fecha_fabricacion"]
        if fab and not (dt.date(2020, 1, 1) <= fab <= hoy):
            if fab > hoy:
                fechas_raras[(fab, (r["operario"] or "").strip() or "Sin operario")].append(r["fila"])
            fab = None
        tipo_op, nombre_op = R.operario(r["operario"])
        cancelado = _cancelado(r["operario"])
        eq = R.factor(mat, r["pieza"])
        puesto = (r["puesto_trabajo"] or "").strip()

        if r["operario"] is None:
            if nmi:
                fila_nmi += 1
            else:
                fila_pend.append((entrega, mat))
                fila_tabla[entrega][mat if (r["material"] or "").strip() else "(en blanco)"] += 1
        if entrega and not nmi and (tipo_op != "excluido" or cancelado) and not _fuera_de_meta(r["operario"]):
            if cancelado:
                compromisos.append((entrega, mat, False, False, None, True))
                continue
            hecho = fab is not None and fab <= entrega
            compromisos.append((entrega, mat, hecho, fab is not None and fab > entrega, fab, False))   # tarde = fabricado después
            if hoy - dt.timedelta(days=10) <= entrega < hoy:
                comp_detalle.append({"entrega": entrega, "hecho": hecho, "mat": mat, "orden": r["orden"], "acero": r["acero"],
                                     "vehiculo": r["vehiculo"], "fab": fab.isoformat() if fab else None, "puesto": puesto})
        if fab and tipo_op != "excluido" and not nmi and not cancelado:
            fab_events.append({"fecha": fab, "mat": mat, "eq": eq, "op": None if r.get("_sin_persona") else nombre_op,
                               "rechazo": "RECHAZ" in corte.upper(),
                               "pts": planificador.puntos(r["acero"], r["material"], r["pieza"], reglas_pts)})
        if not nmi:
            por_orden[r["orden"]].append({"entrega": entrega, "fab": fab, "op": r["operario"], "puesto": puesto, "mat": mat,
                                          "corte": corte, "zhal": r["zhal"], "acero": r["acero"], "vehiculo": r["vehiculo"]})

    # registrados en la app de Fabricación que no tienen fila en el consolidado: también son producción
    for a in sobrantes:
        if a["fecha"] <= hoy:
            mat = R.material(a["material"])
            fab_events.append({"fecha": a["fecha"], "mat": mat, "eq": R.factor(mat, None), "op": a["persona"], "rechazo": False,
                               "pts": planificador.puntos(a["acero"], a["material"], None, reglas_pts)})

    # Capacidad del Planificador (en puntos): desde su primer día con jornadas manda y deja de ser manual. Lo fabricado
    # se compara contra ella en puntos (cmp); los días anteriores siguen en aceros contra la capacidad que se escribía.
    cap_plan = planificador.capacidad()
    cap_desde = min(cap_plan) if cap_plan else None
    cmp_de = lambda ev, d: round(sum(e["pts"] for e in ev), 1) if cap_desde and d >= cap_desde else len(ev)

    prod_por_dia = defaultdict(list)
    for e in fab_events:
        prod_por_dia[e["fecha"]].append(e)
    ayer = hoy - dt.timedelta(days=1)
    while not es_laboral(ayer) and not prod_por_dia.get(ayer):
        ayer -= dt.timedelta(days=1)

    def segs(eventos):
        s = defaultdict(int)
        for e in eventos:
            s[e["mat"]] += 1
        return dict(s)

    def segs_cmp(eventos):
        """Por material, en la unidad de la capacidad: puntos los días del Planificador, aceros antes (lo de las barras)."""
        s = defaultdict(float)
        for e in eventos:
            s[e["mat"]] += e["pts"] if cap_desde and e["fecha"] >= cap_desde else 1
        return {k: round(v, 1) for k, v in s.items()}

    lunes_ayer = ayer - dt.timedelta(days=ayer.weekday())
    # Las series llegan hasta HOY (día en curso, "hoy": True) para ver lo que se lleva fabricado; los % y el promedio
    # de productividad se siguen calculando con días completos (hasta el día de referencia).
    lunes_hoy = hoy - dt.timedelta(days=hoy.weekday())
    inicio = min(dt.date(ayer.year, 1, 1), lunes_hoy - dt.timedelta(weeks=11))
    diaria, d = [], inicio
    while d <= hoy:
        ev = prod_por_dia.get(d, [])
        diaria.append({"fecha": d.isoformat(), "segs": segs(ev), "total": len(ev), "hoy": d == hoy,
                       "eq": round(sum(e["eq"] for e in ev), 1), "lab": es_laboral(d),
                       "pts": round(sum(e["pts"] for e in ev), 1), "cmp": cmp_de(ev, d), "segs_cmp": segs_cmp(ev),
                       "nota": "Festivo" if d in R.festivos else ("Domingo" if d.weekday() == 6 else "")})
        d += dt.timedelta(days=1)

    def dias_lab(ini, fin):
        n, d = 0, ini
        while d <= min(fin, ayer):
            n += es_laboral(d)
            d += dt.timedelta(days=1)
        return n

    def comparable(ev):
        """Lo fabricado de un periodo en la unidad de su capacidad: puntos los días del Planificador, aceros antes."""
        por_dia = defaultdict(list)
        for e in ev:
            por_dia[e["fecha"]].append(e)
        return round(sum(cmp_de(x, d) for d, x in por_dia.items()), 1)

    def periodo(ev, ini, fin):
        de_hoy = [e for e in ev if e["fecha"] == hoy]
        return {"segs": segs(ev), "total": len(ev), "eq": round(sum(e["eq"] for e in ev), 1),
                "pts": round(sum(e["pts"] for e in ev), 1), "cmp": comparable(ev), "segs_cmp": segs_cmp(ev),
                "meta": dias_lab(ini, fin) * meta_dia, "dias_lab": dias_lab(ini, fin),
                "hoy_total": len(de_hoy), "hoy_cmp": comparable(de_hoy), "en_curso": fin >= hoy or fin > ayer}

    semanal = []
    for k in range(11, -1, -1):
        ini = lunes_hoy - dt.timedelta(weeks=k)
        fin = ini + dt.timedelta(days=6)
        ev = [e for e in fab_events if ini <= e["fecha"] <= min(fin, hoy)]
        semanal.append({"etiqueta": f"Sem {ini.isocalendar()[1]}", "desde": ini.isoformat(), "hasta": fin.isoformat(),
                        **periodo(ev, ini, fin),
                        "dias_lab_total": sum(es_laboral(ini + dt.timedelta(days=j)) for j in range(7))})
    mensual = []
    for mes in range(1, hoy.month + 1):
        ini = dt.date(hoy.year, mes, 1)
        fin = dt.date(hoy.year + (mes == 12), mes % 12 + 1, 1) - dt.timedelta(days=1)
        ev = [e for e in fab_events if ini <= e["fecha"] <= min(fin, hoy)]
        mensual.append({"etiqueta": ini.strftime("%m"), "desde": ini.isoformat(), "hasta": fin.isoformat(),
                        **periodo(ev, ini, fin)})

    comp_dia = defaultdict(lambda: {"total": 0, "hechos": 0, "tarde": 0, "cancelados": 0, "reprogramados": 0,
                                    "segs": defaultdict(int), "segs_tarde": defaultdict(int), "entregas": defaultdict(int)})
    # Cumplimiento con LAS MISMAS reglas del Planificador (pestaña Cumplimiento): cumplido = con rastro en cualquier parte,
    # antes, el día o tarde; cada lote cubre la fila de fecha más cercana; César confirma o reprograma. Así cuadran.
    try:
        plan = cumplimiento_plan.calcular(hoy - dt.timedelta(days=335), hoy + dt.timedelta(days=30), hoy)
        comp_detalle = []
    except Exception:
        log.exception("Cumplimiento con las reglas del Planificador: se usa el cálculo anterior")
        plan = None
    # lo que el Planificador tenía asignado cada día (aceros y puntos): para ver asignado vs. capacidad vs. fabricado
    plan_dia = defaultdict(lambda: {"aceros": 0, "pts": 0.0})
    for x in plan or []:
        plan_dia[x["fecha_plan"]]["aceros"] += 1
        plan_dia[x["fecha_plan"]]["pts"] += planificador.puntos(x["acero"], x["material"], None, reglas_pts)
    for x in plan or []:
        c, mat = comp_dia[x["fecha_plan"]], R.material(x["material"])
        c["total"] += 1
        if x["cumplido"] and x["fuente"] == "EXCEL" and _cancelado(x["operario"]):
            c["cancelados"] += 1   # "Pedido Cancelado": cierra la fecha con su propio color (cuenta como cerrado)
        elif x["estado"] == "TARDE":
            c["tarde"] += 1
            c["segs_tarde"][mat] += 1
        elif x["cumplido"]:
            c["hechos"] += 1
            c["segs"][mat] += 1
        elif x["estado"] == "REPROGRAMADO":
            c["reprogramados"] += 1
        if x["fecha_hecho"]:
            c["entregas"][x["fecha_hecho"].isoformat()] += 1
        if not x["cumplido"] and hoy - dt.timedelta(days=10) <= x["fecha_plan"] < hoy:
            comp_detalle.append({"entrega": x["fecha_plan"], "hecho": False, "mat": mat, "orden": x["orden"],
                                 "acero": x["acero"], "vehiculo": x["vehiculo"], "fab": None, "puesto": x["puesto"] or "",
                                 "estado": "Reprogramado" if x["estado"] == "REPROGRAMADO" else "Sin rastro"})
    for d, mat, hecho, tarde, fab, cancel in ([] if plan is not None else compromisos):
        c = comp_dia[d]
        c["total"] += 1
        if cancel:           # pedido cancelado: cierra la barra con su propio color, no es cumplido ni incumplido
            c["cancelados"] += 1
        elif hecho:
            c["hechos"] += 1
            c["segs"][mat] += 1
        elif tarde:          # se fabricó, pero después de la fecha comprometida (cierra la barra con su material)
            c["tarde"] += 1
            c["segs_tarde"][mat] += 1
        if fab:              # en qué fecha se entregó realmente lo comprometido para este día
            c["entregas"][fab.isoformat()] += 1
    # Solo hasta 30 días adelante: hay fechas de relleno muy lejanas (ej. 31-dic-2028) que no son compromisos reales.
    cumplimiento, d = [], hoy - dt.timedelta(days=335)
    while d <= hoy + dt.timedelta(days=30):
        c = comp_dia.get(d)
        if (c and c["total"]) or (d <= ayer and es_laboral(d)):
            cumplimiento.append({"fecha": d.isoformat(), "comprometidos": c["total"] if c else 0,
                                 "hechos": c["hechos"] if c else 0, "tarde": c["tarde"] if c else 0,
                                 "cancelados": c["cancelados"] if c else 0, "reprogramados": c["reprogramados"] if c else 0,
                                 "segs": dict(c["segs"]) if c else {}, "segs_tarde": dict(c["segs_tarde"]) if c else {},
                                 "entregas": dict(c["entregas"]) if c else {},
                                 "futuro": d > ayer})
        d += dt.timedelta(days=1)

    # Fila en fabricación = lo que el Planificador tiene asignado con fecha (ITEM ASIGNADO; SIN_CUPO = sin fecha), lo mismo
    # que César ve en "Asignar fechas". Desde el Día D el consolidado ya no marca lo hecho y la fila salía inflada (vencidos
    # que ya tenían rastro en Fabricación, y el 31-dic-2028 de relleno). Si no se puede leer, queda la del consolidado.
    fila_pts, fila_origen = defaultdict(float), "consolidado"
    try:
        items = planificador.plan_asignado()
    except Exception:
        log.exception("No se pudo leer el plan del Planificador: la fila sale del consolidado")
        items = None
    if items is not None:
        fila_origen = "planificador"
        fila_pend, fila_tabla = [], defaultdict(lambda: defaultdict(int))
        for it in items:
            d = it["FechaAsignada"] if it["Estado"] == "ASIGNADO" else None
            mat = R.material(it["Material"])
            fila_pend.append((d, mat))
            fila_tabla[d][mat if (it["Material"] or "").strip() else "(en blanco)"] += 1
            fila_pts[d] += float(it["Puntos"]) if it["Puntos"] is not None else \
                planificador.puntos(it["Acero"], it["Material"], it["CodTipoPieza"], reglas_pts)

    fila_buckets = [{"etiqueta": "Vencidos", "clave": "vencidos", "segs": defaultdict(int), "total": 0}]
    for k in range(7):
        d = hoy + dt.timedelta(days=k)
        fila_buckets.append({"etiqueta": d.isoformat(), "clave": d.isoformat(), "segs": defaultdict(int), "total": 0})
    fila_buckets.append({"etiqueta": "Después", "clave": "despues", "segs": defaultdict(int), "total": 0})
    sin_fecha = {"etiqueta": "Sin fecha", "clave": "sinfecha", "segs": defaultdict(int), "total": 0}
    for d, mat in fila_pend:
        b = sin_fecha if d is None else fila_buckets[min(0 if d < hoy else (d - hoy).days + 1, len(fila_buckets) - 1)]
        b["segs"][mat] += 1
        b["total"] += 1
    if sin_fecha["total"]:
        fila_buckets.append(sin_fecha)
    for b in fila_buckets:
        b["segs"] = dict(b["segs"])
    dias_fila = len({d for d, _ in fila_pend if d and d >= hoy})
    fila_por_fecha = [{"fecha": d.isoformat() if d else None, "segs": dict(s), "total": sum(s.values()),
                       "pts": round(fila_pts[d], 1) if fila_origen == "planificador" else None,
                       "cap": (cap_plan.get(d) or {}).get("puntos") if d else None}
                      for d, s in sorted(fila_tabla.items(), key=lambda x: (x[0] is None, x[0] or dt.date.max))]

    dias_con_prod = sorted((d for d in prod_por_dia if d <= ayer), reverse=True)[:dias_prom]
    prom = sum(len(prod_por_dia[d]) for d in dias_con_prod) / len(dias_con_prod) if dias_con_prod else 0
    prom_cmp = sum(cmp_de(prod_por_dia[d], d) for d in dias_con_prod) / len(dias_con_prod) if dias_con_prod else 0

    personas = defaultdict(lambda: {"ayer": 0, "ayer_eq": 0.0, "semana": 0, "dias": set()})
    for e in fab_events:
        if not e["op"]:
            continue
        p = personas[e["op"]]
        if e["fecha"] == ayer:
            p["ayer"] += 1
            p["ayer_eq"] += e["eq"]
        if lunes_ayer <= e["fecha"] <= ayer:
            p["semana"] += 1
            p["dias"].add(e["fecha"])
    personas_out = sorted(
        [{"nombre": n, "ayer": v["ayer"], "ayer_eq": round(v["ayer_eq"], 1), "semana": v["semana"],
          "meta_semana": meta_turno * max(1, len(v["dias"]))}
         for n, v in personas.items() if v["ayer"] or v["semana"]],
        key=lambda x: (-x["ayer"], -x["semana"]))

    cuellos = {c: [] for c, _ in PUESTOS}
    for orden, regs in por_orden.items():
        if any(x["fab"] and norm(x["op"]) for x in regs):
            continue
        x = max(regs, key=lambda x: x["entrega"] or dt.date.min)
        if x["puesto"] in cuellos:
            cuellos[x["puesto"]].append({"orden": orden, "compromiso": x["entrega"].isoformat() if x["entrega"] else None,
                                         "zhal": x["zhal"], "acero": x["acero"], "material": x["mat"],
                                         "corte": x["corte"], "vehiculo": x["vehiculo"]})
    cuellos_out = [{"codigo": c, "puesto": n, "n": len(cuellos[c]),
                    "detalle": sorted(cuellos[c], key=lambda x: x["compromiso"] or "9")} for c, n in PUESTOS]

    rechazos = [r for r in db.consultar("SELECT orden, zhal, acero, vehiculo, plano, fecha FROM cesar.aceros_rechazos "
                                        "WHERE fecha IS NOT NULL ORDER BY fila") ]
    rech_sem = []
    for k in range(11, -1, -1):
        ini = lunes_ayer - dt.timedelta(weeks=k)
        rech_sem.append({"etiqueta": f"Sem {ini.isocalendar()[1]}", "desde": ini.isoformat(),
                         "total": sum(1 for x in rechazos if ini <= x["fecha"] <= ini + dt.timedelta(days=6)),
                         "en_curso": ini + dt.timedelta(days=6) > ayer})
    hace30 = ayer - dt.timedelta(days=29)
    rech_30 = [x for x in rechazos if hace30 <= x["fecha"] <= ayer]
    dias_lab_30 = sum(es_laboral(hace30 + dt.timedelta(days=k)) for k in range(30))
    fab_30 = [e for e in fab_events if hace30 <= e["fecha"] <= ayer]

    ev_ayer = prod_por_dia.get(ayer, [])
    por_matricero = defaultdict(lambda: {"n": 0, "eq": 0.0, "pts": 0.0, "segs": defaultdict(int)})
    for e in ev_ayer:
        m = por_matricero[e["op"] or "Sin matricero registrado"]
        m["n"] += 1
        m["eq"] += e["eq"]
        m["pts"] += e["pts"]
        m["segs"][e["mat"]] += 1
    # capacidad de cada persona ese día según el Planificador (puntos); el nombre se cruza normalizado (tildes, mayúsculas)
    cap_personas = {norm(n): v for n, v in (cap_plan.get(ayer) or {}).get("personas", {}).items()}
    matriceros_ayer = [{"nombre": k, "n": v["n"], "eq": round(v["eq"], 1), "pts": round(v["pts"], 1),
                        "segs": dict(v["segs"]), "cap": cap_personas.get(norm(k))} for k, v in por_matricero.items()]
    # quien tenía jornada y no registró nada también sale (en 0): si no, su capacidad no pesaría en el total
    con_registro = {norm(m["nombre"]) for m in matriceros_ayer}
    matriceros_ayer += [{"nombre": n, "n": 0, "eq": 0, "pts": 0, "segs": {}, "cap": v}
                        for n, v in (cap_plan.get(ayer) or {}).get("personas", {}).items() if norm(n) not in con_registro]
    matriceros_ayer.sort(key=lambda x: (x["nombre"] == "Sin matricero registrado", -x["n"]))
    return {
        "fechas_raras": [{"fecha": f.isoformat(), "operario": op, "n": len(fl), "desde": min(fl), "hasta": max(fl)}
                         for (f, op), fl in sorted(fechas_raras.items())],
        "ayer": {
            "fecha": ayer.isoformat(), "fabricados": len(ev_ayer), "eq": round(sum(e["eq"] for e in ev_ayer), 1),
            "segs": segs(ev_ayer), "meta": meta_dia,
            "comprometidos": comp_dia[ayer]["total"], "comprometidos_hechos": comp_dia[ayer]["hechos"],
            "comprometidos_segs": dict(comp_dia[ayer]["segs"]), "comprometidos_tarde": comp_dia[ayer]["tarde"],
            "comprometidos_segs_tarde": dict(comp_dia[ayer]["segs_tarde"]),
            "comprometidos_cancelados": comp_dia[ayer]["cancelados"],
            "comprometidos_reprogramados": comp_dia[ayer]["reprogramados"],
            "reglas_cumplimiento": "planificador",
            "no_cumplidos": sorted(({k: v for k, v in c.items() if k not in ("entrega", "hecho")}
                                    for c in comp_detalle if c["entrega"] == ayer and not c["hecho"]),
                                   key=lambda x: (x["fab"] is None, x["fab"] or "", str(x["orden"]))),
            "matriceros": matriceros_ayer,
            "rechazos": sum(1 for x in rechazos if x["fecha"] == ayer),
            "rechazos_prom": round(len(rech_30) / max(1, dias_lab_30), 1),
            "personas_meta": sum(1 for p in personas_out if p["ayer"] >= meta_turno),
            "personas": sum(1 for p in personas_out if p["ayer"]),
        },
        "kpis": {
            "fila": len(fila_pend), "dias_fila": dias_fila, "fila_nmi": fila_nmi, "fila_origen": fila_origen,
            "vencidos": fila_buckets[0]["total"],
            "productividad": round(prom, 1), "productividad_cmp": round(prom_cmp, 1), "dias_prom": dias_prom,
            "retenidas": sum(c["n"] for c in cuellos_out),
            "pct_rechazo_30": round(100 * sum(e["rechazo"] for e in fab_30) / len(fab_30), 1) if fab_30 else 0,
            "rechazos_30": len(rech_30),
        },
        "diaria": diaria, "semanal": semanal, "mensual": mensual, "cumplimiento": cumplimiento,
        "fila": fila_buckets, "fila_por_fecha": fila_por_fecha, "personas": personas_out, "meta_turno": meta_turno, "meta_dia_defecto": meta_dia,
        "cuellos": cuellos_out, "rechazos_semanal": rech_sem,
        "rechazos_12s": [dict(x, fecha=x["fecha"].isoformat())
                         for x in sorted(rechazos, key=lambda x: x["fecha"], reverse=True)
                         if x["fecha"] >= lunes_ayer - dt.timedelta(weeks=11)],
        "avisos": [],
        # capacidad del Planificador (puntos) por día; los días anteriores a cap_desde usan la capacidad que se escribía
        "capacidad_plan": {d.isoformat(): v["puntos"] for d, v in sorted(cap_plan.items())},
        "capacidad_personas": {d.isoformat(): v["personas"] for d, v in sorted(cap_plan.items())},
        "capacidad_desde": cap_desde.isoformat() if cap_desde else None,
        "plan_dia": {d.isoformat(): {"aceros": v["aceros"], "pts": round(v["pts"], 1)} for d, v in sorted(plan_dia.items())
                     if cap_desde and d >= cap_desde},
        "fabricacion": fab_info,
        "en_fabricacion": _en_fabricacion(hoy, R),
    }


def _en_fabricacion(hoy, R):
    try:
        filas = planificador.en_fabricacion()
    except Exception:
        log.exception("No se pudo leer lo que está en fabricación")
        return None
    mats = defaultdict(int)
    for r in filas:
        mats[R.material(r["Material"])] += 1
    limite = dt.datetime.combine(hoy - dt.timedelta(days=3), dt.time())
    return {"n": len(filas), "materiales": dict(mats), "viejos": sum(1 for r in filas if r["CreadoEn"] and r["CreadoEn"] < limite)}


def _unir_fabricacion(filas, hoy):
    """Pone en las filas del consolidado lo que registraron los matriceros en la app de Fabricación (fecha y quién),
    que manda desde FABRICACION_DESDE (decisión de Andrés 2026-12-02: es el registro real; la fecha del Excel venía
    prellenada y desde el Día D ya ni se llena). Cruce por OP + ZHAL; si una OP + ZHAL tiene varias filas (rechazos),
    los registros van en orden de fecha a las filas en orden de la hoja que no estaban hechas antes de esa fecha.
    Devuelve (registros sin fila en el consolidado, resumen para el tablero)."""
    try:
        app = planificador.fabricados_app()
    except Exception:
        log.exception("No se pudo leer la app de Fabricación: se usa solo el consolidado")
        return [], {"ok": False}
    desde = planificador.fabricacion_desde()
    por_llave = defaultdict(list)
    for a in app:
        if a["op"] or a["zhal"]:   # sin OP ni ZHAL no se sabe qué acero es (pruebas del arranque)
            por_llave[(a["op"] or "", a["zhal"] or "")].append(a)
    cruzados = 0
    for r in filas:
        lista = por_llave.get((str(r["orden"] or "").strip(), str(r["zhal"] or "").strip()))
        if not lista or _cancelado(r["operario"]):
            continue
        if r["fecha_fabricacion"] and r["operario"] and r["fecha_fabricacion"] < desde:
            continue   # hecha antes de que existiera la app: es otra fabricación de esa OP + ZHAL
        a = lista.pop(0)
        r["fecha_fabricacion"] = a["fecha"]
        r["operario"] = a["persona"] or r["operario"] or "Registrado en Fabricación"
        r["_sin_persona"] = not a["persona"]
        cruzados += 1
    sobrantes = [a for lista in por_llave.values() for a in lista]
    return sobrantes, {"ok": True, "desde": desde.isoformat(), "registros": len(app), "cruzados": cruzados,
                       "sin_fila": len(sobrantes)}


def enviados_a_cortar(hoy):
    """Aceros enviados a cortar (Control de pedidos, hoja Historial Cortes): Prioridad1 + Prioridad2 por fecha."""
    filas = db.consultar("SELECT fecha, material, comentario, marcos FROM cesar.pedidos_corte "
                         "WHERE fecha IS NOT NULL AND marcos IS NOT NULL")
    por_dia = defaultdict(lambda: {"total": 0, "prioridad": defaultdict(int), "material": defaultdict(int)})
    for r in filas:
        m = re.search(r"PRIORIDAD\s*([12])\b", norm(r["comentario"]))
        if not m:
            continue
        d = por_dia[r["fecha"]]
        n = r["marcos"]
        n = int(n) if float(n).is_integer() else n
        d["total"] += n
        d["prioridad"]["Prioridad" + m.group(1)] += n
        d["material"][(r["material"] or "Sin material").strip()] += n

    def resumen(f):
        d = por_dia.get(f)
        return {"fecha": f.isoformat(), "total": d["total"] if d else 0,
                "prioridad": dict(d["prioridad"]) if d else {}, "material": dict(d["material"]) if d else {}}

    anteriores = sorted(f for f in por_dia if f < hoy)
    sc = screens_pedidos(filas_material=db.consultar(
        "SELECT fecha, material, marcos FROM cesar.pedidos_corte WHERE fecha IS NOT NULL"), hoy=hoy)
    lunes = hoy - dt.timedelta(days=hoy.weekday())
    semanas = []
    for k in range(11, -1, -1):
        ini = lunes - dt.timedelta(weeks=k)
        dias = [por_dia.get(ini + dt.timedelta(days=j)) for j in range(7)]
        semanas.append({"etiqueta": f"Sem {ini.isocalendar()[1]}", "desde": ini.isoformat(),
                        "p1": sum(x["prioridad"].get("Prioridad1", 0) for x in dias if x),
                        "p2": sum(x["prioridad"].get("Prioridad2", 0) for x in dias if x)})
    return {"hoy": resumen(hoy), "ultimo_anterior": resumen(anteriores[-1]) if anteriores else None, "semanal": semanas,
            "screens": sc}


# Screens solicitados (Control de pedidos, hoja Historial Cortes, columna Material): "Marquillas" son trazabilidades y
# cada una de la cantidad son 11 screens; "Posicionador" son posicionadores y la cantidad se toma tal cual.
SCREENS_MATERIAL = (("trazabilidades", r"MARQUILLA", 11), ("posicionadores", r"POSICIONADOR", 1))


def screens_pedidos(filas_material, hoy):
    por_dia = defaultdict(lambda: {k: 0 for k, _, _ in SCREENS_MATERIAL})
    for r in filas_material:
        mat = norm(r["material"])
        for clave, patron, factor in SCREENS_MATERIAL:
            if re.search(patron, mat):
                n = (r["marcos"] or 0) * factor
                por_dia[r["fecha"]][clave] += int(n) if float(n).is_integer() else n
                break

    def resumen(f):
        d = dict(por_dia.get(f) or {k: 0 for k, _, _ in SCREENS_MATERIAL})
        return {"fecha": f.isoformat(), **d, "total": sum(d.values())}

    anteriores = sorted(f for f in por_dia if f < hoy and sum(por_dia[f].values()))
    return {"hoy": resumen(hoy), "ultimo_anterior": resumen(anteriores[-1]) if anteriores else None}


# En el Excel, los aceros laterales de parabrisas se cuentan por pareja (cada uno contado = izquierdo + derecho).
# El 10-dic se mostraban al doble, pero la tabla debe decir lo mismo que el Excel (pedido 17-dic): se muestran tal cual
# y en la página sus sets = lo contado (una pareja = un set).
def factor_x5(pieza):
    return 1


def inventario_x5():
    filas = db.consultar("SELECT pieza, matriceria, calidad FROM cesar.x5_inventario ORDER BY fila")
    if not filas:
        return None
    # foto por pieza (la primera del día = inventario con que se cerró el día anterior): para sacar lo hecho por día
    por_pieza = db.consultar("""SELECT fecha, pieza, matriceria, calidad FROM cesar.x5_inventario_diario
                                WHERE fecha >= ? ORDER BY fecha, pieza""", dt.date.today() - dt.timedelta(days=400))
    hist = {}
    desde_hist = dt.date.today() - dt.timedelta(days=90)
    for r in por_pieza:
        if r["fecha"] >= desde_hist:
            h = hist.setdefault(r["fecha"], [0, 0])
            h[0] += (r["matriceria"] or 0) * factor_x5(r["pieza"])
            h[1] += (r["calidad"] or 0) * factor_x5(r["pieza"])
    return {"filas": [{"pieza": r["pieza"], "matriceria": (r["matriceria"] or 0) * factor_x5(r["pieza"]),
                       "calidad": (r["calidad"] or 0) * factor_x5(r["pieza"])} for r in filas],
            "historial": [{"fecha": f.isoformat(), "matriceria": m, "calidad": c} for f, (m, c) in sorted(hist.items())],
            "fotos_pieza": [[r["fecha"].isoformat(), r["pieza"], (r["matriceria"] or 0) * factor_x5(r["pieza"]),
                             (r["calidad"] or 0) * factor_x5(r["pieza"])] for r in por_pieza]}
