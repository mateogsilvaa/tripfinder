"""Calendarios de ruta. Las respuestas son mínimas, locales y con reloj conocido."""

import json
from datetime import UTC, date, datetime, timedelta

import pytest
import requests

from tripfinder import cache, cli, util
from tripfinder.config import Route
from tripfinder.providers import calendarios as c
from tripfinder.store import Store

AHORA = datetime(2027, 1, 15, 11, 0, tzinfo=UTC)
RUTA = Route(origin="MAD", origin_name="Madrid")


def tarifa(dia="2027-02-18", vuelta="2027-02-21", cia="TP", desde="MAD", hasta="LIS", precio=93.21):
    return {
        "airline": {"iataCode": cia},
        "journeyType": "ROUND_TRIP" if vuelta else "ONE_WAY",
        "departureDate": dia,
        "returnDate": vuelta,
        "searchDate": (AHORA - timedelta(hours=2)).isoformat(),
        "priceSpecification": {"totalPrice": precio, "currencyCode": "EUR"},
        "outboundFlight": {
            "departureAirportIataCode": desde,
            "arrivalAirportIataCode": hasta,
            "fareClass": "ECONOMY",
        },
        "inboundFlight": {"fareClass": "ECONOMY"} if vuelta else None,
    }


def pagina(*filas, tenant="tp", histograma="dailyHistogram"):
    inicial = {histograma: list(filas)}
    datos = {
        "ignorado": {"cmpConfig": {"settings": []}},
        "modulo": {"cmpConfig": {"settings": {"initialState": inicial}}},
    }
    props = {"tenant": tenant, "apolloState": {"data": datos}}
    cuerpo = json.dumps({"props": {"pageProps": props}})
    return f'<script type="application/json" id="__NEXT_DATA__">{cuerpo}</script>'


@pytest.fixture
def proveedor(tmp_path, monkeypatch):
    class Reloj(datetime):
        @classmethod
        def now(cls, tz=None):
            return AHORA

    monkeypatch.setattr(c, "datetime", Reloj)
    monkeypatch.setattr(cache, "RAIZ", tmp_path / "cache")
    return c.CalendariosProvider({"adults": 1, "currency": "EUR"})


@pytest.mark.parametrize("histograma", ["monthlyHistogram", "dailyHistogram", "seoDailyHistogram"])
def test_conserva_el_precio_mas_reciente_entre_modulos_y_dias_rotos(histograma):
    viejo = tarifa(precio=65)
    reciente = {**tarifa(precio=71), "searchDate": AHORA.isoformat()}
    html = pagina(None, {}, {"outboundFlight": 3}, reciente, viejo, histograma=histograma)
    [t] = c.leer_calendario(html, "TP", "MAD", "LIS", False, AHORA)
    assert (t["precio"], t["ida"], t["vuelta"]) == (71, "2027-02-18", "2027-02-21")


@pytest.mark.parametrize("cambios", [
    {"redemption": True},
    {"promoCode": "BONO"},
    {"airline": {"iataCode": "AT"}},
    {"journeyType": "ONE_WAY"},
    {"isPastDay": True},
    {"departureDate": "2027-01-14"},
    {"returnDate": "2027-02-18"},
    {"searchDate": "2027-01-12T10:00:00Z"},
    {"searchDate": "2027-01-16T10:00:00Z"},
    {"searchDate": "2027-01-15T10:00:00"},
    {"priceSpecification": {"currencyCode": "USD", "totalPrice": 15}},
    {"priceSpecification": {"currencyCode": "EUR", "totalPrice": -10}},
    {"priceSpecification": {"currencyCode": "EUR", "totalPrice": "nan"}},
    {"priceSpecification": {"currencyCode": "EUR", "totalPrice": True}},
    {"outboundFlight": {**tarifa()["outboundFlight"], "arrivalAirportIataCode": "OPO"}},
    {"inboundFlight": {"fareClass": "BUSINESS"}},
    {"inboundFlight": {"fareClass": "ECONOMY", "arrivalAirportIataCode": "BCN"}},
])
def test_descarta_fechas_precios_y_trayectos_no_comparables(cambios):
    html = pagina({**tarifa(), **cambios})
    assert not c.leer_calendario(html, "TP", "MAD", "LIS", False, AHORA)


def test_un_corte_de_red_no_pierde_el_calendario_entero(proveedor, monkeypatch):
    intentos = []
    pausas = []

    def consultar(url, **kwargs):
        intentos.append(url)
        if len(intentos) == 1:
            raise requests.ConnectionError("conexión interrumpida")
        respuesta = requests.Response()
        respuesta.status_code = 200
        respuesta._content = pagina(tarifa()).encode()
        return respuesta

    monkeypatch.setattr(util.requests, "get", consultar)
    monkeypatch.setattr(util, "throttle", lambda clave, segundos: pausas.append((clave, segundos)))
    monkeypatch.setattr(util.time, "sleep", lambda segundos: None)
    pares = [(date(2027, 2, 18), date(2027, 2, 21))]
    [o] = proveedor.buscar_fechas(RUTA, ["LIS"], pares)
    assert o.price == 93.21 and not proveedor.errores
    assert intentos == [o.deep_link, o.deep_link]
    assert pausas == [("cal-TP", 4), ("cal-TP", 4)]


