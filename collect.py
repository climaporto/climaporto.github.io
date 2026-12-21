#!/usr/bin/env python3
"""Descarga los datos de la estación N009 (SAIH Miño-Sil) y los guarda en la carpeta data/.

Genera dos archivos:
  data/saih.json    -> mediciones cada 15 minutos de los últimos 45 días (5 señales)
  data/diario.json  -> resumen de cada día completo (media, máxima, mínima y lluvia); se acumula para siempre

Pensado para ejecutarse una vez por hora. No hagas más peticiones de las necesarias:
es un servicio público de la Confederación Hidrográfica del Miño-Sil.
"""
import html
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

BASE = "https://saih.chminosil.es/index.php?url="
SENALES = {
    "AITEMEX": "Temperatura",
    "ACPA24H": "Lluvia acumulada 24 h",
    "ACPA01H": "Lluvia última hora",
    "AINRIO1": "Nivel del río",
    "ACQRIO1": "Caudal del río",
}
DIAS_A_GUARDAR = 45
DATA = Path("data")
DATA.mkdir(exist_ok=True)
CABECERAS = {"User-Agent": "Mozilla/5.0 (compatible; EstacionPorto/1.0; uso personal, 1 consulta por hora)"}


def descargar(codigo):
    """Entra en la ficha (para recibir la cookie de sesión) y pide el Excel de esa señal."""
    s = requests.Session()
    s.headers.update(CABECERAS)
    ficha = f"{BASE}/datos/graficas_numeros/tag:N009_{codigo}/historia:0"
    s.get(ficha, timeout=40)
    time.sleep(2)
    r = s.post(
        f"{BASE}/datos/excel/tag:N009_{codigo}/historia:0",
        headers={"Referer": ficha, "Origin": "https://saih.chminosil.es"},
        data={},
        timeout=60,
    )
    texto = r.content.decode("utf-8", errors="replace")
    if "<table" not in texto.lower():
        raise RuntimeError(
            f"{codigo}: la web no devolvió una tabla (HTTP {r.status_code}, {len(texto)} caracteres). "
            f"Cabeceras: {dict(r.headers)}. Inicio de la respuesta: {texto[:300]!r}"
        )
    return texto


def interpretar(texto):
    pts, unidad = {}, None
    for fila in re.findall(r"<tr[^>]*>(.*?)</tr>", texto, re.S | re.I):
        celdas = [
            html.unescape(re.sub(r"<[^>]+>", "", c)).replace("\xa0", " ").strip()
            for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", fila, re.S | re.I)
        ]
        if len(celdas) < 2:
            continue
        m = re.match(r"^(\d\d)/(\d\d)/(\d{4}) (\d\d):(\d\d)$", celdas[0])
        if m:
            d, mo, y, hh, mm = m.groups()
            try:
                v = float(celdas[1].replace(",", "."))
            except ValueError:
                v = None
            pts[f"{y}-{mo}-{d} {hh}:{mm}"] = v
        elif celdas[0].lower().startswith("unidad"):
            unidad = celdas[1]
    return pts, unidad


def cargar(ruta, defecto):
    try:
        return json.loads(Path(ruta).read_text(encoding="utf-8"))
    except Exception:
        return defecto


def main():
    previo = cargar(DATA / "saih.json", {"senales": {}})
    senales = previo.get("senales", {})
    fallos = 0
    for codigo, nombre in SENALES.items():
        try:
            pts, unidad = interpretar(descargar(codigo))
            if not pts:
                raise RuntimeError(f"{codigo}: la tabla no tiene mediciones")
            actual = senales.get(codigo, {"nombre": nombre, "unidad": unidad or "", "pts": {}})
            for k, v in pts.items():
                if v is not None or actual["pts"].get(k) is None:
                    actual["pts"][k] = v
            if unidad:
                actual["unidad"] = unidad
            senales[codigo] = actual
            print(f"OK {codigo}: {len(pts)} mediciones, de {min(pts)} a {max(pts)}")
        except Exception as e:  # noqa: BLE001
            fallos += 1
            print(f"ERROR {e}", file=sys.stderr)
        time.sleep(3)

    if fallos == len(SENALES):
        sys.exit("No se ha podido descargar ninguna señal. Revisa el mensaje de error de arriba.")

    # Recortar a los últimos días
    for s in senales.values():
        if s["pts"]:
            ultimo = datetime.strptime(max(s["pts"]), "%Y-%m-%d %H:%M")
            corte = (ultimo - timedelta(days=DIAS_A_GUARDAR)).strftime("%Y-%m-%d %H:%M")
            s["pts"] = dict(sorted((k, v) for k, v in s["pts"].items() if k >= corte))

    salida = {"actualizado": datetime.now(timezone.utc).isoformat(timespec="seconds"), "senales": senales}
    (DATA / "saih.json").write_text(json.dumps(salida, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    # Resumen diario de los días completos (≥ 72 mediciones de temperatura y lluvia 24 h cercana a las 00:00 del día siguiente)
    diario = cargar(DATA / "diario.json", {})
    temp = senales.get("AITEMEX", {}).get("pts", {})
    r24 = senales.get("ACPA24H", {}).get("pts", {})
    por_dia = {}
    for k, v in temp.items():
        if v is not None:
            por_dia.setdefault(k[:10], []).append(v)

    for dia, vals in por_dia.items():
        if len(vals) < 72:  # Al menos 18 horas de datos válidos (antes exigía 90)
            continue
        sig_dt = datetime.strptime(dia, "%Y-%m-%d") + timedelta(days=1)
        # Busca el acumulado 24 h a las 00:00; si falta, prueba 23:45, 00:15 o 23:30
        candidatos = [
            sig_dt.strftime("%Y-%m-%d %H:%M"),
            (sig_dt - timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M"),
            (sig_dt + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M"),
            (sig_dt - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M"),
        ]
        lluvia = next((r24[c] for c in candidatos if r24.get(c) is not None), None)
        if lluvia is None:
            continue
        diario[dia] = [round(sum(vals) / len(vals), 2), max(vals), min(vals), lluvia]

    (DATA / "diario.json").write_text(
        json.dumps(dict(sorted(diario.items())), separators=(",", ":")), encoding="utf-8"
    )
    print(f"Resumen diario: {len(diario)} días guardados")


if __name__ == "__main__":
    main()
