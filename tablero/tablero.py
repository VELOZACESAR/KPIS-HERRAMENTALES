"""Arma el JSON que pinta el tablero y guarda la foto diaria de lo que los Excel no conservan."""
import datetime as dt
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import calculo_aceros, calculo_mantenimiento, calculo_moldes, calculo_plan_hornos, calculo_serigrafia, db, reglas, retenidas_piso
from .ingesta import estado_fuentes

log = logging.getLogger("tablero")

SERVICIOS_PENDIENTES = []

SEGUNDOS_CACHE = 60
_cache = {"clave": None, "t": 0, "datos": None}
_lock = threading.Lock()


def _bloque(nombre, fn, errores):
    t = time.time()
    try:
        return fn()
    except Exception as e:
        log.exception("Falla calculando %s", nombre)
        errores.append(f"{nombre}: {e}")
        return None
    finally:
        log.debug("%s en %.2fs", nombre, time.time() - t)


def construir(hoy=None):
    hoy = hoy or dt.date.today()
    R = reglas.cargar()
    errores = []
    datos = {
        "generado": dt.datetime.now().isoformat(timespec="seconds"), "hoy": hoy.isoformat(),
        "orden_materiales": R.orden_materiales, "colores_materiales": R.colores_materiales,
        "festivos": sorted(f.isoformat() for f in R.festivos), "pendientes": SERVICIOS_PENDIENTES,
        "parametros": {"meta_dias_fila": R.num("meta_dias_fila", 2)},
    }
    # Cada bloque es independiente y casi todo el tiempo es espera de red a Azure SQL: van en paralelo.
    bloques = {
        "aceros": ("Aceros (consolidado)", lambda: calculo_aceros.calcular(hoy, R)),
        "historial": ("Historial de aceros", historial),
        "retenidas_piso": ("Piezas retenidas en piso", lambda: retenidas_piso.listar(hoy)),
        "cortes": ("Control de pedidos", lambda: calculo_aceros.enviados_a_cortar(hoy)),
        "x5": ("Inventario X5", calculo_aceros.inventario_x5),
        "moldes": ("Fabricación de moldes", lambda: calculo_moldes.calcular(hoy, R)),
        "historial_moldes": ("Historial de moldes", lambda: historial(["moldes_cola_dias", "moldes_pendientes"])),
        "mantenimiento": ("Mantenimiento de moldes", lambda: calculo_mantenimiento.calcular(hoy, R)),
        "plan_hornos": ("Plan de hornos", calculo_plan_hornos.calcular),
        "mant_plan": ("Moldes en alerta vs. plan de hornos", calculo_mantenimiento.plan_alertas),
        "serigrafia": ("Serigrafía", lambda: calculo_serigrafia.calcular(hoy)),
        "historial_seri": ("Historial de serigrafía", lambda: historial(["seri_retenidas", "seri_screens", "seri_carga_logos",
                                                                           "seri_carga_vitros", "seri_carga_pp", "seri_carga_pp_comp",
                                                                           "seri_carga_pp_zfer", "seri_carga_logos_plan",
                                                                           "seri_carga_vitros_dia", "seri_carga_pp_dia", "seri_carga_logos_p2"])),
        "fuentes": ("Estado de fuentes", estado_fuentes),
        "manuales": ("Valores manuales", manuales),
        "notas": ("Notas de reportes", notas_reporte),
    }
    with ThreadPoolExecutor(max_workers=len(bloques)) as ex:
        futuros = {k: ex.submit(_bloque, nombre, fn, errores) for k, (nombre, fn) in bloques.items()}
        resultado = {k: f.result() for k, f in futuros.items()}
    if resultado["aceros"]:
        resultado["aceros"]["historial"] = resultado["historial"] or {}
        resultado["aceros"]["retenidas_piso"] = resultado["retenidas_piso"]
    if resultado["mantenimiento"]:
        resultado["mantenimiento"]["plan_alertas"] = resultado["mant_plan"]
        if resultado["mant_plan"]:
            calculo_mantenimiento.sumar_necesidad(resultado["mantenimiento"], resultado["mant_plan"], hoy)
    if resultado["moldes"]:
        resultado["moldes"]["historial"] = resultado["historial_moldes"] or {}
    if resultado["serigrafia"]:
        resultado["serigrafia"]["historial"] = resultado["historial_seri"] or {}
    for k in ("aceros", "cortes", "x5", "moldes", "mantenimiento", "serigrafia", "plan_hornos"):
        datos[k] = resultado[k]
    datos["fuentes"] = resultado["fuentes"] or {}
    datos["manuales"] = resultado["manuales"] or {}
    datos["notas"] = resultado["notas"]   # None = la tabla aún no existe (sql/011): el reporte usa sus textos por defecto
    datos["errores"] = errores
    return datos