@pytest.mark.parametrize("html", ["<html>portada</html>", pagina(tenant="bt"), pagina(histograma="nuevo")])
def test_calendario_desconocido_no_se_guarda_como_ruta_vacia(proveedor, monkeypatch, html):
    respuestas = iter([html, pagina(tarifa())])
    monkeypatch.setattr(c, "get_text", lambda *a, **k: next(respuestas))
    pares = [(date(2027, 2, 18), date(2027, 2, 21))]
    assert not proveedor.buscar_fechas(RUTA, ["LIS"], pares)
    assert len(proveedor.errores) == 1
    [o] = proveedor.buscar_fechas(RUTA, ["LIS"], pares)
    assert o.price == 93.21
    assert o.price_out is None and o.price_back is None and o.stops is None
    assert o.airline == "TAP Air Portugal" and not o.deep_link_back
    assert proveedor.buscar_fechas(RUTA, ["LIS"], pares) == [o]
    assert proveedor.stats["consultas"] == 2 and proveedor.stats["repetidas"] == 1


def test_dos_tarifas_de_solo_ida_y_un_tramo_sin_pareja(proveedor, monkeypatch, tmp_path):
    ida = tarifa(vuelta=None, cia="A3", hasta="ATH", precio=59)
    regreso = tarifa("2027-02-21", None, "A3", "ATH", "MAD", 45.9)
    huerfana = {**ida, "departureDate": "2027-02-23"}
    respuestas = iter([pagina(ida, huerfana, tenant="a3"), pagina(regreso, tenant="a3")])
    monkeypatch.setattr(c, "get_text", lambda *a, **k: next(respuestas))
    pares = [(date(2027, 2, 18), date(2027, 2, 21)), (date(2027, 2, 23), date(2027, 2, 25))]
    [o] = proveedor.buscar_fechas(RUTA, ["ATH"], pares)
    assert (o.price, o.price_out, o.price_back, o.nights) == (104.9, 59, 45.9, 3)
    assert "madrid-a-atenas" in o.deep_link and "atenas-a-madrid" in o.deep_link_back
    assert len(proveedor.sueltos) == 3 and o.stops is None
    assert o.found_at == (AHORA - timedelta(hours=2)).isoformat()
    store = Store(tmp_path / "data")
    store.save_tablon("MAD", "Madrid", cli._dedupe([o]))
    [guardada] = store.load_tablon("MAD")
    assert guardada.stops is None and guardada.deep_link_back == o.deep_link_back


def test_no_extrapola_precio_a_grupos_ni_consulta_otras_monedas(proveedor, monkeypatch):
    monkeypatch.setattr(c, "get_text", lambda *a, **k: pytest.fail("No debe hacer una petición"))
    assert not proveedor.buscar_fechas(RUTA, ["LIS"], [])
    assert not proveedor.buscar_fechas(RUTA, ["BUD"])
    assert not c.CalendariosProvider({"adults": 2}).search(RUTA)
    assert not c.CalendariosProvider({"currency": "USD"}).search(RUTA)


def test_una_cache_corrupta_o_caducada_se_recupera(proveedor, monkeypatch):
    antiguas = iter([[{"precio": 99}], [{"visto": "2027-01-10T12:00:00Z", "ida": "2027-02-18"}]])
    monkeypatch.setattr(cache, "leer", lambda _: next(antiguas))
    monkeypatch.setattr(c, "get_text", lambda *a, **k: pagina(tarifa()))
    for _ in range(2):
        [t] = proveedor._pedir("https://example.com", "TP", "MAD", "LIS", False)
        assert t["precio"] == 93.21
    assert proveedor.stats["consultas"] == 2


@pytest.mark.parametrize(("origen", "destinos"), [
    ("MAD", {"LIS", "OPO", "CMN", "RIX", "ATH"}),
    ("BCN", {"LIS", "CMN", "RIX", "ATH"}),
    ("AGP", {"LIS", "CMN", "RIX", "ATH"}),
    ("ALC", {"LIS", "CMN", "RIX"}),
    ("VLC", {"LIS", "CMN"}),
    ("BIO", {"LIS", "CMN"}),
    ("SVQ", {"LIS", "CMN"}),
    ("LPA", {"LIS", "CMN"}),
    ("TFS", {"RIX"}),
    ("PMI", {"LIS"}),
    ("XXX", set()),
])
def test_solo_rutas_con_calendario_de_la_compania(origen, destinos):
    rutas = c.paginas(origen)
    assert {dest for _, dest, _, _ in rutas} == destinos
    for cia, _, ida, vuelta in rutas:
        assert bool(vuelta) == (cia in ("A3", "BT"))
        if origen == "AGP" and cia == "A3":
            assert "m%C3%A1laga" in ida and "m%C3%A1laga" in vuelta
