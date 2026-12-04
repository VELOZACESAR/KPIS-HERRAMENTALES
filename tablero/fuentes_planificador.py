"""Lo que los KPIs de Aceros toman del Planificador de Aceros (esquema ASIGFEC) y de la app Fabricación de Aceros
(esquema INV_FABPRO), en solo lectura (la regla de esas apps: nadie más escribe en sus tablas).

- Fabricados reales: INV_FABPRO.ACERO es el registro del matricero (FabricadoEn, FabricadoPor). Desde el Día D del
  consolidado (2026-12-02) la hoja ya no recibe Operario ni Fecha fabricacion: "fabricado" sale de aquí. Andrés decidió
  (2026-12-02) que la app manda desde que existe (FABRICACION_DESDE del Planificador, 18-nov).
- Capacidad: la del Planificador, por persona y día = PERSONA.AcerosTurno × jornada (completa 1 · media 0,5 · parcial
  horas/8 · novedad/libre 0) o el número puesto a mano, redondeado hacia abajo; sin jornada = esa persona no está.
  Misma fórmula que app/dominio/capacidad.py. Desde el 01-dic está en PUNTOS.
- Puntos de un acero: misma regla que app/dominio/puntos.py del Planificador (lateral 1, parabrisas/posterior 3,
  GURKHA 5, ...), con el parámetro PUNTOS_ACERO si lo cambiaron.
"""
import datetime as dt
import json
import logging
import math
import re
from collections import defaultdict

from . import db

log = logging.getLogger("tablero.planificador")

FACTOR_JORNADA = {"COMPLETA": 1.0, "MEDIA": 0.5, "NOVEDAD": 0.0, "LIBRE": 0.0}
FABRICACION_DESDE = dt.date(2026, 11, 18)

PARABRISAS = {0}
POSTERIOR = {9, 13, 14, 26, 27}
GRUPOS = {"PARABRISAS": PARABRISAS, "POSTERIOR": POSTERIOR, "GRANDE": PARABRISAS | POSTERIOR}
PUNTOS_DEFECTO = 1.0
REGLAS_PUNTOS = [
    {"nombre": "GURKHA piezas especiales (041)", "material": "GURKHA", "piezas": [41, 42, 43], "puntos": 4},
    {"nombre": "GURKHA parabrisas y laterales", "material": "GURKHA", "puntos": 5},
    {"nombre": "Galvanizado parabrisas", "material": "GALVANI", "grupo": "GRANDE", "puntos": 1},
    {"nombre": "Galvanizado laterales", "material": "GALVANI", "puntos": 0.5},
    {"nombre": "1567 laterales delanteras", "vehiculo": "1567", "piezas": [1, 2], "puntos": 2},
    {"nombre": "Parabrisas", "grupo": "PARABRISAS", "puntos": 3},
    {"nombre": "Posteriores", "grupo": "POSTERIOR", "puntos": 3},
]


def _parametro(clave):
    try:
        r = db.consultar("SELECT CAST(Valor AS NVARCHAR(MAX)) AS v FROM ASIGFEC.PARAMETRO WHERE Clave = ?", clave)
        return r[0]["v"] if r else None
    except Exception:
        log.warning("No se pudo leer el parámetro %s del Planificador", clave, exc_info=True)
        return None


def reglas_puntos():
    texto = _parametro("PUNTOS_ACERO")
    if texto and texto.strip():
        try:
            r = json.loads(texto)
            if isinstance(r, list) and all(isinstance(x, dict) and "puntos" in x for x in r):
                return r
        except ValueError:
            pass
    return REGLAS_PUNTOS


def puntos(acero, material=None, pieza=None, reglas=None):
    """Puntos de capacidad que gasta un acero (tipo de pieza = 3.er número del MAAC; si no, la columna Pieza)."""
    g = re.findall(r"\d+", re.sub(r"(?i)^\s*MAAC", "", str(acero or "")))
    vehiculo = str(int(g[0])) if g else None
    p = int(g[2]) if len(g) >= 3 else None
    if p is None:
        try:
            p = int(float(pieza))
        except (TypeError, ValueError):
            p = None
    mat = " ".join(str(material or "").upper().split())
    for r in reglas or REGLAS_PUNTOS:
        if r.get("material") and str(r["material"]).upper() not in mat:
            continue
        if r.get("vehiculo") and str(r["vehiculo"]) != vehiculo:
            continue
        if r.get("piezas") and p not in {int(x) for x in r["piezas"]}:
            continue
        if r.get("grupo") and p not in GRUPOS.get(str(r["grupo"]).upper(), set()):
            continue
        return float(r["puntos"])
    return PUNTOS_DEFECTO