_cache_fecha = {}


def obtener(version, forzar=False, fecha=None):
    """Cachea el cálculo: se rehace si cambió algún Excel, si cambió un valor manual o cada minuto
    (mantenimiento se lee en vivo de la app). Con `fecha` se calcula como si hoy fuera ese día (reporte de la
    semana anterior); esos cálculos van en su propia caché para no pisar la del tablero en vivo."""
    if fecha:
        clave = (version, fecha)
        guardado = _cache_fecha.get(clave)
        if guardado and time.time() - guardado[0] < SEGUNDOS_CACHE:
            return guardado[1]
        datos = construir(fecha)
        _cache_fecha.clear()
        _cache_fecha[clave] = (time.time(), datos)
        return datos
    clave = (version, dt.date.today())
    _actividad[0] = time.time()
    with _lock:
        datos, edad, mismo_dia = _cache["datos"], time.time() - _cache["t"], _cache["clave"] and _cache["clave"][1] == clave[1]
        if not forzar and datos and _cache["clave"] == clave and edad < SEGUNDOS_CACHE:
            return datos
    # Calcular todo tarda 20-30 s (Mantenimiento, Serigrafía y Aceros van contra la base): si hay un cálculo del mismo día
    # y no está muy viejo, se entrega ya y se recalcula por detrás; así nadie se queda esperando con el tablero abierto.
    if not forzar and datos and mismo_dia and edad < SEGUNDOS_VIEJO:
        _refrescar_fondo(clave)
        return datos
    return _recalcular(clave, forzar)


SEGUNDOS_VIEJO = 600
_actividad = [0.0]
_calculando = threading.Lock()


def _recalcular(clave, forzar=False):
    pedido = time.time()
    with _calculando:   # un solo cálculo a la vez: si ya va uno, se espera y se usa ese
        with _lock:
            listo = _cache["clave"] == clave and _cache["datos"] and (
                _cache["t"] >= pedido if forzar else time.time() - _cache["t"] < SEGUNDOS_CACHE)
            if listo:   # (forzado: sirve si lo terminó otro cálculo que empezó después de este pedido)
                return _cache["datos"]
        datos = construir()
        with _lock:
            _cache.update(clave=clave, t=time.time(), datos=datos)
        return datos


def _refrescar_fondo(clave):
    if _calculando.locked():
        return

    def correr():
        try:
            _recalcular(clave)
        except Exception:
            log.exception("Recalculando el tablero por detrás")
    threading.Thread(target=correr, name="recalcular", daemon=True).start()


def mantener_fresco(ingestor, intervalo=SEGUNDOS_CACHE):
    """Mientras alguien use el tablero (últimos 10 min), lo recalcula antes de que venza: la página nunca espera."""
    while True:
        try:
            if time.time() - _actividad[0] < SEGUNDOS_VIEJO:
                with _lock:
                    vencido = time.time() - _cache["t"] >= intervalo - 15 or _cache["clave"] != (ingestor.version, dt.date.today())
                if vencido:
                    _recalcular((ingestor.version, dt.date.today()), forzar=True)
        except Exception:
            log.exception("Manteniendo fresco el tablero")
        time.sleep(10)


