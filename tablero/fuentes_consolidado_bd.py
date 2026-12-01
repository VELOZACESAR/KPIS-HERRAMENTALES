"""Consolidado de aceros desde la base, para cuando muera el Excel "Consolidado inventario de aceros.xlsx".

El Planificador de Aceros (esquema ASIGFEC) publica el consolidado en dos vistas de solo lectura y aquí se copian a las
mismas tablas que hoy llena el Excel (cesar.aceros_consolidado y cesar.aceros_rechazos): el resto del tablero no cambia.

Contrato de las vistas (nombres de columna sin importar mayúsculas, espacios ni guiones bajos):
  config.VISTA_CONSOLIDADO           Orden, Zhal, Acero, EntregaProduccion, FechaFabricacion, Operario (obligatorias) +
                                     PedidoGenesis, PedidoSap, Zfer, Vehiculo, FechaEnvioPlanta, TipoPedido, Pieza, Corte,
                                     Material, PuestoTrabajo, Prioridad, Plano, Puntos, Estado, Mercado, Fila, ActualizadoEn
  config.VISTA_CONSOLIDADO_RECHAZOS  Orden, Fecha (obligatorias) + Zfer, Zhal, Acero, Vehiculo, Plano, Fila

El interruptor es config.FUENTE_CONSOLIDADO (ver ingesta.py): EXCEL, SOMBRA (Excel + comparación con la vista) o BD
(la vista, con el Excel de respaldo si la vista falla).

Mientras el Planificador no publique las vistas completas se lee su tabla espejo ASIGFEC.CONSOLIDADO (filas Activo = 1):
trae lo escrito a mano en la hoja pero no las fórmulas (puesto de trabajo, plano, prioridad...) ni la hoja RECHAZOS. Lo que
la base no trae se completa con el Excel mientras exista (COMPLEMENTO); si el Excel ya no está, esas columnas quedan vacías
y los rechazos vacíos, pero el resto de Aceros sigue vivo."""
import hashlib
import re
import shutil
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

from . import config, db
from .excel import fecha, fecha_hora, numero, texto
from .fuentes import COLUMNAS_CONSOLIDADO, COLUMNAS_RECHAZOS, leer_consolidado

# columnas que hoy solo existen como fórmula en el Excel: si la base no las trae se completan de ahí
COMPLEMENTO = ["puesto_trabajo", "prioridad", "plano", "puntos", "estado", "mercado"]
_cache_excel = {"firma": None, "datos": None}

NOMBRE_VALIDO = re.compile(r"^[A-Za-z_]\w*\.[A-Za-z_]\w*$")

ALIAS = {
    "pedido_genesis": ["pedidogenesis"], "pedido_sap": ["pedidosap"], "orden": ["orden", "ordenfabricacion", "op"],
    "zfer": ["zfer"], "zhal": ["zhal"], "acero": ["acero"], "vehiculo": ["vehiculo"],
    "fecha_envio_planta": ["fechaenvioplanta"], "tipo_pedido": ["tipopedido"], "pieza": ["pieza"], "corte": ["corte"],
    "material": ["material"], "entrega_produccion": ["entregaproduccion", "entrega"],
    "puesto_trabajo": ["puestotrabajo", "puesto"], "prioridad": ["prioridad"], "plano": ["plano"], "puntos": ["puntos"],
    "fecha_fabricacion": ["fechafabricacion"], "operario": ["operario"], "estado": ["estado"], "mercado": ["mercado"],
    "fecha": ["fecha"], "fila": ["fila"], "actualizado": ["actualizadoen", "actualizado"], "activo": ["activo"],
}
ALIAS["fecha_envio_planta"].append("fechaenvio")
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
    if "activo" in mapa:   # tabla espejo: las filas que quitaron de la hoja quedan con Activo = 0
        filas = [r for r in filas if r[mapa["activo"]]]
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


def _congelado():
    """Si el Excel ya no está: lo último bueno que quedó cargado (puesto, plano... por llave y los rechazos), para que esas
    tarjetas se queden quietas con su último dato en vez de quedar en blanco o en cero."""
    cols = COLUMNAS_CONSOLIDADO
    filas = db.consultar(f"SELECT {', '.join(cols)} FROM cesar.aceros_consolidado ORDER BY fila")
    rech = db.consultar(f"SELECT {', '.join(COLUMNAS_RECHAZOS)} FROM cesar.aceros_rechazos ORDER BY fila")
    return {"por_llave": {k: {c: f[c] for c in COMPLEMENTO} for k, f in _por_llave(filas).items()},
            "rechazos": [tuple(r[c] for c in COLUMNAS_RECHAZOS) for r in rech], "congelado": True}


