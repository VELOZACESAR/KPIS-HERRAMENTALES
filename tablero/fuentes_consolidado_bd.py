"""Consolidado de aceros desde la base, para cuando muera el Excel "Consolidado inventario de aceros.xlsx".

El Planificador de Aceros (esquema ASIGFEC) publica el consolidado en dos vistas de solo lectura y aquí se copian a las
mismas tablas que hoy llena el Excel (cesar.aceros_consolidado y cesar.aceros_rechazos): el resto del tablero no cambia.

Contrato de las vistas (nombres de columna sin importar mayúsculas, espacios ni guiones bajos):
  config.VISTA_CONSOLIDADO           Orden, Zhal, Acero, EntregaProduccion, FechaFabricacion, Operario (obligatorias) +
                                     PedidoGenesis, PedidoSap, Zfer, Vehiculo, FechaEnvioPlanta, TipoPedido, Pieza, Corte,
                                     Material, PuestoTrabajo, Prioridad, Plano, Puntos, Estado, Mercado, Fila, ActualizadoEn
  config.VISTA_CONSOLIDADO_RECHAZOS  Orden, Fecha (obligatorias) + Zfer, Zhal, Acero, Vehiculo, Plano, Fila

El interruptor es config.FUENTE_CONSOLIDADO (ver ingesta.py): EXCEL, SOMBRA (Excel + comparación con la vista) o BD
(la vista, con el Excel de respaldo si la vista falla)."""
import hashlib
import re
from collections import Counter, defaultdict

from . import config, db
from .excel import fecha, fecha_hora, numero, texto
from .fuentes import COLUMNAS_CONSOLIDADO, COLUMNAS_RECHAZOS

NOMBRE_VALIDO = re.compile(r"^[A-Za-z_]\w*\.[A-Za-z_]\w*$")

ALIAS = {
    "pedido_genesis": ["pedidogenesis"], "pedido_sap": ["pedidosap"], "orden": ["orden", "ordenfabricacion", "op"],
    "zfer": ["zfer"], "zhal": ["zhal"], "acero": ["acero"], "vehiculo": ["vehiculo"],
    "fecha_envio_planta": ["fechaenvioplanta"], "tipo_pedido": ["tipopedido"], "pieza": ["pieza"], "corte": ["corte"],
    "material": ["material"], "entrega_produccion": ["entregaproduccion"], "puesto_trabajo": ["puestotrabajo", "puesto"],
    "prioridad": ["prioridad"], "plano": ["plano"], "puntos": ["puntos"], "fecha_fabricacion": ["fechafabricacion"],
    "operario": ["operario"], "estado": ["estado"], "mercado": ["mercado"], "fecha": ["fecha"],
    "fila": ["fila"], "actualizado": ["actualizadoen", "actualizado"],
}
OBLIGATORIAS = ["orden", "zhal", "acero", "entrega_produccion", "fecha_fabricacion", "operario"]
OBLIGATORIAS_RECHAZOS = ["orden", "fecha"]
TEXTO = {"pedido_genesis": 40, "pedido_sap": 40, "orden": 40, "zfer": 40, "zhal": 40, "acero": 80, "vehiculo": 200,
         "tipo_pedido": 60, "pieza": 40, "corte": 80, "material": 60, "puesto_trabajo": 40, "prioridad": 40, "plano": 40,
         "estado": 60, "mercado": 60}
# lo que se compara fila a fila en modo sombra: lo que mueve los indicadores
CAMPOS_SOMBRA = ["entrega_produccion", "fecha_fabricacion", "operario", "corte", "material", "puesto_trabajo"]


def _clave(nombre):
    return re.sub(r"[\s_]", "", str(nombre)).lower()


def _vista(nombre):
    if not NOMBRE_VALIDO.match(nombre or ""):
        raise ValueError(f"Nombre de vista inválido: {nombre!r} (se espera ESQUEMA.VISTA)")
    return nombre


def _leer(vista, obligatorias):
    filas = db.consultar(f"SELECT * FROM {_vista(vista)}")
    if not filas:
        raise ValueError(f"{vista} no trae filas")
    columnas = {_clave(c): c for c in filas[0]}
    mapa = {}
    for campo, alias in ALIAS.items():
        real = next((columnas[a] for a in alias if a in columnas), None)
        if real:
            mapa[campo] = real
    faltan = [c for c in obligatorias if c not in mapa]
    if faltan:
        raise ValueError(f"A {vista} le faltan las columnas {', '.join(faltan)}")
    if "fila" in mapa:
        filas.sort(key=lambda r: (r[mapa["fila"]] is None, r[mapa["fila"]] or 0))
    return filas, mapa