def invalidar():
    with _lock:
        _cache["t"] = 0


def refrescar_manuales():
    """Igual que refrescar_retenidas: un valor escrito a mano se ve al instante sin recalcular todo el tablero."""
    valores = manuales()
    with _lock:
        if _cache["datos"]:
            _cache["datos"]["manuales"] = valores


def refrescar_retenidas():
    """Relee solo las piezas retenidas en piso y las pone en el tablero que está en memoria (sin recalcular todo:
    registrar una orden no debe tardar lo que tarda armar el tablero completo). Devuelve la lista nueva."""
    lista = retenidas_piso.listar(dt.date.today(), comprobar=False)
    with _lock:
        datos = _cache["datos"]
        if datos and datos.get("aceros"):
            datos["aceros"]["retenidas_piso"] = lista
    return lista


def historial(indicadores=("retenidas", "fila", "dias_fila"), dias=120):
    filas = db.consultar(f"""SELECT fecha, indicador, valor FROM cesar.foto_diaria
                             WHERE fecha >= ? AND indicador IN ({', '.join('?' * len(indicadores))})""",
                         dt.date.today() - dt.timedelta(days=dias), *indicadores)
    salida = {}
    for r in filas:
        salida.setdefault(r["fecha"].isoformat(), {})[r["indicador"]] = r["valor"]
    return salida


def notas_reporte():
    """{"reporte/seccion": {"lineas": [...], "t": ..., "u": ...}} de cesar.reporte_nota; None si la tabla no existe."""
    if not db.consultar("SELECT OBJECT_ID('cesar.reporte_nota') AS n")[0]["n"]:
        return None
    return {f'{r["reporte"]}/{r["seccion"]}': {"lineas": json.loads(r["lineas"]), "t": r["actualizado"].isoformat(timespec="seconds"),
                                               "u": r["usuario"]}
            for r in db.consultar("SELECT reporte, seccion, lineas, actualizado, usuario FROM cesar.reporte_nota")}


def guardar_notas(reporte, seccion, lineas, usuario):
    """Guarda los renglones de una sección y los pone en el tablero en memoria (sin recalcular todo). Devuelve todas las notas."""
    ahora, texto = db.ahora(), json.dumps(lineas, ensure_ascii=False)
    with db.transaccion() as cur:
        cur.execute("UPDATE cesar.reporte_nota SET lineas = ?, actualizado = ?, usuario = ? WHERE reporte = ? AND seccion = ?",
                    texto, ahora, usuario, reporte, seccion)
        if cur.rowcount == 0:
            cur.execute("INSERT INTO cesar.reporte_nota (reporte, seccion, lineas, actualizado, usuario) VALUES (?, ?, ?, ?, ?)",
                        reporte, seccion, texto, ahora, usuario)
    todas = notas_reporte()
    with _lock:
        if _cache["datos"] is not None:
            _cache["datos"]["notas"] = todas
    return todas


def manuales():
    return {r["clave"]: {"v": r["valor"], "t": r["actualizado"].isoformat(timespec="seconds"), "u": r["usuario"]}
            for r in db.consultar("SELECT clave, valor, actualizado, usuario FROM cesar.valor_manual")}


def guardar_manual(clave, valor, usuario, ip):
    with db.transaccion() as cur:
        cur.execute("SELECT valor FROM cesar.valor_manual WITH (UPDLOCK, HOLDLOCK) WHERE clave = ?", clave)
        fila = cur.fetchone()
        antes = fila[0] if fila else None
        if fila and antes == valor:
            return False
        ahora = db.ahora()
        if valor is None:
            cur.execute("DELETE FROM cesar.valor_manual WHERE clave = ?", clave)
        elif fila:
            cur.execute("UPDATE cesar.valor_manual SET valor = ?, actualizado = ?, usuario = ? WHERE clave = ?",
                        valor, ahora, usuario, clave)
        else:
            cur.execute("INSERT INTO cesar.valor_manual (clave, valor, actualizado, usuario) VALUES (?, ?, ?, ?)",
                        clave, valor, ahora, usuario)
        cur.execute("INSERT INTO cesar.valor_manual_hist (clave, valor_antes, valor, actualizado, usuario, ip) "
                    "VALUES (?, ?, ?, ?, ?, ?)", clave, antes, valor, ahora, usuario, ip)
    refrescar_manuales()
    return True


