"""Calendarios de ruta. Las respuestas son mínimas, locales y con reloj conocido."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
import requests

from tripfinder import cache, cli, duraciones, search, util, watch
from tripfinder.config import Config, Route
from tripfinder.mixtos import mezclar
from tripfinder.models import Leg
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


@pytest.fixture
def solo_tap(monkeypatch):
    # En MAD-LIS también vende Iberia. Aislar el calendario que se interrumpe.
    rutas = [r for r in c.paginas("MAD") if r[0] == "TP"]
    monkeypatch.setattr(c, "paginas", lambda origen, adultos: rutas)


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


def test_un_corte_de_red_no_pierde_el_calendario_entero(proveedor, monkeypatch, solo_tap):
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
def test_calendario_desconocido_no_se_guarda_como_ruta_vacia(proveedor, monkeypatch, html, solo_tap):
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
    assert not c.CalendariosProvider({"adults": 2}).buscar_fechas(RUTA, ["ATH", "DUB"])
    assert not c.CalendariosProvider({"adults": 3}).search(RUTA)
    assert not c.CalendariosProvider({"currency": "USD"}).search(RUTA)


def test_una_cache_corrupta_o_caducada_se_recupera(proveedor, monkeypatch):
    antiguas = iter([[{"precio": 99}], [{"visto": "2027-01-10T12:00:00Z", "ida": "2027-02-18"}]])
    monkeypatch.setattr(cache, "leer", lambda k: next(antiguas) if k.startswith("cal:") else None)
    monkeypatch.setattr(c, "get_text", lambda *a, **k: pagina(tarifa()))
    for _ in range(2):
        [t] = proveedor._pedir("https://example.com", "TP", "MAD", "LIS", False)
        assert t["precio"] == 93.21
    assert proveedor.stats["consultas"] == 2


@pytest.mark.parametrize(("origen", "destinos"), [
    ("MAD", {"LIS", "OPO", "CMN", "RIX", "ATH", "DUB", "FNC", "FAO", "PDL", "SKG", "VNO", "TLL",
             "YYZ", "YUL", "RAK", "BCN", "BIO", "ALC", "AGP", "SCQ", "SVQ", "PMI", "LPA", "AMS", "VIE",
             "CPH", "ZRH", "FRA", "MUC", "BRU", "BER", "TNG", "NDR"}),
    ("BCN", {"LIS", "CMN", "RIX", "ATH", "DUB", "FNC", "FAO", "PDL", "SKG", "VNO", "TLL", "YYZ", "YUL", "MAD", "TNG", "NDR"}),
    ("AGP", {"LIS", "CMN", "RIX", "ATH", "DUB", "MAD", "OPO", "FNC", "ORK", "OVD", "BIO"}),
    ("ALC", {"LIS", "CMN", "RIX", "DUB", "MAD", "OVD", "BIO"}),
    ("VLC", {"LIS", "CMN", "MAD", "OPO", "FNC", "FAO", "BIO", "OVD", "LYS", "LIL"}),
    ("BIO", {"LIS", "CMN", "DUB", "MAD", "OPO", "FNC", "TNG", "ATH", "VCE", "ALC", "VLC", "SVQ", "AGP", "BRI", "FLR", "NAP"}),
    ("SVQ", {"LIS", "CMN", "DUB", "MAD", "OVD", "BIO"}),
    ("LPA", {"LIS", "CMN", "DUB", "MAD"}),
    ("TFS", {"RIX", "DUB", "ORK"}),
    ("PMI", {"LIS", "DUB", "MAD"}),
    ("SCQ", {"DUB", "MAD"}),
    ("XXX", set()),
])
def test_solo_rutas_con_calendario_de_la_compania(origen, destinos):
    rutas = c.paginas(origen)
    assert {dest for _, dest, _, _ in rutas} == destinos
    for cia, _, ida, vuelta in rutas:
        assert bool(vuelta) == (cia in ("A3", "BT", "EI", "G9", "V7"))
        if origen == "AGP" and cia == "A3":
            assert "m%C3%A1laga" in ida and "m%C3%A1laga" in vuelta


PARES = [(date(2027, 2, 18), date(2027, 2, 21))]


def _iberia():
    datos = {"@type": "Flight", "seller": {"iataCode": "IB"},
             "departureAirport": {"iataCode": "MAD"}, "arrivalAirport": {"iataCode": "LIS"},
             "offers": {"@type": "Offer", "price": "65.5", "priceCurrency": "€"}}
    return f"""
        <h1>Vuelos desde 9 €</h1>
        <article><span class="iata" style="display:none">MAD</span><span class="iata">LIS</span>
        <span class="x__content-dates--start">2027-02-18</span>
        <span class="x__content-dates--end">2027-02-21</span>
        <p>Vuelos ida y vuelta desde</p><p class="x__content-price link-arrow">65,50 €</p></article>
        <script type="application/ld+json">{json.dumps(datos)}</script>"""


@pytest.mark.parametrize(("antes", "despues"), [
    ("65,50", "15,50"), ("2027-02-18", "sin fecha"), ("ida y vuelta", "solo ida"),
    ('"iataCode": "LIS"', '"iataCode": "OPO"'), ('"iataCode": "IB"', '"iataCode": "VY"'),
    ('"priceCurrency": "\\u20ac"', '"priceCurrency": "USD"'), (">LIS</span>", ">PAR</span>"),
    ("</p></article>", "</p></article><article></article>"),
])
def test_iberia_exige_dos_fechas_y_la_misma_tarifa_en_la_ficha(antes, despues):
    assert antes in _iberia()
    with pytest.raises(ValueError):
        c.leer_calendario(_iberia().replace(antes, despues), "IB", "MAD", "LIS", False, AHORA)


def test_iberia_no_acepta_un_regreso_el_mismo_dia_ni_una_salida_pasada():
    for fecha in ("2027-02-21", "2027-01-14"):
        assert c.leer_calendario(_iberia().replace("2027-02-18", fecha), "IB", "MAD", "LIS", False, AHORA) == []


@pytest.mark.parametrize("caida", [False, True])
def test_iberia_y_tap_comparten_ruta_pero_no_cache(proveedor, monkeypatch, caida):
    def obtener(url, **kwargs):
        if "iberia.com" in url:
            return _iberia()
        return "error" if caida else pagina(tarifa())

    monkeypatch.setattr(c, "get_text", obtener)
    for _ in range(2):
        [o] = cli._dedupe(proveedor.buscar_fechas(RUTA, ["LIS"], PARES))
        assert (o.airline, o.price, o.price_out, o.price_back, o.stops) == ("Iberia", 65.5, None, None, None)
        assert [a["airline"] for a in o.alternatives] == ([] if caida else ["TAP Air Portugal"])
    assert proveedor.stats["repetidas"] == (1 if caida else 2)


def test_el_limite_de_una_compania_no_bloquea_las_demas(proveedor, monkeypatch):
    peticiones = []

    def obtener(url, **kwargs):
        peticiones.append(url)
        r = requests.Response()
        r.status_code = 429 if "flytap.com" in url else 200
        r._content = _iberia().encode()
        return r

    monkeypatch.setattr(util, "throttle", lambda *a: None)
    monkeypatch.setattr(util.requests, "get", obtener)
    [o] = proveedor.buscar_fechas(RUTA, ["LIS", "FNC", "FAO"], PARES)
    assert o.airline == "Iberia" and len(peticiones) == 2
    assert proveedor.stats["pausadas"] == 2 and proveedor.stats["errores"] == 1


def test_aer_lingus_tambien_combina_una_ida_con_otra_compania(proveedor, monkeypatch):
    a = tarifa(vuelta=None, cia="EI", hasta="DUB", precio=35)
    b = tarifa("2027-02-21", None, "EI", "DUB", "MAD", 68)
    paginas = iter([pagina(a, tenant="ei"), pagina(b, tenant="ei")])
    monkeypatch.setattr(c, "get_text", lambda *a, **k: next(paginas))
    [o] = proveedor.buscar_fechas(RUTA, ["DUB"], PARES)
    assert o.price == 103 and "dublin-to-madrid" in o.deep_link_back
    vuelta = Leg(provider="ryanair", airline="Ryanair", origin="DUB", destination="MAD", price=19,
                 date="2027-02-21", time="09:00", deep_link="https://www.ryanair.com/")
    [mixta] = mezclar([o], sueltos=[*proveedor.sueltos, vuelta], origen="MAD")
    assert (mixta.airline, mixta.airline_back, mixta.price, mixta.stops) == ("Aer Lingus", "Ryanair", 54, None)
    assert mixta.deep_link == o.deep_link and mixta.deep_link_back == vuelta.deep_link


def test_canada_separa_largo_radio_del_finde_y_respeta_el_presupuesto(proveedor, monkeypatch):
    class Hoy(date):
        @classmethod
        def today(cls):
            return AHORA.date()

    monkeypatch.setattr(c, "date", Hoy)
    datos = [tarifa(vuelta="2027-02-25", cia="AC", hasta="YYZ", precio=469.79),
             tarifa(vuelta="2027-02-26", cia="AC", hasta="YYZ", precio=681),
             tarifa(vuelta="2027-02-28", cia="AC", hasta="YYZ", precio=200)]
    monkeypatch.setattr(c, "get_text", lambda *a, **k: pagina(*datos, tenant="ac"))
    cfg = {"destinations": ["YYZ"], "calendar_nights": [7, 8], "max_price": 650}
    assert not proveedor.buscar_fechas(RUTA, ["YYZ"])
    assert not proveedor.largo_radio(RUTA, {**cfg, "enabled": False})
    assert not proveedor.largo_radio(RUTA, {**cfg, "months": 1})
    [o] = proveedor.largo_radio(RUTA, cfg)
    assert (o.airline, o.long_haul, o.nights, o.price) == ("Air Canada", True, 7, 469.79)
    assert not o.deep_link_back and o.stops is None


def _easyjet(regreso=False, **cambios):
    a, b = ("LGW", "MAD") if regreso else ("MAD", "LGW")
    dia = "2027-02-21" if regreso else "2027-02-18"
    vuelo = {"departureAirport": a, "arrivalAirport": b, "flightNumber": "1234",
             "departureDateTime": f"{dia}T15:10:00", "arrivalDateTime": f"{dia}T18:25:00",
             "outboundPrice": 28.19 if regreso else 19.99, "returnPrice": 1.50, **cambios}
    clave = f"/api/routepricing/v3/searchfares/GetLowestDailyFares?departureAirport={a}&arrivalAirport={b}&currency=EUR"
    tabla = json.dumps({clave: [None, vuelo]})
    return ('El precio es por persona y en base a dos personas que viajan en la misma reserva.'
            f'<script type="application/json" id="__PREFETCHED_DATA__">{tabla}</script>')


@pytest.mark.parametrize("cambios", [
    {"departureAirport": "BCN"}, {"arrivalAirport": "LTN"}, {"serviceError": "incompleta"},
    {"outboundPrice": 0}, {"outboundPrice": True}, {"outboundPrice": float("nan")},
    {"departureDateTime": "2027-01-12T10:00:00"}, {"arrivalDateTime": "2027-02-18T26:00:00"},
])
def test_easyjet_no_toma_el_precio_de_otro_trayecto(cambios):
    assert not c.leer_calendario(_easyjet(**cambios), "U2", "MAD", "LGW", True, AHORA)


@pytest.mark.parametrize("html", [_easyjet().replace("EUR", "GBP"), _easyjet().replace("dos", "tres")])
def test_easyjet_exige_euros_y_reserva_para_dos(html):
    with pytest.raises(ValueError):
        c.leer_calendario(html, "U2", "MAD", "LGW", True, AHORA)


def test_easyjet_suma_dos_idas_reales_y_aplica_horas_y_precio_total(proveedor, monkeypatch):
    peticiones = []

    def recibir(url, **kwargs):
        peticiones.append(url)
        return _easyjet(regreso=url.endswith("/madrid"))

    monkeypatch.setattr(c, "get_text", recibir)
    monkeypatch.setattr(duraciones, "guardar", lambda: None)
    cfg = Config(raw={"providers": ["calendarios"]})
    req = search.SearchRequest(destination="LGW", adults=2, depart="2027-02-18", return_date="2027-02-21",
                               horas="14-17,,15-19,", weekend_only=False)
    [o] = search.run_search(req, cfg, {}).offers
    assert (o.adults, o.airline, o.price, o.price_per_person) == (2, "easyJet", 96.36, 48.18)
    assert (o.price_out, o.price_back, o.depart_time, o.return_arrive_time) == (39.98, 56.38, "15:10", "18:25")
    assert o.deep_link.endswith("/madrid/londres-gatwick") and o.deep_link_back.endswith("/londres-gatwick/madrid")
    assert not search.run_search(replace(req, horas="7-10"), cfg, {}).offers
    assert not search.run_search(replace(req, max_price=96), cfg, {}).offers
    assert not search.run_search(replace(req, adults=1), cfg, {}).offers
    assert not search.run_search(replace(req, return_date="2027-02-22"), cfg, {}).offers
    assert len(peticiones) == 2


def test_easyjet_una_ida_suelta_no_es_una_vuelta(proveedor, monkeypatch):
    p = c.CalendariosProvider({"adults": 2})
    monkeypatch.setattr(c, "get_text", lambda *a, **k: _easyjet())
    assert not p.buscar_fechas(RUTA, ["LGW"], PARES)
    [ida] = p.sueltos
    assert (ida.adults, ida.price, ida.time) == (2, 39.98, "15:10")
    assert not mezclar([], sueltos=[ida, replace(ida, airline="Otra", origin="LGW", destination="MAD",
                                                  date="2027-02-21", adults=1)], origen="MAD")


def _volotea():
    datos = {"offers": [{
        "@type": "AggregateOffer", "lowPrice": 20, "priceCurrency": "EUR",
        "itemOffered": {"@type": "Flight", "provider": {"iataCode": "V7"}, "departureTime": "2027-04-03 18:00",
                        "itinerary": [{"@type": "Airport", "iataCode": a} for a in ("BIO", "VCE")]},
    }]}
    return ('<title>VOLOTEA | Vuelos directos desde Bilbao a Venecia desde solo 20,00 €</title>'
            f'<script type="application/ld+json">{json.dumps(datos)}</script>Precios solo ida, tasas incluidas')


def test_volotea_no_convierte_el_titular_en_un_precio_sin_fecha():
    [t] = c.leer_calendario(_volotea(), "V7", "BIO", "VCE", True, AHORA)
    assert (t["precio"], t["ida"], t["salida"]) == (20, "2027-04-03", "18:00")
    for anterior, nuevo in [("2027-04-03 18:00", ""), ("20,00", "12,00"), ("EUR", "USD"),
                            ("VCE", "0VE"), ("V7", "FR"), ("solo ida", "ida y vuelta")]:
        with pytest.raises(ValueError):
            c.leer_calendario(_volotea().replace(anterior, nuevo), "V7", "BIO", "VCE", True, AHORA)


def test_air_arabia_no_suma_una_vuelta_en_dirhams(proveedor, monkeypatch):
    a = tarifa(vuelta=None, cia="G9", hasta="TNG", precio=20)
    b = tarifa("2027-02-21", None, "G9", "TNG", "MAD", 190)
    b["priceSpecification"]["currencyCode"] = "MAD"
    paginas = iter([pagina(a, tenant="g9"), pagina(b, tenant="g9")])
    monkeypatch.setattr(c, "get_text", lambda *a, **k: next(paginas))
    assert not proveedor.buscar_fechas(RUTA, ["TNG"], PARES)
    assert len(proveedor.sueltos) == 1 and proveedor.sueltos[0].airline == "Air Arabia"


@pytest.mark.parametrize(("origen", "adultos", "cia", "tope"), [
    ("MAD", 1, "IB", 5), ("MAD", 2, "U2", 3), ("BIO", 1, "V7", 2),
])
def test_las_rutas_de_una_busqueda_abierta_rotan_sin_perder_destinos_concretos(origen, adultos, cia, tope):
    todas = {r for r in c.paginas(origen, adultos) if r[0] == cia}
    vistas = set()
    for i in range(len(todas)):
        rutas = c._seleccion(origen, adultos, [], AHORA.date() + timedelta(days=i))
        elegidas = {r for r in rutas if r[0] == cia}
        assert len(elegidas) == tope
        vistas.update(elegidas)
        for r in todas - elegidas:
            assert r in c._seleccion(origen, adultos, [r[1]], AHORA.date())
    assert vistas == todas


def test_londres_incluye_luton_y_gatwick_sin_cambiar_el_aeropuerto_de_vuelta(proveedor, monkeypatch):
    def pagina_londres(url, **kwargs):
        iata = "LTN" if "luton" in url else "LGW"
        return _easyjet(regreso=url.endswith("/madrid")).replace("LGW", iata)

    monkeypatch.setattr(c, "get_text", pagina_londres)
    monkeypatch.setattr(duraciones, "guardar", lambda: None)
    cfg = Config(raw={"providers": ["calendarios"]})
    req = search.SearchRequest(destination="Londres", adults=2, depart="2027-02-18", return_date="2027-02-21")
    ofertas = search.run_search(req, cfg, {}).offers
    assert {o.destination for o in ofertas} == {"LGW", "LTN"}
    for o in ofertas:
        assert o.deep_link.split("/")[-1] == o.deep_link_back.split("/")[-2]
    for consulta in ("Londres Luton", "LTN"):
        [elegida] = search.run_search(replace(req, destination=consulta), cfg, {}).offers
        assert elegida.destination == "LTN"
    assert search.resolve_destination("Milán Malpensa", cfg)[0] == "MXP"


@pytest.mark.parametrize("zona", ["Marruecos", "El Magreb", "África"])
def test_buscar_y_seguir_zona_no_recortan_la_ruta_con_precio(zona, proveedor, monkeypatch):
    # Tánger queda fuera de las 12 primeras ciudades del país y de las 14 de la región.
    codigos = ["AGA", "AHU", "BEM", "UAR", "VIL", "ERH", "ESU", "FEZ",
               "OZZ", "OUD", "RBA", "TTU", "TTA", "OZG", "TNG"]
    directorio = [{"code": i, "city": {"name": i}, "country": {"name": "Marruecos"}, "cont": "África"}
                  for i in codigos]
    monkeypatch.setattr(search, "_airport_directory", lambda: directorio)
    monkeypatch.setattr(duraciones, "guardar", lambda: None)
    paginas = iter([
        pagina(tarifa(vuelta=None, cia="G9", hasta="TNG", precio=20), tenant="g9"),
        pagina(tarifa("2027-02-21", None, "G9", "TNG", "MAD", 20.81), tenant="g9"),
    ])
    llamadas = []

    def recibir(url, **kwargs):
        llamadas.append(url)
        return next(paginas)

    monkeypatch.setattr(c, "get_text", recibir)
    cfg = Config(raw={"providers": ["calendarios"], "city_names": {"AGA": ["Agadir", "Marruecos"]}})
    req = search.SearchRequest(destination=zona, adults=1, depart="2027-02-18", return_date="2027-02-21")
    [oferta] = search.run_search(req, cfg, {}).offers
    assert (oferta.destination, oferta.price) == ("TNG", 40.81)
    w = watch.Watch(id="zona", destination=zona, adults=1, depart=req.depart, return_date=req.return_date)
    assert watch.revisar(w, cfg, {})[1].best_price == 40.81
    assert not search.run_search(replace(req, sin="TNG"), cfg, {}).offers
    assert not search.run_search(replace(req, adults=2), cfg, {}).offers
    assert len(llamadas) == 2


def test_solo_italia_cuenta_las_cuatro_rutas_desde_bilbao_y_respeta_exclusiones(monkeypatch):
    italianos = ["VCE", "FLR", "NAP", "BRI", "MXP", "FCO", "BGY", "BLQ", "LIN", "PSA", "CTA"]
    monkeypatch.setattr(search.rutas, "destinos", lambda *args: dict.fromkeys(italianos, ("", "Italia")))
    monkeypatch.setattr(duraciones, "guardar", lambda: None)
    consultadas = set()

    def pedir(self, url, cia, origen, destino, solo_ida):
        if origen == "BIO":
            consultadas.add(destino)
        return []

    monkeypatch.setattr(c.CalendariosProvider, "_pedir", pedir)
    cfg = Config(raw={"providers": ["calendarios"]})
    req = search.SearchRequest(origin="BIO", destination="", adults=1, solo="".join(italianos),
                               depart="2027-04-03", return_date="2027-04-06")
    search.run_search(req, cfg, {})
    assert consultadas == {"VCE", "FLR", "NAP", "BRI"}
    consultadas.clear()
    search.run_search(replace(req, sin="VCE"), cfg, {})
    assert consultadas == {"FLR", "NAP", "BRI"}


def test_nombres_en_espanol_de_las_rutas_nuevas():
    cfg = Config(raw={})
    for texto, codigo in [
        ("Santiago de Compostela", "SCQ"), ("Asturias", "OVD"), ("Oviedo", "OVD"),
        ("Palma de Mallorca", "PMI"), ("Mallorca", "PMI"), ("Las Palmas de Gran Canaria", "LPA"),
        ("Tenerife Sur", "TFS"), ("Tenerife Norte", "TFN"),
    ]:
        assert search.resolve_destination(texto, cfg)[0] == codigo


def test_seguir_encuentra_el_finde_que_queda_fuera_de_las_doce_sondas(proveedor, monkeypatch):
    class Hoy(date):
        @classmethod
        def today(cls):
            return AHORA.date()

    monkeypatch.setattr(search, "date", Hoy)
    inicio = AHORA.date() + timedelta(weeks=14)
    viernes = inicio + timedelta(days=(4 - inicio.weekday()) % 7)
    domingo = viernes + timedelta(days=2)
    llamadas = []

    def recibir(url, **kwargs):
        llamadas.append(url)
        return (_easyjet(regreso=url.endswith("/madrid"))
                .replace("2027-02-18", viernes.isoformat()).replace("2027-02-21", domingo.isoformat()))

    monkeypatch.setattr(c, "get_text", recibir)
    monkeypatch.setattr(duraciones, "guardar", lambda: None)
    cfg = Config(raw={"providers": ["calendarios"]})
    encargo = watch.Watch(id="ejemplo", destination="LGW", months=6, adults=2)
    avisos, guardado = watch.revisar(encargo, cfg, {})
    assert len(avisos) == 1 and guardado.last_offers[0]["depart_date"] == viernes.isoformat()
    assert guardado.best_price == 96.36 and len(llamadas) == 2