def _valor(campo, v):
    if campo in ("entrega_produccion", "fecha_fabricacion", "fecha"):
        return fecha(v)
    if campo == "fecha_envio_planta":
        return fecha_hora(v)
    if campo == "puntos":
        return numero(v)
    if campo == "operario":
        return None if v is None or str(v).strip() == "" else str(v).strip()[:120]
    return texto(v, TEXTO.get(campo))


def _tabla(filas, mapa, columnas):
    salida = []
    for i, r in enumerate(filas, start=2):
        fila = r.get(mapa["fila"]) if "fila" in mapa else None
        salida.append(tuple([int(fila) if fila is not None else i] +
                            [_valor(c, r.get(mapa[c])) if c in mapa else None for c in columnas[1:]]))
    return [f for f in salida if f[columnas.index("orden")] is not None]


def leer_consolidado_bd(_ruta=None):
    filas, mapa = _leer(config.VISTA_CONSOLIDADO, OBLIGATORIAS)
    rech, mapa_r = _leer(config.VISTA_CONSOLIDADO_RECHAZOS, OBLIGATORIAS_RECHAZOS)
    consolidado = _tabla(filas, mapa, COLUMNAS_CONSOLIDADO)
    rechazos = _tabla(rech, mapa_r, COLUMNAS_RECHAZOS)
    actualizado = [r[mapa["actualizado"]] for r in filas if "actualizado" in mapa and r[mapa["actualizado"]]]
    extra = {"huella": hashlib.sha256(repr((consolidado, rechazos)).encode("utf-8")).hexdigest(),
             "origen": config.VISTA_CONSOLIDADO, "modificado": max(actualizado) if actualizado else None}
    return {"cesar.aceros_consolidado": (COLUMNAS_CONSOLIDADO, consolidado),
            "cesar.aceros_rechazos": (COLUMNAS_RECHAZOS, rechazos)}, extra


def _por_llave(filas):
    """Orden|ZHAL|n (n = ocurrencia en el orden de la hoja): el consolidado no tiene llave única (hay pares repetidos)."""
    vistos = Counter()
    salida = {}
    for f in filas:
        base = (str(f["orden"] or "").strip().upper(), str(f["zhal"] or "").strip().upper())
        vistos[base] += 1
        salida[base + (vistos[base],)] = f
    return salida


def comparar_sombra():
    """Compara lo que hay cargado del Excel (cesar.aceros_consolidado) contra la vista de la base, fila a fila."""
    tablas, _ = leer_consolidado_bd()
    cols = COLUMNAS_CONSOLIDADO
    bd = _por_llave([dict(zip(cols, f)) for f in tablas["cesar.aceros_consolidado"][1]])
    excel = _por_llave(db.consultar(f"SELECT {', '.join(cols)} FROM cesar.aceros_consolidado ORDER BY fila"))
    solo_excel = [k for k in excel if k not in bd]
    solo_bd = [k for k in bd if k not in excel]
    por_campo, ejemplos = defaultdict(int), []
    for k in excel.keys() & bd.keys():
        distintos = [c for c in CAMPOS_SOMBRA if (excel[k][c] or None) != (bd[k][c] or None)]
        for c in distintos:
            por_campo[c] += 1
        if distintos and len(ejemplos) < 15:
            ejemplos.append({"orden": k[0], "zhal": k[1], "campos": {c: [str(excel[k][c]), str(bd[k][c])] for c in distintos}})
    rech_excel = db.consultar("SELECT COUNT(*) AS n FROM cesar.aceros_rechazos")[0]["n"]
    return {"filas_excel": len(excel), "filas_bd": len(bd), "solo_excel": len(solo_excel), "solo_bd": len(solo_bd),
            "distintos": dict(por_campo), "ejemplos": ejemplos,
            "ejemplos_solo_excel": ["|".join(map(str, k)) for k in solo_excel[:10]],
            "rechazos_excel": rech_excel, "rechazos_bd": len(tablas["cesar.aceros_rechazos"][1]),
            "cuadra": not solo_excel and not solo_bd and not por_campo}
