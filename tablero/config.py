import os
from pathlib import Path

from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parent.parent
load_dotenv(RAIZ / ".env")


def _env(nombre, defecto=None, obligatorio=False):
    valor = os.environ.get(nombre, defecto)
    if obligatorio and not valor:
        raise RuntimeError(f"Falta la variable {nombre} en el archivo .env")
    return valor


DB_SERVER = _env("DB_SERVER", "agpcolombia.database.windows.net")
DB_NAME = _env("DB_NAME", "AGP_Ingenieria")
DB_USER = _env("DB_USER", obligatorio=True)
DB_PASSWORD = _env("DB_PASSWORD", obligatorio=True)
DB_DRIVER = _env("DB_DRIVER", "ODBC Driver 18 for SQL Server")

# SmartFactory (red de planta, solo lectura): plan de hornos de SmartBending y cargues reales.
# Si no se llena, la pestaña Plan de hornos queda pendiente de conectar y el resto del tablero sigue igual.
SMART_DB_SERVER = _env("SMART_DB_SERVER", "")
SMART_DB_NAME = _env("SMART_DB_NAME", "")
SMART_DB_USER = _env("SMART_DB_USER", "")
SMART_DB_PASSWORD = _env("SMART_DB_PASSWORD", "")
SMARTBENDING_API_URL = _env("SMARTBENDING_API_URL", "http://192.168.2.112:8200/api")

HOST = _env("HOST", "0.0.0.0")
PUERTO = int(_env("PUERTO", "8050"))
CLAVE_EDICION = _env("CLAVE_EDICION", "")
SEGUNDOS_REVISION = int(_env("SEGUNDOS_REVISION", "60"))

CARPETA_LOGS = RAIZ / "logs"
CARPETA_WEB = RAIZ / "web"


def raices_onedrive():
    vistas, salida = set(), []
    for c in (os.environ.get("OneDriveCommercial"), os.environ.get("OneDrive"),
              Path.home() / "OneDrive - AGP GROUP"):
        if c and Path(c).is_dir() and str(Path(c).resolve()).lower() not in vistas:
            vistas.add(str(Path(c).resolve()).lower())
            salida.append(Path(c))
    return salida


# Cada fuente se busca primero en la ruta del .env; si no está, por nombre dentro de OneDrive,
# prefiriendo las carpetas que suenan a la biblioteca de SharePoint donde vive el original.
FUENTES = {
    "consolidado": {
        "variable": "RUTA_CONSOLIDADO",
        "archivo": "Consolidado inventario de aceros.xlsx",
        "pistas": ["Fulll kit de aceros", "Full kit de aceros", "Aceros"],
    },
    "pedidos": {
        "variable": "RUTA_PEDIDOS",
        "archivo": "Control de pedidos.xlsx",
        "pistas": ["Fulll kit de aceros", "Full kit de aceros", "Aceros"],
    },
    "x5": {
        "variable": "RUTA_X5",
        "archivo": "Inventario Aceros X5.xlsx",
        "pistas": ["Tecnico de Herramentales", "Fulll kit de aceros", "Aceros"],
    },
    "fila_moldes": {
        "variable": "RUTA_FILA_MOLDES",
        "archivo": "Fila de moldes.xlsx",
        "pistas": ["Full kit", "Herramentales"],
        # desde el 2026-12-03 se edita en el sitio "Colaboración Ingeniería Perú-Colombia": esa copia gana a la vieja
        "prefiere": ["Colaboraci", "Per-Colombia", "Perú-Colombia", "Peru-Colombia"],
    },
    "vitrojet": {
        "variable": "RUTA_VITROJET",
        "archivo": "INVENTARIO VITROJET.xlsx",
        "pistas": ["Herramentales de serigrafia"],
    },
    "pasta_plata": {
        "variable": "RUTA_PASTA_PLATA",
        "archivo": "Archivos Pasta de PLata.xlsx",
        "pistas": ["Herramentales de serigrafia"],
    },
    "indicadores_diarios": {
        "variable": "RUTA_INDICADORES_DIARIOS",
        "archivo": "Indicadores diarios.xlsx",
        "pistas": ["Indicadores Generales Herramentales"],
    },
}

# Fuentes que ya no son un Excel: se leen de otra app/base con un lector propio (sin archivo ni ruta en OneDrive).
# Los indicadores de Logos los publica la app Herramienta Logos (herramienta_logos) en el esquema HRRM de esta base.
FUENTES_BD = {"logos": "Herramienta Logos (app)"}

# El Excel consolidado de aceros va a morir (CEREBRO: Consolidado_Excel_Temporal). Interruptor:
#   EXCEL  = se lee el Excel (como siempre)
#   SOMBRA = se lee el Excel y cada 10 min se compara con la vista de la base (diferencias al final del tablero)
#   BD     = se lee la vista; si falla, no existe o trae muchas menos filas, se vuelve solo al Excel y se avisa
FUENTE_CONSOLIDADO = (_env("FUENTE_CONSOLIDADO", "EXCEL") or "EXCEL").strip().upper()
VISTA_CONSOLIDADO = _env("VISTA_CONSOLIDADO", "ASIGFEC.VW_CONSOLIDADO")
VISTA_CONSOLIDADO_RECHAZOS = _env("VISTA_CONSOLIDADO_RECHAZOS", "ASIGFEC.VW_CONSOLIDADO_RECHAZOS")

CARPETAS_IGNORADAS = {"archivos de chat de microsoft teams", "papelera", "$recycle.bin"}


def ruta_fuente(clave):
    f = FUENTES[clave]
    explicita = os.environ.get(f["variable"])
    if explicita:
        return Path(explicita)
    # Primero los accesos directos/sincronizaciones de SharePoint (Shortcuts, "GRP - ..."), y solo si no
    # aparece ahí se busca en todo OneDrive: así nunca gana una copia vieja que alguien bajó a otra carpeta.
    for raices in (_raices_sharepoint(), raices_onedrive()):
        candidatos = []
        for raiz in raices:
            for ruta in _buscar(raiz, f["archivo"], profundidad=5):
                texto = str(ruta).lower()
                puntaje = sum(1 for p in f["pistas"] if p.lower() in texto) + \
                    10 * any(p.lower() in texto for p in f.get("prefiere", []))
                candidatos.append((puntaje, ruta.stat().st_mtime, ruta))
        if candidatos:
            candidatos.sort(key=lambda c: (c[0], c[1]), reverse=True)
            return candidatos[0][2]
    return None


def _raices_sharepoint():
    salida = []
    for raiz in raices_onedrive():
        for hijo in [raiz / "Shortcuts", *sorted(raiz.glob("GRP - *"))]:
            if hijo.is_dir():
                salida.append(hijo)
    return salida


def _buscar(raiz, nombre, profundidad):
    try:
        for hijo in raiz.iterdir():
            if hijo.name.lower() in CARPETAS_IGNORADAS:
                continue
            if hijo.is_file() and hijo.name.lower() == nombre.lower():
                yield hijo
            elif hijo.is_dir() and profundidad > 0 and not hijo.name.startswith("."):
                yield from _buscar(hijo, nombre, profundidad - 1)
    except (PermissionError, OSError):
        return
