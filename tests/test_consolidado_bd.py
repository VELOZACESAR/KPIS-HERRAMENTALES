import datetime as dt
import unittest
from unittest import mock

from tablero import config, fuentes  # fuentes primero: arma LECTORES y evita el ciclo de importación
from tablero import fuentes_consolidado_bd as fc
from tablero import ingesta

FILA_VISTA = {"Fila": 7, "Orden": 11291277, "Zhal": "600123", "Acero": "A-01", "Vehiculo": "BMW X5", "Pieza": "AC",
              "Corte": "4410", "Material": "Bohler2mm", "EntregaProduccion": dt.date(2026, 11, 19),
              "PuestoTrabajo": "03SERIG", "FechaFabricacion": dt.datetime(2026, 11, 19, 10, 5), "Operario": " Stif ",
              "FechaEnvioPlanta": dt.datetime(2026, 11, 2, 8, 0), "ActualizadoEn": dt.datetime(2026, 11, 30, 9, 0)}
FILA_RECHAZO = {"Orden": "11291277", "Zhal": "600123", "Fecha": dt.date(2026, 11, 20), "Plano": "P-1"}


def consultar_vistas(sql, *params):
    if config.VISTA_CONSOLIDADO_RECHAZOS in sql:
        return [dict(FILA_RECHAZO)]
    if config.VISTA_CONSOLIDADO in sql:
        return [dict(FILA_VISTA)]
    return []


class ConsolidadoDesdeLaBase(unittest.TestCase):
    """Cuando muera el Excel consolidado, Aceros se llena desde las vistas del Planificador con las mismas columnas."""

    def setUp(self):
        fc._cache_bd.update(marca=None, resultado=None)
        for nombre, valor in (("_marca", None), ("_excel", None), ("_existe", True)):
            p = mock.patch.object(fc, nombre, return_value=valor)
            p.start()
            self.addCleanup(p.stop)

    def test_tabla_espejo_filtra_inactivos_y_completa_con_el_excel(self):
        espejo = [dict(FILA_VISTA, Activo=True, Entrega=FILA_VISTA["EntregaProduccion"]),
                  dict(FILA_VISTA, Fila=8, Orden=999, Activo=False)]
        for f in espejo:
            del f["EntregaProduccion"], f["PuestoTrabajo"]
        excel = {"por_llave": {("11291277", "600123", 1): {c: None for c in fc.COMPLEMENTO} | {"puesto_trabajo": "02CNC"}},
                 "rechazos": [(5, "11291277", None, "600123", "A-01", None, "P-9", dt.date(2026, 11, 21))]}
        with mock.patch.object(fc.db, "consultar", return_value=espejo), \
                mock.patch.object(fc, "_existe", return_value=False), mock.patch.object(fc, "_excel", return_value=excel):
            tablas, _ = fc.leer_consolidado_bd()
        cols, filas = tablas["cesar.aceros_consolidado"]
        self.assertEqual(len(filas), 1)
        f = dict(zip(cols, filas[0]))
        self.assertEqual((f["entrega_produccion"], f["puesto_trabajo"]), (dt.date(2026, 11, 19), "02CNC"))
        self.assertEqual(tablas["cesar.aceros_rechazos"][1], excel["rechazos"])

    def test_mapea_la_vista_a_las_mismas_columnas_del_excel(self):
        with mock.patch.object(fc.db, "consultar", side_effect=consultar_vistas):
            tablas, extra = fc.leer_consolidado_bd()
        cols, filas = tablas["cesar.aceros_consolidado"]
        self.assertEqual(cols, fuentes.COLUMNAS_CONSOLIDADO)
        f = dict(zip(cols, filas[0]))
        self.assertEqual(f["fila"], 7)
        self.assertEqual(f["orden"], "11291277")
        self.assertEqual(f["fecha_fabricacion"], dt.date(2026, 11, 19))
        self.assertEqual(f["operario"], "Stif")
        self.assertEqual(f["puesto_trabajo"], "03SERIG")
        self.assertIsNone(f["pedido_sap"])
        r = dict(zip(tablas["cesar.aceros_rechazos"][0], tablas["cesar.aceros_rechazos"][1][0]))
        self.assertEqual((r["orden"], r["fecha"], r["plano"]), ("11291277", dt.date(2026, 11, 20), "P-1"))
        self.assertEqual(extra["modificado"], dt.datetime(2026, 11, 30, 9, 0))
        self.assertEqual(len(extra["huella"]), 64)

    def test_vista_sin_columna_obligatoria_falla_claro(self):
        def consultar(sql, *params):
            return [{k: v for k, v in FILA_VISTA.items() if k != "Operario"}]
        with mock.patch.object(fc.db, "consultar", side_effect=consultar):
            with self.assertRaisesRegex(ValueError, "operario"):
                fc.leer_consolidado_bd()

    def test_nombre_de_vista_invalido_no_llega_al_sql(self):
        with self.assertRaises(ValueError):
            fc._vista("ASIGFEC.VW; DROP TABLE x")


