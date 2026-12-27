"""Tarifas fechadas de las páginas de ruta de Iberia, Volotea y easyJet."""

from __future__ import annotations

import json
import math
import re
from datetime import date, datetime
from html import unescape

_PRECIOS = re.compile(r'<script\b[^>]*\bid="__PREFETCHED_DATA__"[^>]*>(.*?)</script>', re.DOTALL)
_DOS_PERSONAS = "por persona y en base a dos personas que viajan en la misma reserva"
_DIA = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")


def easyjet(html: str, origen: str, destino: str, ahora: datetime) -> list[dict]:
    """Un billete para dos adultos. Cada sentido se cotiza como salida independiente."""
    m = _PRECIOS.search(html)
    if not m or _DOS_PERSONAS not in html:
        raise ValueError("easyJet sin calendario o sin confirmar el precio para dos personas")
    # Es la clave de la tabla incrustada en la página, no otra petición.
    clave = ("/api/routepricing/v3/searchfares/GetLowestDailyFares"
             f"?departureAirport={origen}&arrivalAirport={destino}&currency=EUR")
    filas = json.loads(m[1]).get(clave)
    if not isinstance(filas, list):
        raise ValueError("easyJet sin calendario en euros para esta ruta")
    salidas = {}
    for f in filas:
        if (not isinstance(f, dict) or f.get("serviceError") or not f.get("flightNumber")
                or f.get("departureAirport") != origen or f.get("arrivalAirport") != destino):
            continue
        # returnPrice no identifica ningún vuelo en la dirección contraria.
        importe = f.get("outboundPrice")
        dia, fin = f.get("departureDateTime"), f.get("arrivalDateTime")
        if (not isinstance(importe, (float, int)) or isinstance(importe, bool)
                or not math.isfinite(importe) or importe <= 0
                or not isinstance(dia, str) or not _DIA.fullmatch(dia)
                or not isinstance(fin, str) or not _DIA.fullmatch(fin)):
            continue
        try:
            salida, llegada = datetime.fromisoformat(dia), datetime.fromisoformat(fin)
        except ValueError:
            continue
        if salida.date() <= ahora.date() or (llegada.date() - salida.date()).days not in (0, 1):
            continue
        fecha = salida.date().isoformat()
        precio = round(importe * 2, 2)
        if precio > 0 and math.isfinite(precio) and (
            fecha not in salidas or precio < salidas[fecha]["precio"]
        ):
            salidas[fecha] = {
                "ida": fecha, "vuelta": "", "precio": precio, "visto": ahora.isoformat(timespec="seconds"),
                "salida": salida.strftime("%H:%M"), "llegada": llegada.strftime("%H:%M"),
                "fecha_llegada": llegada.date().isoformat(),
            }
    return list(salidas.values())


_FICHA = re.compile(
    r'<article\b[^>]*>((?:(?!</article>).)*)</article>\s*'
    r'<script\b[^>]*type="application/ld\+json"[^>]*>(.*?)</script>',
    re.DOTALL,
)
_IATA = re.compile(r'<span class="iata"[^>]*>\s*([A-Z]{3})\s*</span>')
_FECHA = re.compile(r'__content-dates--(start|end)">\s*(\d{4}-\d{2}-\d{2})\s*</span>')
_PRECIO = re.compile(r'__content-price[^"]*">\s*(\d+(?:,\d{2})?)\s*€\s*</p>')


def iberia(html: str, origen: str, destino: str, ahora: datetime) -> list[dict]:
    """La ficha da las fechas y el bloque de datos adjunto confirma el importe y los aeropuertos."""
    for ficha, datos in _FICHA.findall(html):
        if _IATA.findall(ficha) != [origen, destino] or "Vuelos ida y vuelta desde" not in ficha:
            continue
        precio = _PRECIO.search(unescape(ficha))
        fechas = dict(_FECHA.findall(ficha))
        if not precio or fechas.keys() != {"start", "end"}:
            continue
        try:
            vuelo = json.loads(datos)
            oferta = vuelo["offers"]
            ida, vuelta = date.fromisoformat(fechas["start"]), date.fromisoformat(fechas["end"])
            total = float(precio[1].replace(",", "."))
            if (vuelo["@type"] != "Flight" or vuelo["seller"]["iataCode"] != "IB"
                    or vuelo["departureAirport"]["iataCode"] != origen
                    or vuelo["arrivalAirport"]["iataCode"] != destino
                    or oferta["@type"] != "Offer" or oferta["priceCurrency"] not in ("€", "EUR")
                    or not math.isfinite(total) or total <= 0 or isinstance(oferta["price"], bool)
                    or float(oferta["price"]) != total):
                continue
        except (ValueError, KeyError, TypeError, OverflowError):
            continue
        if ida <= ahora.date() or vuelta <= ida:
            return []
        return [{"ida": ida.isoformat(), "vuelta": vuelta.isoformat(), "precio": total,
                 "visto": ahora.isoformat(timespec="seconds")}]
    raise ValueError("Iberia sin una tarifa verificable para la ruta")


_PRODUCTO = re.compile(r'<script\b[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.DOTALL)
_TITULO = re.compile(r"<title>VOLOTEA [^<]+ desde solo (\d+,\d{2}) €</title>")


def volotea(html: str, origen: str, destino: str, ahora: datetime) -> list[dict]:
    """Solo una tarifa de ida si el precio anunciado corresponde a un vuelo concreto."""
    titulo = _TITULO.search(unescape(html))
    if not titulo or "Precios solo ida, tasas incluidas" not in html:
        raise ValueError("Volotea sin confirmar la tarifa de solo ida")
    for producto in _PRODUCTO.findall(html):
        try:
            oferta, = json.loads(producto)["offers"]
            vuelo = oferta["itemOffered"]
            ruta = [p["iataCode"] for p in vuelo["itinerary"] if p["@type"] == "Airport"]
            precio = oferta["lowPrice"]
            if (oferta["@type"] != "AggregateOffer" or oferta["priceCurrency"] != "EUR"
                    or vuelo["@type"] != "Flight" or vuelo["provider"]["iataCode"] != "V7"
                    or ruta != [origen, destino] or len(vuelo["itinerary"]) != 2
                    or isinstance(precio, bool) or not math.isfinite(precio) or precio <= 0
                    or precio != float(titulo[1].replace(",", "."))
                    or not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", vuelo["departureTime"])):
                continue
            salida = datetime.fromisoformat(vuelo["departureTime"])
        except (ValueError, KeyError, TypeError, OverflowError):
            continue
        if salida.date() <= ahora.date():
            return []
        return [{"ida": salida.date().isoformat(), "salida": salida.strftime("%H:%M"),
                 "vuelta": "", "precio": precio, "visto": ahora.isoformat(timespec="seconds")}]
    raise ValueError("Volotea sin vuelo fechado para ese precio y ruta")
