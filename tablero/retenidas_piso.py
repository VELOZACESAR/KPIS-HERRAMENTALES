"""Piezas retenidas / refundidas en piso (Aceros): registro manual por número de orden.

La tabla cesar.aceros_retenidas_piso solo guarda la orden, el día del registro y un estatus. El compromiso, ZHAL,
acero, fecha de entrega (fabricación) y matricero se leen del consolidado al mostrarlas, así siempre están al día.
Cuántas se registran cada día es la línea "Piezas retenidas" de la gráfica de producción de aceros."""
import datetime as dt

from . import calculo_aceros, db

ESTATUS = ["Retenida", "Refundida", "En reproceso", "Liberada"]


def _detalle(ordenes):
    """orden → datos del consolidado (una orden puede tener varios aceros)."""
    ordenes = sorted({o for o in ordenes if o})
    salida, todas = {}, []
    for i in range(0, len(ordenes), 500):
        lote = ordenes[i:i + 500]
        todas += db.consultar(f"""SELECT fila, orden, zhal, acero, vehiculo, entrega_produccion, fecha_fabricacion, operario,
                                         puesto_trabajo
                                  FROM cesar.aceros_consolidado WHERE orden IN ({', '.join('?' * len(lote))})
                                  ORDER BY fila""", *lote)
    # fecha de fabricación y matricero reales de la app de Fabricación (desde el Día D el consolidado ya no los trae)
    calculo_aceros._unir_fabricacion(todas, dt.date.today())
    for r in todas:
        salida.setdefault(r["orden"], []).append(r)
    unir = lambda xs: ", ".join(dict.fromkeys(str(x).strip() for x in xs if x not in (None, "")))
    datos = {}
    for o, rs in salida.items():
        compromisos = [r["entrega_produccion"] for r in rs if r["entrega_produccion"]]
        entregas = [r["fecha_fabricacion"] for r in rs if r["fecha_fabricacion"]]
        datos[o] = {"compromiso": min(compromisos).isoformat() if compromisos else None,
                    "entrega": max(entregas).isoformat() if entregas else None,
                    "zhal": unir(r["zhal"] for r in rs), "acero": unir(r["acero"] for r in rs),
                    "vehiculo": unir(r["vehiculo"] for r in rs), "matricero": unir(r["operario"] for r in rs),
                    "puesto": unir(r["puesto_trabajo"] for r in rs)}
    return datos


def buscar(orden):
    """Datos de una orden en el consolidado (para mostrarlos antes de guardarla)."""
    return _detalle([orden]).get(orden)


def listar(hoy, dias=400, comprobar=True):
    # comprobar=False: la tabla ya se sabe que existe (después de guardar), una consulta menos a la base
    if comprobar and not db.consultar("SELECT OBJECT_ID('cesar.aceros_retenidas_piso') AS id")[0]["id"]:
        return None   # la tabla aún no existe: falta correr instalar_bd.py
    filas = db.consultar("""SELECT id, orden, fecha, estatus, usuario FROM cesar.aceros_retenidas_piso
                            WHERE fecha >= ? ORDER BY fecha DESC, id DESC""", hoy - dt.timedelta(days=dias))
    det = _detalle(f["orden"] for f in filas)
    return {"estatus": ESTATUS,
            "filas": [{"id": f["id"], "orden": f["orden"], "fecha": f["fecha"].isoformat(), "estatus": f["estatus"],
                       "usuario": f["usuario"], "encontrada": f["orden"] in det, **det.get(f["orden"], {})} for f in filas]}


def buscar_varias(ordenes):
    """{orden: datos del consolidado} de varias órdenes de una vez (las que no están no salen)."""
    return _detalle(ordenes)


AUTOMATICO = "automatico"


def estatus_automatico(datos):
    """Ya entregada (tiene fecha de fabricación en el consolidado) = Refundida; si no, Retenida."""
    return "Refundida" if datos and datos.get("entrega") else "Retenida"


def agregar_varias(ordenes, estatus, usuario, ip):
    """Registra varias órdenes en una sola transacción; devuelve sus ids. Con estatus "automatico" cada orden queda
    Refundida si ya se entregó o Retenida si no (En reproceso se escoge a mano)."""
    det = _detalle(ordenes) if estatus == AUTOMATICO else {}
    ahora, ids = db.ahora(), []
    with db.transaccion() as cur:
        for orden in ordenes:
            e = estatus_automatico(det.get(orden)) if estatus == AUTOMATICO else estatus
            cur.execute("""INSERT INTO cesar.aceros_retenidas_piso (orden, fecha, estatus, creado, usuario, ip)
                           OUTPUT INSERTED.id VALUES (?, ?, ?, ?, ?, ?)""", orden, ahora.date(), e, ahora, usuario, ip)
            ids.append(cur.fetchone()[0])
    return ids


def agregar(orden, estatus, usuario, ip):
    ahora = db.ahora()
    with db.transaccion() as cur:
        cur.execute("""INSERT INTO cesar.aceros_retenidas_piso (orden, fecha, estatus, creado, usuario, ip)
                       OUTPUT INSERTED.id VALUES (?, ?, ?, ?, ?, ?)""", orden, ahora.date(), estatus, ahora, usuario, ip)
        return cur.fetchone()[0]


def actualizar(id_, estatus, usuario):
    with db.transaccion() as cur:
        cur.execute("UPDATE cesar.aceros_retenidas_piso SET estatus = ?, actualizado = ?, usuario = ? WHERE id = ?",
                    estatus, db.ahora(), usuario, id_)
        return cur.rowcount > 0


def borrar(id_):
    with db.transaccion() as cur:
        cur.execute("DELETE FROM cesar.aceros_retenidas_piso WHERE id = ?", id_)
        return cur.rowcount > 0