def guardar_foto(hoy=None):
    """Foto del día de los indicadores sin historia propia. Se puede llamar seguido: la última del día manda."""
    hoy = hoy or dt.date.today()
    R = reglas.cargar()
    valores = {}
    try:
        k = calculo_aceros.calcular(hoy, R)["kpis"]
        valores.update(retenidas=k["retenidas"], fila=k["fila"], dias_fila=k["dias_fila"])
    except Exception:
        log.exception("Foto de aceros")
    try:
        m = calculo_moldes.calcular(hoy, R)
        if m:
            valores.update(moldes_cola_dias=m["kpis"]["cola_dias"], moldes_pendientes=m["kpis"]["pendientes"])
    except Exception:
        log.exception("Foto de moldes")
    try:
        s = calculo_serigrafia.calcular(hoy) or {}
        if s.get("retenidas"):
            valores.update(seri_retenidas=s["retenidas"]["total"], seri_screens=s["retenidas"]["screens_total"])
        if s.get("vitros"):
            valores.update(seri_carga_vitros=s["vitros"]["carga"], seri_carga_vitros_dia=s["vitros"]["carga_dia"])
        if s.get("pasta_plata"):
            # seri_carga_pp = órdenes, seri_carga_pp_comp = componentes únicos (desde 2026-10-20),
            # seri_carga_pp_zfer = ZFER únicos (desde 2026-10-21, la carga que usa la gráfica)
            valores.update(seri_carga_pp=s["pasta_plata"]["carga_ordenes"], seri_carga_pp_comp=s["pasta_plata"]["carga_componentes"],
                           seri_carga_pp_zfer=s["pasta_plata"]["carga"], seri_carga_pp_dia=s["pasta_plata"]["carga_dia"])
        if s.get("logos"):
            # seri_carga_logos = disponibles sin archivo (hasta 2026-10-21); seri_carga_logos_plan = la carga de la gráfica
            # (disponibles, sin archivo y con plan de corte)
            valores.update(seri_carga_logos=s["logos"]["disponibles_sin_archivo"], seri_carga_logos_plan=s["logos"]["carga"],
                           seri_carga_logos_p2=s["logos"]["carga_p2"])
            # El tablero de logos no dice cuándo se hizo cada logo: con la foto diaria de lo hecho por persona
            # se saca la productividad por día (diferencia contra la foto del día anterior).
            for persona, n in s["logos"]["hechos_por_persona"].items():
                valores[f"logos_hechos:{persona}"[:60]] = n
    except Exception:
        log.exception("Foto de serigrafía")
    if not valores:
        return
    ahora = db.ahora()
    with db.transaccion() as cur:
        for indicador, valor in valores.items():
            cur.execute("UPDATE cesar.foto_diaria SET valor = ?, actualizado = ? WHERE fecha = ? AND indicador = ?",
                        valor, ahora, hoy, indicador)
            if cur.rowcount == 0:
                cur.execute("INSERT INTO cesar.foto_diaria (fecha, indicador, valor, actualizado) VALUES (?, ?, ?, ?)",
                            hoy, indicador, valor, ahora)
        cur.execute("""INSERT INTO cesar.x5_inventario_diario (fecha, pieza, matriceria, calidad, actualizado)
                       SELECT ?, pieza, matriceria, calidad, ? FROM cesar.x5_inventario x
                       WHERE NOT EXISTS (SELECT 1 FROM cesar.x5_inventario_diario d WHERE d.fecha = ? AND d.pieza = x.pieza)""",
                    hoy, ahora, hoy)
    log.info("Foto diaria %s: %s", hoy, valores)
