"""Cumplimiento de las fechas de compromiso con LAS MISMAS reglas del Planificador de Aceros (app/modulos/cumplimiento.py),
para que el tablero de César y la pestaña Cumplimiento del Planificador digan lo mismo (pedido de Andrés, 2026-12-02).

- Plan = "Entrega produccion" de cada fila del consolidado (solo aceros con ZHAL de ACERO_PREFIJOS, hoy 600).
- Un acero planeado cuenta como CUMPLIDO si tiene rastro en cualquier parte, antes, el día o después:
  la app de Fabricación (FABRICADO / ENTREGADO / RECIBIDO / RECHAZADO), el consolidado (Operario lleno y no "contratista")
  o el inventario (un lote contado de esa OP + ZHAL que no estaba en Fabricación); o si César dijo "sí se hizo".
- Cada lote cubre UNA fila: la de fecha más cercana (si una OP + ZHAL tiene varias filas, un acero viejo no tapa la nueva).
- "No se hizo" (César) = REPROGRAMADO: sigue contando como planeado ese día y no cumplido.
Solo lectura sobre ASIGFEC e INV_FABPRO.
"""
import datetime as dt
from collections import defaultdict

from . import db

LIMITE_REAL = dt.date(2028, 1, 1)   # 31/12/2028 = "sin fecha" en el consolidado; 2029 = error de dedo
HECHOS = ("FABRICADO", "ENTREGADO", "RECIBIDO", "RECHAZADO")
CUMPLIDOS = {"A_TIEMPO", "ADELANTADO", "TARDE", "HECHO_SIN_FECHA", "CONFIRMADO"}


def _real(d):
    return d if d and d < LIMITE_REAL else None


def _dia(v):
    return v.date() if isinstance(v, dt.datetime) else v


def _orden(v):
    try:
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return None


def _prefijos():
    r = db.consultar("SELECT CAST(Valor AS NVARCHAR(200)) AS v FROM ASIGFEC.PARAMETRO WHERE Clave = 'ACERO_PREFIJOS'")
    lista = [x.strip() for x in (r[0]["v"] if r and r[0]["v"] else "600").split(",") if x.strip()]
    return tuple(lista) or ("600",)


def _fabricacion():
    aceros = defaultdict(list)
    for a in db.consultar("""SELECT TRY_CAST(a.Op AS BIGINT) AS Op, a.Zhal, a.Estado, a.FabricadoEn, a.EntregadoEn,
                                    a.RecibidoEn, u.Nombre AS Por
                             FROM INV_FABPRO.ACERO a LEFT JOIN INV_FABPRO.USUARIO u ON u.Id = a.FabricadoPor
                             WHERE TRY_CAST(a.Op AS BIGINT) IS NOT NULL AND a.Zhal IS NOT NULL"""):
        aceros[(int(a["Op"]), str(a["Zhal"]).strip())].append(
            {"estado": a["Estado"], "fab": _dia(a["FabricadoEn"]), "ent": _dia(a["EntregadoEn"]),
             "rec": _dia(a["RecibidoEn"]), "por": a["Por"]})
    conteos = {}
    for c in db.consultar("""SELECT TRY_CAST(COALESCE(a.Op, c.Op) AS BIGINT) AS Op, COALESCE(a.Zhal, c.Zhal) AS Zhal,
                                    COUNT(DISTINCT c.Lote) AS Lotes
                             FROM INV_FABPRO.CONTEO c LEFT JOIN INV_FABPRO.ACERO a ON a.Lote = c.Lote
                             WHERE c.Lote IS NOT NULL
                             GROUP BY TRY_CAST(COALESCE(a.Op, c.Op) AS BIGINT), COALESCE(a.Zhal, c.Zhal)"""):
        if c["Op"] and c["Zhal"]:
            conteos[(int(c["Op"]), str(c["Zhal"]).strip())] = c["Lotes"]
    return aceros, conteos


def _decisiones(desde):
    return {(int(d["Orden"]), str(d["Zhal"]).strip(), d["FechaPlan"]): d for d in db.consultar(
        "SELECT Orden, Zhal, FechaPlan, Decision, FechaNueva FROM ASIGFEC.CUMPLIMIENTO WHERE FechaPlan >= ?", desde)}


def _fecha_acero(a):
    return a["fab"] or a["ent"] or a["rec"]