class InterruptorConsolidado(unittest.TestCase):
    def _ingestor(self):
        ing = ingesta.Ingestor()
        ing._ultimo_ok = lambda fuente: {"sha256": "viejo", "filas": 6000}
        return ing

    def test_modo_bd_con_la_vista_caida_usa_el_excel(self):
        ing = self._ingestor()
        with mock.patch.object(config, "FUENTE_CONSOLIDADO", "BD"), \
                mock.patch.object(ingesta, "leer_consolidado_bd", side_effect=RuntimeError("no existe la vista")), \
                mock.patch.object(ing, "_ruta", return_value=None), \
                mock.patch.object(ing, "_registrar_error") as registrar:
            ing._revisar_fuente("consolidado", False)
        self.assertIn("no existe la vista", ing.estado["consolidado"]["respaldo"])
        # la falla de la vista no se registra como error de la fuente: el error que queda es el del Excel (aquí no hay)
        self.assertTrue(all("vista" not in str(c.args[3]) for c in registrar.call_args_list))
        self.assertEqual(ing.info_consolidado()["respaldo"], ing.estado["consolidado"]["respaldo"])

    def test_modo_bd_no_carga_una_vista_que_trae_mucho_menos(self):
        ing = self._ingestor()
        poco = ({"cesar.aceros_consolidado": (fuentes.COLUMNAS_CONSOLIDADO, [(1,) * 22] * 10),
                 "cesar.aceros_rechazos": (fuentes.COLUMNAS_RECHAZOS, [])}, {"huella": "nueva"})
        with mock.patch.object(config, "FUENTE_CONSOLIDADO", "BD"), \
                mock.patch.object(ingesta, "leer_consolidado_bd", return_value=poco), \
                mock.patch.object(ing, "_cargar") as cargar, \
                mock.patch.object(ing, "_ruta", return_value=None), \
                mock.patch.object(ing, "_registrar_error"):
            ing._revisar_fuente("consolidado", False)
        cargar.assert_not_called()
        self.assertIn("10 filas", ing.estado["consolidado"]["respaldo"])

    def test_modo_bd_carga_la_vista_y_no_toca_el_excel(self):
        ing = self._ingestor()
        datos = ({"cesar.aceros_consolidado": (fuentes.COLUMNAS_CONSOLIDADO, [(1,) * 22] * 6000),
                  "cesar.aceros_rechazos": (fuentes.COLUMNAS_RECHAZOS, [])}, {"huella": "nueva"})
        with mock.patch.object(config, "FUENTE_CONSOLIDADO", "BD"), \
                mock.patch.object(ingesta, "leer_consolidado_bd", return_value=datos), \
                mock.patch.object(ing, "_cargar") as cargar, \
                mock.patch.object(ing, "_ruta") as ruta:
            self.assertTrue(ing._revisar_fuente("consolidado", False))
        cargar.assert_called_once()
        self.assertEqual(cargar.call_args.args[1], config.VISTA_CONSOLIDADO)
        ruta.assert_not_called()
        self.assertIsNone(ing.estado["consolidado"]["respaldo"])


class Sombra(unittest.TestCase):
    def test_compara_fila_a_fila(self):
        cols = fuentes.COLUMNAS_CONSOLIDADO
        base = dict(zip(cols, [None] * len(cols)), orden="1", zhal="Z", operario="Stif",
                    entrega_produccion=dt.date(2026, 11, 19))
        excel = [dict(base), dict(base, orden="2")]
        bd = [dict(base, operario="Otro")]
        tablas = ({"cesar.aceros_consolidado": (cols, [tuple(f[c] for c in cols) for f in bd]),
                   "cesar.aceros_rechazos": (fuentes.COLUMNAS_RECHAZOS, [])}, {})

        def consultar(sql, *params):
            return [{"n": 3}] if "COUNT" in sql else excel
        with mock.patch.object(fc, "leer_consolidado_bd", return_value=tablas), \
                mock.patch.object(fc.db, "consultar", side_effect=consultar):
            s = fc.comparar_sombra()
        self.assertEqual((s["filas_excel"], s["filas_bd"], s["solo_excel"], s["solo_bd"]), (2, 1, 1, 0))
        self.assertEqual(s["distintos"], {"operario": 1})
        self.assertFalse(s["cuadra"])
        self.assertEqual(s["rechazos_excel"], 3)


if __name__ == "__main__":
    unittest.main()