def fabricacion_desde():
    v = _parametro("FABRICACION_DESDE")
    try:
        return dt.date.fromisoformat(str(v).strip()[:10]) if v else FABRICACION_DESDE
    except ValueError:
        return FABRICACION_DESDE


def capacidad():
    """{fecha: {"puntos": total del día, "personas": {nombre: puntos}}} para cada día que tiene jornadas en el Planificador."""
    personas = {r["Id"]: r for r in db.consultar("SELECT Id, Nombre, AcerosTurno FROM ASIGFEC.PERSONA")}
    horas_turno = float(_parametro("HORAS_TURNO") or 8)
    salida = defaultdict(lambda: {"puntos": 0, "personas": {}})
    for j in db.consultar("SELECT PersonaId, Fecha, Tipo, Horas, Aceros FROM ASIGFEC.JORNADA"):
        p = personas.get(j["PersonaId"])
        if not p:
            continue
        tasa = float(p["AcerosTurno"] or 0)
        if j["Aceros"] is not None:
            valor = float(j["Aceros"])
        elif j["Tipo"] == "PARCIAL":
            valor = tasa * min(float(j["Horas"] or 0), horas_turno * 2) / horas_turno
        else:
            valor = tasa * FACTOR_JORNADA.get(j["Tipo"], 0.0)
        n = max(0, math.floor(valor + 1e-9))
        d = salida[j["Fecha"]]
        d["puntos"] += n
        if n:
            d["personas"][p["Nombre"]] = n
    return dict(salida)


def plan_asignado():
    """Lo que el Planificador tiene por fabricar con su fecha (lo que César ve en "Asignar fechas"): ITEM ASIGNADO con su
    FechaAsignada y SIN_CUPO (todavía sin fecha). Desde el Día D esta es la fila real de aceros."""
    # material: el del ítem o, si viene vacío, el vigente del ZHAL (como lo resuelve el Planificador); puntos: los que el
    # Planificador publica para "Mi lista" (PLAN_PUBLICADO), si el ítem no está publicado se calculan con su regla
    return db.consultar("""SELECT i.Orden, i.Zhal, i.Acero, COALESCE(NULLIF(LTRIM(i.Material), ''), zm.Material) AS Material,
                                  i.CodTipoPieza, i.Estado, i.FechaAsignada, p.Puntos
                           FROM ASIGFEC.ITEM i
                           LEFT JOIN ASIGFEC.ZHAL_MATERIAL zm ON zm.Zhal = i.Zhal
                           LEFT JOIN ASIGFEC.PLAN_PUBLICADO p ON p.ItemId = i.Id
                           WHERE i.Estado IN ('ASIGNADO', 'SIN_CUPO')""")


def en_fabricacion():
    """Aceros con sticker en Matricería y sin registrar como fabricados (INV_FABPRO.ACERO, estado POR_FABRICAR)."""
    return db.consultar("SELECT Material, CreadoEn FROM INV_FABPRO.ACERO WHERE Estado = 'POR_FABRICAR'")


def fabricados_app(desde=None):
    """Aceros registrados como fabricados en la app de Fabricación: [{op, zhal, fecha, persona, material, acero}],
    en orden de fecha. persona = el matricero del Planificador (USUARIO.PersonaPlanId); None si lo registró un admin."""
    desde = desde or fabricacion_desde()
    filas = db.consultar("""
        SELECT a.Op, a.Zhal, a.Material, a.Nomenclatura,
               CAST(COALESCE(a.FabricadoEn, a.EntregadoEn, a.RecibidoEn) AS DATE) AS fecha, p.Nombre AS persona
        FROM INV_FABPRO.ACERO a
        LEFT JOIN INV_FABPRO.USUARIO u ON u.Id = a.FabricadoPor
        LEFT JOIN ASIGFEC.PERSONA p ON p.Id = u.PersonaPlanId
        WHERE COALESCE(a.FabricadoEn, a.EntregadoEn, a.RecibidoEn) >= ?
        ORDER BY COALESCE(a.FabricadoEn, a.EntregadoEn, a.RecibidoEn), a.Id""", desde)
    return [{"op": str(r["Op"]).strip() if r["Op"] else None, "zhal": str(r["Zhal"]).strip() if r["Zhal"] else None,
             "fecha": r["fecha"], "persona": r["persona"], "material": r["Material"], "acero": r["Nomenclatura"]}
            for r in filas]
