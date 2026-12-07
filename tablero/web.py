import datetime as dt
import gzip
import hashlib
import json
import re
import threading

from flask import Flask, Response, jsonify, request, send_from_directory

from . import config, db, retenidas_piso, tablero, teams
from .ingesta import estado_fuentes

CLAVE_VALIDA = re.compile(r"^[a-z0-9_.\-]{1,80}$")


def crear_app(ingestor):
    app = Flask(__name__, static_folder=None)
    app.json.ensure_ascii = False
    actualizando = threading.Lock()

    def _json(datos):
        cuerpo = json.dumps(datos, ensure_ascii=False, default=str).encode("utf-8")
        cabeceras = {"Cache-Control": "no-store", "Vary": "Accept-Encoding"}
        # el tablero completo pesa ~1 MB: comprimido baja a ~1/10 y carga mucho más rápido desde otros PC
        if len(cuerpo) > 2048 and "gzip" in request.headers.get("Accept-Encoding", ""):
            cuerpo = gzip.compress(cuerpo, compresslevel=5)
            cabeceras["Content-Encoding"] = "gzip"
        return Response(cuerpo, mimetype="application/json", headers=cabeceras)

    @app.get("/")
    def inicio():
        return send_from_directory(config.CARPETA_WEB, "tablero.html", max_age=0)

    @app.get("/web/<path:archivo>")
    def estaticos(archivo):
        return send_from_directory(config.CARPETA_WEB, archivo, max_age=300)

    @app.get("/api/tablero")
    def api_tablero():
        fecha = None
        if request.args.get("fecha"):
            try:
                fecha = dt.date.fromisoformat(request.args["fecha"])
            except ValueError:
                return jsonify(error="Fecha inválida (AAAA-MM-DD)"), 400
            if fecha >= dt.date.today():
                fecha = None
        datos = tablero.obtener(ingestor.version, fecha=fecha)
        sin_hora = {k: v for k, v in datos.items() if k != "generado"}
        firma = hashlib.md5(json.dumps(sin_hora, sort_keys=True, default=str).encode()).hexdigest()
        return _json({**datos, "firma": firma, "edicion_con_clave": bool(config.CLAVE_EDICION),
                      "origen_consolidado": ingestor.info_consolidado()})

    @app.put("/api/manual/<clave>")
    def api_manual(clave):
        if not CLAVE_VALIDA.match(clave):
            return jsonify(error="Clave inválida"), 400
        if config.CLAVE_EDICION and request.headers.get("X-Clave") != config.CLAVE_EDICION:
            return jsonify(error="Clave de edición incorrecta"), 403
        cuerpo = request.get_json(silent=True) or {}
        valor = cuerpo.get("valor")
        if valor is not None:
            try:
                valor = float(valor)
            except (TypeError, ValueError):
                return jsonify(error="El valor debe ser un número"), 400
            if not (0 <= valor < 1e7):
                return jsonify(error="Valor fuera de rango"), 400
        usuario = str(cuerpo.get("usuario") or "")[:80] or None
        cambio = tablero.guardar_manual(clave, valor, usuario, request.remote_addr)
        return jsonify(ok=True, cambio=cambio, manuales=tablero.manuales())

    # ---- piezas retenidas / refundidas en piso (Aceros)
    def _puede_editar():
        return not config.CLAVE_EDICION or request.headers.get("X-Clave") == config.CLAVE_EDICION

    def _orden(valor):
        orden = str(valor or "").strip()
        return orden if re.fullmatch(r"[0-9A-Za-z\-]{3,40}", orden) else None

    def _estatus(valor):
        return (str(valor).strip()[:60] or None) if valor is not None else None

    MAX_ORDENES = 200   # por envío

    @app.get("/api/retenidas")
    def api_retenidas_lista():
        return _json({"retenidas": tablero.refrescar_retenidas()})

    @app.post("/api/retenidas/buscar")
    def api_retenidas_buscar_varias():
        cuerpo = request.get_json(silent=True) or {}
        ordenes = [o for o in (_orden(x) for x in (cuerpo.get("ordenes") or [])[:MAX_ORDENES]) if o]
        return _json({"datos": retenidas_piso.buscar_varias(ordenes)})

    @app.post("/api/retenidas/lote")
    def api_retenidas_lote():
        """Varias órdenes de una vez (pegadas de una columna de Excel, separadas por espacio, coma o renglón)."""
        if not _puede_editar():
            return jsonify(error="Clave de edición incorrecta"), 403
        cuerpo = request.get_json(silent=True) or {}
        crudas = [str(x).strip() for x in (cuerpo.get("ordenes") or []) if str(x).strip()]
        if not crudas:
            return jsonify(error="No llegó ninguna orden"), 400
        if len(crudas) > MAX_ORDENES:
            return jsonify(error=f"Máximo {MAX_ORDENES} órdenes por envío"), 400
        invalidas = [x for x in crudas if not _orden(x)]
        if invalidas:
            return jsonify(error="Órdenes inválidas: " + ", ".join(invalidas[:10])), 400
        ordenes = list(dict.fromkeys(_orden(x) for x in crudas))   # sin repetidas, en el orden en que llegaron
        ids = retenidas_piso.agregar_varias(ordenes, _estatus(cuerpo.get("estatus")), str(cuerpo.get("usuario") or "")[:80] or None,
                                            request.remote_addr)
        return jsonify(ok=True, ids=ids, retenidas=tablero.refrescar_retenidas())

    @app.get("/api/retenidas/buscar/<orden>")
    def api_retenidas_buscar(orden):
        orden = _orden(orden)
        if not orden:
            return jsonify(error="Número de orden inválido"), 400
        return _json({"orden": orden, "datos": retenidas_piso.buscar(orden)})

    @app.post("/api/retenidas")
    def api_retenidas_agregar():
        if not _puede_editar():
            return jsonify(error="Clave de edición incorrecta"), 403
        cuerpo = request.get_json(silent=True) or {}
        orden = _orden(cuerpo.get("orden"))
        if not orden:
            return jsonify(error="Número de orden inválido"), 400
        id_ = retenidas_piso.agregar(orden, _estatus(cuerpo.get("estatus")), str(cuerpo.get("usuario") or "")[:80] or None,
                                     request.remote_addr)
        return jsonify(ok=True, id=id_, retenidas=tablero.refrescar_retenidas())

    @app.put("/api/retenidas/<int:id_>")
    def api_retenidas_estatus(id_):
        if not _puede_editar():
            return jsonify(error="Clave de edición incorrecta"), 403
        cuerpo = request.get_json(silent=True) or {}
        ok = retenidas_piso.actualizar(id_, _estatus(cuerpo.get("estatus")), str(cuerpo.get("usuario") or "")[:80] or None)
        return (jsonify(ok=True, retenidas=tablero.refrescar_retenidas()), 200) if ok else (jsonify(error="No existe"), 404)

    @app.delete("/api/retenidas/<int:id_>")
    def api_retenidas_borrar(id_):
        if not _puede_editar():
            return jsonify(error="Clave de edición incorrecta"), 403
        ok = retenidas_piso.borrar(id_)
        return (jsonify(ok=True, retenidas=tablero.refrescar_retenidas()), 200) if ok else (jsonify(error="No existe"), 404)

    # ---- notas editables de los reportes del Resumen
    @app.put("/api/notas/<reporte>/<seccion>")
    def api_notas(reporte, seccion):
        if not _puede_editar():
            return jsonify(error="Clave de edición incorrecta"), 403
        if not re.fullmatch(r"[a-z0-9_]{1,40}", reporte) or not re.fullmatch(r"[a-z0-9_]{1,40}", seccion):
            return jsonify(error="Sección inválida"), 400
        if tablero.notas_reporte() is None:
            return jsonify(error="Falta crear la tabla de notas en la base (sql/011_reporte_nota.sql)"), 409
        cuerpo = request.get_json(silent=True) or {}
        lineas = [str(x).strip()[:600] for x in (cuerpo.get("lineas") or []) if str(x).strip()][:30]
        notas = tablero.guardar_notas(reporte, seccion, lineas, str(cuerpo.get("usuario") or "")[:80] or None)
        return _json({"ok": True, "notas": notas})

    @app.get("/api/teams")
    def api_teams_estado():
        ultimos = db.consultar("SELECT TOP 5 fecha, estado, detalle, usuario FROM cesar.reporte_envio ORDER BY id DESC")
        return _json({"configurado": bool(teams.url_flujo()), "fullkit": bool(teams.url_flujo("fullkit")), "ultimos": ultimos})

    @app.get("/api/teams/vista-previa/<seccion>")
    def api_teams_vista_previa(seccion):
        if seccion not in dict(teams.SECCIONES + teams.SECCIONES_FULLKIT):
            return jsonify(error="Sección inválida"), 400
        try:
            vista = request.args.get("vista", "semanal")
            return Response(teams.capturar(seccion, vista if vista in teams.VISTAS else "semanal"), mimetype="image/jpeg")
        except Exception as e:
            return jsonify(error=str(e)), 500

    @app.post("/api/teams/enviar")
    def api_teams_enviar():
        if not _puede_editar():
            return jsonify(error="Clave de edición incorrecta"), 403
        cuerpo = request.get_json(silent=True) or {}
        vista = cuerpo.get("vista") if cuerpo.get("vista") in teams.VISTAS else "semanal"
        ok, msg = teams.enviar(str(cuerpo.get("usuario") or "")[:80] or None, request.remote_addr, vista)
        return (jsonify(ok=True, mensaje=msg), 200) if ok else (jsonify(error=msg), 502)

    @app.post("/api/actualizar")
    def api_actualizar():
        if not actualizando.acquire(blocking=False):
            return jsonify(ok=True, mensaje="Ya hay una actualización en curso"), 202
        try:
            cargadas = ingestor.revisar()
            tablero.obtener(ingestor.version, forzar=True)   # quien oprime "Actualizar" espera ver lo último
            return jsonify(ok=True, cargadas=cargadas, fuentes=estado_fuentes())
        finally:
            actualizando.release()

    @app.get("/api/cargues")
    def api_cargues():
        filas = db.consultar("""SELECT TOP 50 id, fuente, archivo, modificado, inicio, fin, filas, estado, mensaje
                                FROM cesar.cargue ORDER BY id DESC""")
        return _json(filas)

    @app.get("/api/salud")
    def api_salud():
        try:
            db.consultar("SELECT 1 AS ok")
            bd = "ok"
        except Exception as e:
            bd = str(e)
        return jsonify(bd=bd, version=ingestor.version, fuentes={k: v["error"] for k, v in ingestor.estado.items()})

    return app