def _emparejar(filas, aceros):
    """Cada lote hecho cubre una fila: la de fecha más cercana (la de fabricación del consolidado si la tiene, si no la
    planeada). Igual que el Planificador."""
    pares = []
    for r in filas:
        ref = r["fecha_fab"] if r["hecho"] and r["fecha_fab"] else _real(r["entrega"])
        for i, a in enumerate(aceros):
            fa = _fecha_acero(a)
            pares.append((abs((fa - ref).days) if fa and ref else 9999, r["fila"], i))
    pares.sort()
    usadas, usados, asignado = set(), set(), {}
    for _, fila, i in pares:
        if fila in usadas or i in usados:
            continue
        usadas.add(fila)
        usados.add(i)
        asignado[fila] = aceros[i]
    return asignado


def calcular(desde, hasta, hoy):
    """Filas planeadas entre desde y hasta con su estado: [{fila, orden, zhal, acero, vehiculo, material, puesto,
    fecha_plan, estado, cumplido, fecha_hecho, fuente, por}]."""
    prefijos = _prefijos()
    por_par = defaultdict(list)
    for r in db.consultar("""SELECT fila, orden, zhal, acero, vehiculo, material, puesto_trabajo, corte,
                                    entrega_produccion, fecha_fabricacion, operario
                             FROM cesar.aceros_consolidado ORDER BY fila"""):
        orden, zhal = _orden(r["orden"]), str(r["zhal"] or "").strip()
        if not orden or not zhal.startswith(prefijos):
            continue
        operario = (r["operario"] or "").strip()
        por_par[(orden, zhal)].append({"fila": r["fila"], "orden": orden, "zhal": zhal, "acero": r["acero"],
                                       "vehiculo": r["vehiculo"], "material": r["material"], "puesto": r["puesto_trabajo"],
                                       "corte": r["corte"], "entrega": r["entrega_produccion"],
                                       "fecha_fab": r["fecha_fabricacion"], "operario": operario,
                                       "hecho": bool(operario) and operario.lower() != "contratista"})
    aceros, conteos = _fabricacion()
    decisiones = _decisiones(desde)
    salida, vistos = [], set()
    for par, filas in por_par.items():
        filas.sort(key=lambda r: (_real(r["entrega"]) or LIMITE_REAL, r["fila"]))
        hechos = [a for a in aceros.get(par, []) if a["estado"] in HECHOS]
        asignado = _emparejar(filas, hechos)
        libres = max(0, conteos.get(par, 0) - len(hechos))
        for r in filas:
            a = asignado.get(r["fila"])
            if a:
                ev = {"fuente": "FABRICACION", "fecha": _fecha_acero(a), "por": a["por"]}
            elif r["hecho"]:
                ev = {"fuente": "EXCEL", "fecha": r["fecha_fab"], "por": r["operario"]}
            elif libres > 0:
                libres -= 1
                ev = {"fuente": "INVENTARIO", "fecha": None, "por": None}
            else:
                ev = None
            plan = _real(r["entrega"])
            if not plan or not (desde <= plan <= hasta):
                continue
            dec = decisiones.get((par[0], par[1], plan))
            x = {k: r[k] for k in ("fila", "orden", "zhal", "acero", "vehiculo", "material", "puesto", "corte", "operario")}
            x.update(fecha_plan=plan, fecha_hecho=None, fuente=None, por=None)
            if dec and dec["Decision"] == "NO_HECHO":
                x["estado"] = "REPROGRAMADO"
            elif ev:
                x.update(fuente=ev["fuente"], fecha_hecho=ev["fecha"], por=ev["por"])
                if ev["fecha"]:
                    dias = (ev["fecha"] - plan).days
                    x["estado"] = "A_TIEMPO" if dias == 0 else ("ADELANTADO" if dias < 0 else "TARDE")
                else:
                    x["estado"] = "HECHO_SIN_FECHA"
            elif dec:
                x.update(estado="CONFIRMADO", fuente="CESAR")
            else:
                x["estado"] = "EN_CURSO" if plan == hoy else ("SIN_RASTRO" if plan < hoy else "PROGRAMADO")
            x["cumplido"] = x["estado"] in CUMPLIDOS
            salida.append(x)
            vistos.add((par[0], par[1], plan))
    # lo reprogramado ya no está en ese día en el consolidado (su fila tiene la fecha nueva), pero sí estaba planeado
    for (orden, zhal, plan), dec in decisiones.items():
        if dec["Decision"] == "NO_HECHO" and (orden, zhal, plan) not in vistos and desde <= plan <= hasta:
            r = next(iter(por_par.get((orden, zhal), [])), {})
            salida.append({"fila": None, "orden": orden, "zhal": zhal, "acero": r.get("acero"), "vehiculo": r.get("vehiculo"),
                           "material": r.get("material"), "puesto": r.get("puesto"), "corte": r.get("corte"),
                           "operario": None, "fecha_plan": plan, "fecha_hecho": None, "fuente": None, "por": None,
                           "estado": "REPROGRAMADO", "cumplido": False})
    return salida