def _excel():
    """Lo que la base todavía no trae, sacado del Excel (se relee solo si el archivo cambió). Sin Excel: lo último cargado."""
    ruta = config.ruta_fuente("consolidado")
    if ruta is None or not ruta.exists():
        return _congelado()
    st = ruta.stat()
    firma = (str(ruta), st.st_mtime, st.st_size)
    if _cache_excel["firma"] != firma:
        with tempfile.TemporaryDirectory() as tmp:
            copia = Path(tmp) / ruta.name
            shutil.copyfile(ruta, copia)
            tablas, _ = leer_consolidado(copia)
        cols = COLUMNAS_CONSOLIDADO
        filas = [dict(zip(cols, f)) for f in tablas["cesar.aceros_consolidado"][1]]
        _cache_excel.update(firma=firma, datos={"por_llave": {k: {c: f[c] for c in COMPLEMENTO} for k, f in _por_llave(filas).items()},
                                                "rechazos": tablas["cesar.aceros_rechazos"][1]})
    return _cache_excel["datos"]


def _completar(consolidado, mapa):
    """Llena con el Excel las columnas de COMPLEMENTO que la base no trae (misma llave Orden|ZHAL|n)."""
    faltan = [c for c in COMPLEMENTO if c not in mapa]
    if not faltan:
        return consolidado, None
    ex = _excel()
    if ex is None:
        return consolidado, None
    cols = COLUMNAS_CONSOLIDADO
    filas = [dict(zip(cols, f)) for f in consolidado]
    for k, f in _por_llave(filas).items():
        extra = ex["por_llave"].get(k)
        if extra:
            for c in faltan:
                f[c] = extra[c]
    return [tuple(f[c] for c in cols) for f in filas], ex


def _existe(nombre):
    return bool(db.consultar("SELECT OBJECT_ID(?) AS id", _vista(nombre))[0]["id"])


_cache_bd = {"marca": None, "resultado": None}


MARCAS = ["ActualizadoEn", "CreadoEn", "CopiadoEn"]
_columnas_marca = {}


def _marca_de(vista):
    if vista not in _columnas_marca:
        cols = {r["c"] for r in db.consultar("SELECT name AS c FROM sys.columns WHERE object_id = OBJECT_ID(?)", _vista(vista))}
        _columnas_marca[vista] = (bool(cols), [c for c in MARCAS if c in cols])
    cols, usar = _columnas_marca[vista]
    if not cols or not usar:
        raise ValueError(f"{vista} no tiene columna de última actualización")
    r = db.consultar(f"SELECT COUNT(*) AS n, {', '.join(f'MAX({c}) AS {c}' for c in usar)} FROM {_vista(vista)}")[0]
    return tuple(r.values())


def _marca():
    """Huella barata de las vistas (cantidad y última actualización): si no cambiaron ni el Excel del complemento, no se
    vuelven a bajar las ~6.600 filas cada minuto (la base es compartida y pequeña)."""
    try:
        marca = [config.VISTA_CONSOLIDADO, _marca_de(config.VISTA_CONSOLIDADO)]
        if config.VISTA_CONSOLIDADO_RECHAZOS and _existe(config.VISTA_CONSOLIDADO_RECHAZOS):
            marca.append(_marca_de(config.VISTA_CONSOLIDADO_RECHAZOS))
    except Exception:
        return None   # sin columna de actualización: se lee completa
    ruta = config.ruta_fuente("consolidado")
    st = ruta.stat() if ruta and ruta.exists() else None
    return tuple(marca) + (st and (st.st_mtime, st.st_size),)


def leer_consolidado_bd(_ruta=None):
    marca = _marca()
    if marca is not None and _cache_bd["marca"] == marca:
        return _cache_bd["resultado"]
    resultado = _leer_consolidado_bd()
    _cache_bd.update(marca=marca, resultado=resultado)
    return resultado


def _leer_consolidado_bd():
    filas, mapa = _leer(config.VISTA_CONSOLIDADO, OBLIGATORIAS)
    consolidado, ex = _completar(_tabla(filas, mapa, COLUMNAS_CONSOLIDADO), mapa)
    rechazos_de_bd = bool(config.VISTA_CONSOLIDADO_RECHAZOS and _existe(config.VISTA_CONSOLIDADO_RECHAZOS))
    if rechazos_de_bd:
        rech, mapa_r = _leer(config.VISTA_CONSOLIDADO_RECHAZOS, OBLIGATORIAS_RECHAZOS)
        rechazos = _tabla(rech, mapa_r, COLUMNAS_RECHAZOS)
    else:   # la hoja RECHAZOS todavía no tiene espejo en la base
        ex = ex if ex is not None else _excel()
        rechazos = list(ex["rechazos"]) if ex else []
    actualizado = [r[mapa["actualizado"]] for r in filas if "actualizado" in mapa and r[mapa["actualizado"]]]
    faltan = [c for c in COMPLEMENTO if c not in mapa] + ([] if rechazos_de_bd else ["hoja RECHAZOS"])
    extra = {"huella": hashlib.sha256(repr((consolidado, rechazos)).encode("utf-8")).hexdigest(),
             "origen": config.VISTA_CONSOLIDADO, "modificado": max(actualizado) if actualizado else None,
             # qué no trae la base y de dónde salió: "excel" (vivo) o "congelado" (el Excel ya no está: último dato bueno)
             "complemento": {"faltan": faltan, "de": "congelado" if ex and ex.get("congelado") else "excel"} if faltan else None}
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
