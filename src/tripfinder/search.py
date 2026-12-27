"""Busqueda personalizada: "un finde en Roma por menos de 120 €, cuando sea".

Es el reverso del scan automatico. El scan pregunta "que hay barato ahora mismo";
esto pregunta "cuando puedo permitirme ESTE viaje", y para responder recorre
fin de semana a fin de semana hasta donde haga falta, aunque sea el año que viene.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from calendar import monthrange
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from typing import Any

from . import routes as rutas
from .config import Config, Route
from .models import FlightOffer
from .providers import build_providers
from .regiones import paises_de
from .routes import _mundial
from .scoring import score_offer, useful_hours

log = logging.getLogger("tripfinder")


@dataclass
class SearchRequest:
    """Lo que el usuario pide desde la web."""

    destination: str  # IATA, o nombre de ciudad si esta en city_names
    label: str = ""
    max_price: float | None = None
    nights_min: int = 2
    nights_max: int = 3
    months: int = 12  # hasta cuando buscar
    weekend_only: bool = True
    adults: int = 2
    origin: str = "MAD"  # IATA de salida; se normaliza en __post_init__
    depart: str = ""  # fecha exacta de ida (ISO); si esta, manda sobre todo lo demas
    return_date: str = ""
    # La ventana: "en marzo", "entre el 3 y el 19". Es el termino medio entre
    # saber la fecha exacta y no tener ni idea, que es como se decide de verdad
    # un viaje: las vacaciones son de una semana concreta, pero dentro de ella
    # da igual el dia. Con ventana, el barrido se hace SOLO dentro y con el
    # paso apretado, porque un tramo de diez dias muestreado cada quince no
    # mira ninguno.
    desde: str = ""
    hasta: str = ""
    # Unos dias de la semana, cualquier semana: "0-3" es salir un lunes y volver
    # un jueves. Es otra forma de no saber la fecha: no importa que semana, pero
    # si que dias, porque son los que se pueden coger libres.
    dias: str = ""
    # Las horas que prefieres, si las tienes: cuatro franjas en horas enteras,
    # separadas por comas y en este orden: salida de la ida, llegada de la ida,
    # salida de la vuelta y llegada de la vuelta. "6-12,,16-24," es salir por
    # la mañana y volver por la tarde. Una vacia es «me da igual»; "22-6"
    # cruza la medianoche. Ver `franjas_horarias`.
    horas: str = ""
    # Afinar el «donde sea»: SOLO estos destinos (un pais, una region, un
    # grupo tuyo de paises) y/o SIN estos (Londres no, Marruecos tampoco).
    # Llegan como codigos IATA pegados ("OPOLISFAO") o separados por comas;
    # la web ya ha pasado los paises y las regiones a sus aeropuertos.
    solo: str = ""
    sin: str = ""
    # Quien la pidio. Vacio = busqueda de antes de las cuentas: la ve todo el mundo.
    owner: str = ""
    owner_name: str = ""

    def __post_init__(self) -> None:
        """El origen, normalizado. Llega de fuera y acaba en un nombre de fichero.

        Tres letras en mayuscula o no es un aeropuerto. Lo que no lo sea vuelve
        a Madrid en vez de romper la busqueda: quien la pidio prefiere un
        resultado desde Madrid a un workflow en rojo y ninguna explicacion.
        """
        limpio = str(self.origin or "").strip().upper()
        self.origin = limpio if re.fullmatch(r"[A-Z]{3}", limpio) else "MAD"
        par = dias_de_la_semana(self.dias)
        self.dias = f"{par[0]}-{par[1]}" if par else ""
        self.horas = normalizar_horas(self.horas)
        self.solo = "".join(sorted(codigos_iata(self.solo)))
        self.sin = "".join(sorted(codigos_iata(self.sin)))
        if par:
            # Las noches salen de los dos dias: de lunes a jueves son tres.
            self.nights_min = self.nights_max = (par[1] - par[0]) % 7 or 7
            self.weekend_only = False

    @property
    def par_de_dias(self) -> tuple[int, int] | None:
        return dias_de_la_semana(self.dias)

    @property
    def slug(self) -> str:
        """Nombre del fichero. Tiene que distinguir DOS busquedas distintas.

        Antes solo entraban origen, destino, noches y tope de precio: buscar
        "donde sea por 300 EUR" el 6 de noviembre y otra vez para diciembre
        daba el mismo `mad-todos-23-300`, la segunda pisaba a la primera y en
        la web parecia que las busquedas se borraban solas. Ahora entran
        tambien las fechas (o el horizonte y el tipo de barrido) y la gente,
        que es lo que de verdad hace que dos busquedas sean distintas.
        """
        partes = [self.origin, self.destination or "todos", f"{self.nights_min}{self.nights_max}"]
        if self.dias:
            partes.append("dias" + self.dias.replace("-", ""))
        if self.horas:
            partes.append("h" + re.sub(r"[^0-9]+", "", self.horas.replace(",", "x")))
        if self.max_price:
            partes.append(str(int(self.max_price)))
        if self.solo or self.sin:
            # Un resumen corto: la lista entera puede ser de cientos de codigos.
            import hashlib

            partes.append("f" + hashlib.sha1(f"{self.solo}|{self.sin}".encode()).hexdigest()[:6])
        if self.depart:
            partes.append(self.depart.replace("-", ""))
            if self.return_date:
                partes.append(self.return_date.replace("-", ""))
        elif self.desde:
            # Dos meses distintos son dos busquedas distintas: sin esto, marzo
            # pisaba a febrero y en la web parecia que se borraban solas.
            partes.append(self.desde.replace("-", ""))
            if self.hasta:
                partes.append(self.hasta.replace("-", ""))
            partes.append("finde" if self.weekend_only else "libre")
        else:
            partes.append(f"{int(self.months)}m")
            partes.append("finde" if self.weekend_only else "libre")
        partes.append(f"{max(1, int(self.adults))}p")
        # Y de quien es: la misma busqueda pedida por dos personas son dos
        # ficheros, o el segundo pisaria al primero y cada uno veria la del otro.
        if self.owner:
            partes.append(self.owner.replace("u-", ""))
        return re.sub(r"[^A-Za-z0-9-]", "", "-".join(partes)).lower()

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["slug"] = self.slug
        return d


@dataclass
class SearchResult:
    request: SearchRequest
    offers: list[FlightOffer] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    generated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.request.slug,
            "label": self.request.label or self.request.destination,
            "request": self.request.to_dict(),
            "generated_at": self.generated_at or date.today().isoformat(),
            "errors": self.errors,
            "count": len(self.offers),
            "owner": self.request.owner,
            "owner_name": self.request.owner_name,
            "offers": [o.to_dict() for o in self.offers],
        }


AIRPORTS_URL = "https://www.ryanair.com/api/views/locate/5/airports/es/active"


def _airport_directory() -> list[dict]:
    """Todos los aeropuertos con nombre en español, cacheados en disco.

    Sirve para que el buscador acepte "Palermo" o "Cracovia" sin tener que
    mantener a mano una lista de ciudades en el YAML.
    """
    from .config import DATA_DIR
    from .util import get_json

    # El listado mundial manda; el de Ryanair queda de reserva.
    mundial = DATA_DIR / "airports_world.json"
    if mundial.exists():
        import json

        try:
            crudo = json.loads(mundial.read_text(encoding="utf-8"))
            return [
                {"code": a["code"], "city": {"name": a["ciudad"]}, "name": a["ciudad"],
                 "country": {"name": a["pais"]}, "cont": a.get("cont", "")}
                for a in crudo
            ]
        except (json.JSONDecodeError, KeyError):
            pass

    cache = DATA_DIR / "airports.json"
    if cache.exists():
        import json

        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    try:
        datos = get_json(AIRPORTS_URL, throttle_key="ryanair", min_interval=1)
    except Exception as exc:  # noqa: BLE001 - sin lista se sigue con city_names
        log.warning("No se pudo bajar la lista de aeropuertos: %s", exc)
        return []
    import json

    cache.write_text(json.dumps(datos, ensure_ascii=False), encoding="utf-8")
    return datos


def _norm(texto: str) -> str:
    """Sin acentos, en minusculas y sin espacios de sobra.

    `airports_world.json` mezcla idiomas sin ningun criterio: los paises estan
    casi todos en español ("Japon", "Tailandia") pero las ciudades vienen en
    ingles la mitad de las veces ("New York", "Seoul", "Cairo"), y algunas ni
    siquiera son la ciudad sino el municipio del aeropuerto ("Sepang" por Kuala
    Lumpur, "Kuta, Badung" por Bali). Comparar en crudo hacia que "Nueva York"
    o "Sofia" no existieran.
    """
    limpio = unicodedata.normalize("NFKD", (texto or "").strip().lower())
    return " ".join("".join(c for c in limpio if not unicodedata.combining(c)).split())


# Como se dicen en español los sitios que el listado guarda en ingles (o con el
# nombre del municipio). Van a IATA directamente: es lo unico que no se presta
# a interpretaciones.
ALIAS: dict[str, str] = {
    "santiago de compostela": "SCQ", "asturias": "OVD", "oviedo": "OVD",
    "mallorca": "PMI", "palma de mallorca": "PMI",
    "las palmas": "LPA", "las palmas de gran canaria": "LPA",
    "tenerife norte": "TFN", "tenerife sur": "TFS",
    "gatwick": "LGW", "londres gatwick": "LGW", "london gatwick": "LGW",
    "luton": "LTN", "londres luton": "LTN", "london luton": "LTN",
    "stansted": "STN", "londres stansted": "STN", "heathrow": "LHR", "londres heathrow": "LHR",
    "malpensa": "MXP", "milan malpensa": "MXP", "milan linate": "LIN", "milan bergamo": "BGY",
    "vilnius": "VNO", "tesalonica": "SKG", "thessaloniki": "SKG",
    "nueva york": "JFK", "new york": "JFK", "nueva jersey": "EWR",
    "los angeles": "LAX", "san francisco": "SFO", "chicago": "ORD",
    "washington": "IAD", "boston": "BOS", "miami": "MIA", "orlando": "MCO",
    "toronto": "YYZ", "montreal": "YUL", "vancouver": "YVR",
    "ciudad de mexico": "MEX", "mexico df": "MEX", "cancun": "CUN",
    "la habana": "HAV", "habana": "HAV", "punta cana": "PUJ",
    "buenos aires": "EZE", "sao paulo": "GRU", "rio de janeiro": "GIG",
    "bogota": "BOG", "lima": "LIM", "santiago de chile": "SCL",
    "tokio": "HND", "tokyo": "HND", "osaka": "KIX", "kioto": "KIX",
    "seul": "ICN", "pekin": "PEK", "pequin": "PEK", "shanghai": "PVG",
    "hong kong": "HKG", "taipei": "TPE", "taipeh": "TPE",
    "nueva delhi": "DEL", "delhi": "DEL", "bombay": "BOM", "mumbai": "BOM",
    "bangkok": "BKK", "singapur": "SIN", "kuala lumpur": "KUL",
    "bali": "DPS", "yakarta": "CGK", "saigon": "SGN", "ho chi minh": "SGN",
    "hanoi": "HAN", "manila": "MNL", "maldivas": "MLE",
    "dubai": "DXB", "abu dabi": "AUH", "doha": "DOH", "estambul": "IST",
    "tel aviv": "TLV", "el cairo": "CAI", "cairo": "CAI",
    "johannesburgo": "JNB", "ciudad del cabo": "CPT", "nairobi": "NBO",
    "sidney": "SYD", "sydney": "SYD", "melbourne": "MEL", "auckland": "AKL",
}

# Un continente puede ser mas de uno: "America" a secas son las dos.
CONTINENTES: dict[str, tuple[str, ...]] = {
    "europa": ("Europa",),
    "asia": ("Asia",),
    "africa": ("Africa",),
    "america": ("America del Norte", "America del Sur"),
    "las americas": ("America del Norte", "America del Sur"),
    "america del norte": ("America del Norte",),
    "norteamerica": ("America del Norte",),
    "america del sur": ("America del Sur",),
    "sudamerica": ("America del Sur",),
    "suramerica": ("America del Sur",),
    "latinoamerica": ("America del Sur", "America del Norte"),
    "oceania": ("Oceania",),
    "australia y oceania": ("Oceania",),
}


def _hubs_del_continente(
    continentes: tuple[str, ...], cfg: Config, con_calendario: frozenset[str],
) -> list[tuple[str, str, str]]:
    """Los aeropuertos que merece la pena mirar de un continente entero.

    Filtra por continente los destinos configurados en el YAML y los de las
    páginas de las aerolíneas que salen de este origen.
    """
    candidatos = set(cfg.long_haul.get("destinations", []) or []) | set(cfg.city_names) | con_calendario
    salida: list[tuple[str, str, str]] = []
    vistos = set()
    for a in _airport_directory():
        code = a["code"]
        if code in vistos or code not in candidatos:
            continue
        if _norm(a.get("cont", "")) not in {_norm(c) for c in continentes}:
            continue
        vistos.add(code)
        salida.append(
            (
                code,
                (a.get("city") or {}).get("name") or a.get("name", code),
                (a.get("country") or {}).get("name", ""),
            )
        )
    return salida


def resolve_many(
    texto: str, cfg: Config, *, con_calendario: frozenset[str] = frozenset(),
) -> list[tuple[str, str, str]]:
    """Como resolve_destination pero admite un pais entero.

    Para un país o una región incluye una selección de aeropuertos y todas
    las rutas conocidas de los calendarios que correspondan a esa zona.
    """
    objetivo = _norm(texto)
    # Una ciudad puede ofrecer varias rutas. Si se indicó un aeropuerto,
    # respetarlo. Las combinaciones siguen agrupándose por IATA, no por ciudad.
    if objetivo in ("londres", "london", "lon"):
        return [(iata, "Londres", "Reino Unido") for iata in ("LGW", "LTN", "STN", "LHR", "LCY", "SEN")]
    if objetivo in ("milan", "mil"):
        return [(iata, "Milán", "Italia") for iata in ("MXP", "LIN", "BGY")]

    def acotar(zona: list[tuple[str, str, str]], limite: int) -> list[tuple[str, str, str]]:
        # Mantener los destinos habituales y añadir solo las rutas que la compañía
        # publica desde este origen para este grupo. Tánger quedaba fuera en Marruecos.
        conocidos = set(cfg.long_haul.get("destinations", []) or []) | set(cfg.city_names)
        zona.sort(key=lambda a: a[0] not in conocidos)
        return zona[:limite] + [a for a in zona[limite:] if a[0] in con_calendario]

    # Una region —"los Balcanes", "los nordicos"— es un puñado de paises que se
    # viajan juntos. Va ANTES que el pais: ninguna region se llama como un pais,
    # pero si como un continente ("Centroamerica"), y ahi manda la region porque
    # es mas concreta. Hay una prueba que vigila que no se solapen.
    de_region = paises_de(texto)
    if de_region:
        dentro = {_norm(p) for p in de_region}
        salida = [
            (
                a["code"],
                (a.get("city") or {}).get("name") or a.get("name", a["code"]),
                (a.get("country") or {}).get("name", ""),
            )
            for a in _airport_directory()
            if _norm((a.get("country") or {}).get("name") or "") in dentro
        ]
        if salida:
            # Los elegidos a mano delante, como en el caso del pais: sin esto,
            # "los Balcanes" se gastaria las doce consultas en islas griegas.
            log.info("'%s' es una region: %d aeropuertos de %d paises",
                     texto, len(salida), len(de_region))
            return acotar(salida, 14)

    # Un continente entero: solo sus hubs, o la busqueda no termina nunca.
    if objetivo in CONTINENTES:
        hubs = _hubs_del_continente(CONTINENTES[objetivo], cfg, con_calendario)
        if hubs:
            log.info("'%s' es un continente: %d hubs", texto, len(hubs))
            return hubs
        raise ValueError(
            f"No hay ningun destino de {texto} en la lista. Añade alguno a "
            f"`long_haul.destinations` o `city_names` en config/watchlist.yml."
        )

    paises = []
    for a in _airport_directory():
        pais = _norm((a.get("country") or {}).get("name") or "")
        if pais and pais == objetivo:
            paises.append(
                (
                    a["code"],
                    (a.get("city") or {}).get("name") or a.get("name", a["code"]),
                    (a.get("country") or {}).get("name", ""),
                )
            )
    if paises:
        # Ordenar importa: sin esto, "Japon" devolvia Akita, Tokunoshima y
        # Amami —los doce primeros por codigo— y ni rastro de Tokio. Van
        # delante los que estan elegidos a mano en el YAML.
        log.info("'%s' es un pais: %d aeropuertos", texto, len(paises))
        return acotar(paises, 12)
    return [resolve_destination(texto, cfg)]


def sugerencias(texto: str, limite: int = 6) -> list[str]:
    """Nombres parecidos, para cuando no se reconoce lo que se ha escrito."""
    objetivo = _norm(texto)[:4]
    if not objetivo:
        return []
    vistos = []
    for a in _airport_directory():
        ciudad = (a.get("city") or {}).get("name") or a.get("name", "")
        if _norm(ciudad).startswith(objetivo) and ciudad not in vistos:
            vistos.append(f"{ciudad} ({a['code']})")
        if len(vistos) >= limite:
            break
    return vistos


def resolve_destination(texto: str, cfg: Config) -> tuple[str, str, str]:
    """De lo que escriba el usuario saca (IATA, ciudad, pais).

    Acepta el codigo IATA, un nombre de `city_names` o el nombre de cualquier
    aeropuerto o ciudad de la red, para no obligar a nadie a saberse los codigos.
    """
    texto = (texto or "").strip()
    if re.fullmatch(r"[A-Za-z]{3}", texto):
        iata = texto.upper()
        ciudad, pais = cfg.city_names.get(iata, (iata, ""))
        return iata, ciudad, pais

    objetivo = _norm(texto)

    # "Nueva York", "Tokio", "Pekin": el listado los guarda en ingles o con el
    # nombre del municipio, asi que se traducen a IATA antes de buscar.
    if objetivo in ALIAS:
        iata = ALIAS[objetivo]
        for a in _airport_directory():
            if a["code"] == iata:
                return (
                    iata,
                    (a.get("city") or {}).get("name") or texto.strip(),
                    (a.get("country") or {}).get("name", ""),
                )
        return iata, texto.strip(), ""

    for iata, (ciudad, pais) in cfg.city_names.items():
        if _norm(ciudad) == objetivo or objetivo in _norm(ciudad):
            return iata, ciudad, pais

    candidatos = []
    for a in _airport_directory():
        nombre = _norm(a.get("name") or "")
        ciudad = _norm((a.get("city") or {}).get("name") or "")
        if objetivo in (nombre, ciudad):
            candidatos.insert(0, a)  # coincidencia exacta primero
        elif objetivo in nombre or objetivo in ciudad:
            candidatos.append(a)
    if candidatos:
        a = candidatos[0]
        return (
            a["code"],
            (a.get("city") or {}).get("name") or a.get("name", a["code"]),
            (a.get("country") or {}).get("name", ""),
        )

    pistas = sugerencias(texto)
    extra = f" Quiza querias: {', '.join(pistas)}." if pistas else ""
    raise ValueError(
        f"No se reconoce el destino {texto!r}. Usa el codigo IATA (FCO), el nombre "
        f"de la ciudad o el de un pais entero.{extra}"
    )


def _fecha(texto: str) -> date | None:
    """Una fecha ISO, o None si no lo es. Lo que llega de la web puede ser todo."""
    try:
        return date.fromisoformat(texto)
    except (TypeError, ValueError):
        return None


def _paso(dias_ventana: int) -> int:
    """Cada cuantos dias se sondea una ventana sin restriccion de finde.

    El muestreo de siempre —uno cada quince dias— vale para un horizonte de un
    año, donde la gracia es cubrir doce meses con veinticuatro consultas. En una
    ventana de diez dias no mira NINGUNO: el primer sondeo cae dentro y el
    segundo ya se ha salido. Cuanto mas corto es el tramo, mas apretado va el
    paso, que es justo cuando el usuario espera que se mire dia a dia.
    """
    if dias_ventana <= 40:
        return 1  # un mes entero cabe dia a dia en el presupuesto de consultas
    if dias_ventana <= 120:
        return 3
    # Y un tramo enorme se reparte para que entre ENTERO en el presupuesto: con
    # un paso fijo se barrian los primeros meses y el resto se cortaba al
    # truncar, o sea que pedir "de aqui a un año" miraba hasta octubre.
    return max(7, dias_ventana // 45 + 1)


Franja = tuple[int, int] | None


def franjas_horarias(texto: str) -> list[Franja]:
    """ "6-12,,16-24," -> [(6, 12), None, (16, 24), None].

    Siempre cuatro: salida y llegada de la ida, salida y llegada de la vuelta.
    Lo que no se entiende se queda en None («me da igual»): una preferencia
    mal escrita no puede vaciar una búsqueda entera."""
    trozos = [*str(texto or "").split(","), "", "", "", ""][:4]
    salida: list[Franja] = []
    for t in trozos:
        m = re.fullmatch(r"\s*(\d{1,2})\s*-\s*(\d{1,2})\s*", t)
        if not m:
            salida.append(None)
            continue
        a, b = int(m.group(1)), int(m.group(2))
        salida.append((a, b) if 0 <= a <= 24 and 0 <= b <= 24 and a != b and (a, b) != (0, 24) else None)
    return salida


def normalizar_horas(texto: str) -> str:
    franjas = franjas_horarias(texto)
    if not any(franjas):
        return ""
    return ",".join(f"{f[0]}-{f[1]}" if f else "" for f in franjas)


def _hora(hhmm: str) -> float | None:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(hhmm or ""))
    return int(m.group(1)) + int(m.group(2)) / 60 if m else None


def en_franja(hhmm: str, franja: Franja) -> bool:
    """Si la hora cae en la franja. Sin franja, o sin hora conocida, vale: lo que
    no se sabe no se descarta (Ryanair siempre la da; alguna fuente, no)."""
    if not franja:
        return True
    h = _hora(hhmm)
    if h is None:
        return True
    a, b = franja
    return a <= h < b if a < b else (h >= a or h < b)


def en_sus_horas(o: FlightOffer, franjas: list[Franja]) -> bool:
    horas = (o.depart_time, o.arrive_time, o.return_time, o.return_arrive_time)
    return all(en_franja(h, f) for h, f in zip(horas, franjas, strict=False))


TOPE_CODIGOS = 2000


def codigos_iata(texto: str) -> set[str]:
    """Los codigos de un "solo" o un "sin": "OPOLIS", "OPO,LIS" u "opo lis".

    Lo que no sean tres letras se ignora, y hay tope: viene de la web y acaba
    en un fichero."""
    limpio = re.sub(r"[^A-Za-z]", "", str(texto or "")).upper()
    return {limpio[i : i + 3] for i in range(0, min(len(limpio), TOPE_CODIGOS * 3) - 2, 3)}


def dias_de_la_semana(texto: str) -> tuple[int, int] | None:
    """ "0-3" -> (0, 3): lunes a jueves. None si no son dos dias de 0 a 6."""
    m = re.fullmatch(r"\s*([0-6])\s*-\s*([0-6])\s*", str(texto or ""))
    return (int(m.group(1)), int(m.group(2))) if m else None


def _fechas_de_calendario(
    req: SearchRequest, ventanas: list[tuple[date, date]], *, completo: bool = False,
) -> list[tuple[date, date]]:
    """Aprovecha todos los días de los meses ya pedidos a un calendario.

    Ryanair y Google pagan una consulta por pareja de fechas. Un calendario
    entrega todo el mes de una vez: muestrear solo el día 1 y el 15 perdía
    las demás salidas y todas las duraciones salvo la mínima.
    """
    if not ventanas or req.depart or req.par_de_dias or req.weekend_only:
        return ventanas
    meses = {(f.year, f.month) for par in ventanas for f in par}
    desde = ventanas[0][0]
    hasta = _fecha(req.hasta) or date.today() + timedelta(days=int(req.months * 30.4))
    if completo:
        # La última fecha del muestreo quincenal puede caer el mes anterior.
        meses.add((hasta.year, hasta.month))
    opciones = []
    for anio, mes in sorted(meses):
        primero = date(anio, mes, 1)
        ultimo = date(anio, mes, monthrange(anio, mes)[1])
        ida = max(desde, primero)
        while ida <= min(hasta, ultimo):
            maximo = min(req.nights_max, (hasta - ida).days)
            for n in range(max(1, req.nights_min), maximo + 1):
                vuelta = ida + timedelta(days=n)
                if (vuelta.year, vuelta.month) in meses:
                    opciones.append((ida, vuelta))
            ida += timedelta(days=1)
    return opciones


def _candidate_trips(req: SearchRequest, weekend_cfg: dict) -> list[tuple[date, date]]:
    """Fechas a probar: los findes del horizonte, o el dia 1 y 15 de cada mes."""
    hoy = date.today()
    fin = hoy + timedelta(days=int(req.months * 30.4))

    # Fechas exactas: si el usuario ya sabe cuando viaja, no hay nada que barrer.
    if req.depart:
        ida = _fecha(req.depart)
        if ida is not None:
            vuelta = _fecha(req.return_date) or ida + timedelta(days=req.nights_min)
            return [(ida, vuelta)]
        log.warning("Fechas exactas invalidas (%s / %s), se ignoran", req.depart, req.return_date)

    # La ventana: "en marzo", "entre el 3 y el 19". Recorta el barrido por los
    # dos lados en vez de empezar hoy y llegar hasta donde llegue.
    desde = _fecha(req.desde)
    hasta = _fecha(req.hasta)
    if req.desde and desde is None:
        log.warning("Tramo invalido (%s / %s), se busca el horizonte entero", req.desde, req.hasta)
    if desde is not None:
        # Un tramo que empieza ayer empieza mañana: lo de antes no se vende.
        principio = max(desde, hoy + timedelta(days=1))
        # Sin final, el tramo es "de aqui en adelante" y manda el horizonte.
        final = hasta if hasta is not None and hasta >= principio else fin
        # Y la VUELTA tambien cae dentro: quien dice "del 3 al 19" no quiere
        # volver el 21. Si el tramo no da ni para las noches minimas se deja
        # salir el ultimo dia y que la vuelta caiga donde caiga, que es mejor
        # que no devolver nada.
        tope = final - timedelta(days=req.nights_min)
        if tope < principio:
            tope = final
        hoy, fin = principio, tope

    # Unos dias fijos de la semana (de lunes a jueves) o el finde de siempre:
    # las dos son lo mismo, una ida y una vuelta cada semana del horizonte.
    par = req.par_de_dias
    if par or req.weekend_only:
        salida, vuelta = par or (
            int(weekend_cfg.get("outbound_weekday", 4)),
            int(weekend_cfg.get("inbound_weekday", 6)),
        )
        noches = (vuelta - salida) % 7 or 7
        # Con ventana, el primer viernes puede ser el mismo dia en que empieza;
        # sin ventana se salta el de hoy, que ya no se compra.
        arranque = 0 if desde is not None else 7
        primero = hoy + timedelta(days=(salida - hoy.weekday()) % 7 or arranque)
        dias = []
        d = primero
        while d <= fin:
            dias.append((d, d + timedelta(days=noches)))
            d += timedelta(days=7)
        return dias

    # Sin restriccion de finde basta con muestrear: la API devuelve la tarifa
    # mas barata de la ventana, asi que dos sondeos por mes cubren el mes entero.
    salto = _paso((fin - hoy).days) if desde is not None else 15
    dias = []
    d = hoy if desde is not None else hoy + timedelta(days=1)
    while d <= fin:
        dias.append((d, d + timedelta(days=req.nights_min)))
        d += timedelta(days=salto)
    return dias


def _en_sus_dias(o: FlightOffer, par: tuple[int, int]) -> bool:
    ida, vuelta = _fecha(o.depart_date), _fecha(o.return_date or "")
    return ida is not None and vuelta is not None and (ida.weekday(), vuelta.weekday()) == par


def _google_candidatas(
    universo: dict[str, tuple[str, str]],
    fechas: list[tuple[date, date]],
    encontradas: dict,
    presupuesto: int,
    candidatas: int | None = None,
) -> list[tuple[str, date, date]]:
    """Reparte las consultas de Google entre descubrir y contrastar.

    Dos trabajos distintos con la misma herramienta:

    * **Descubrir**: destinos de los que no tenemos ni un precio. Ryanair y Wizz
      solo saben de sus propias rutas, asi que Milan con ITA, Turin con Vueling
      o Bucarest con Tarom solo aparecen si se pregunta aqui. Se lleva la mayor
      parte del presupuesto, porque es donde estaba el agujero.
    * **Contrastar**: destinos que ya tienen precio de bajo coste, por si otra
      compania lo mejora (o por si el directo de Ryanair sale a las 6:00 y hay
      un Iberia decente por poco mas).

    Las fechas cercanas van primero: si el presupuesto se acaba, que se acabe
    en marzo del año que viene y no en el finde que viene.

    `presupuesto` son las consultas que se van a gastar; `candidatas`, cuantas
    se devuelven. Se devuelven mas de las que se gastan a proposito: el provider
    se salta las rutas que ya sabemos sin vuelos y tira de las siguientes, asi
    que lo ahorrado en Tartu se gasta en mas fechas de Tallin. Por eso las dos
    listas van ENTRELAZADAS y no una detras de otra: si fueran seguidas, las
    primeras `presupuesto` consultas serian todas de descubrir y no se
    contrastaria ni un precio.
    """
    con_precio = {(o.destination, o.depart_date) for o in encontradas.values()}
    descubrir: list[tuple[str, date, date]] = []
    contrastar: list[tuple[str, date, date]] = []
    for salida, regreso in fechas:
        for iata in universo:
            par = (iata, salida, regreso)
            if (iata, salida.isoformat()) in con_precio:
                contrastar.append(par)
            else:
                descubrir.append(par)

    # Lo barato primero al contrastar: mejorar una oferta de 90 EUR interesa mas
    # que mejorar una de 600 que no va a comprar nadie.
    precios = {}
    for o in encontradas.values():
        clave = (o.destination, o.depart_date)
        precios[clave] = min(o.price, precios.get(clave, o.price))
    contrastar.sort(key=lambda c: precios.get((c[0], c[1].isoformat()), 1e9))

    # Cuanto se guarda para contrastar. Con fecha fija casi todo va a descubrir:
    # son ~100 destinos de un solo dia y caben. Con un barrido de findes a doce
    # meses no cabe ni de lejos, asi que descubrir se queda en el primer finde y
    # el peso se va a contrastar, que si mira todas las fechas porque ordena las
    # ofertas por precio, vengan del dia que vengan.
    reserva = max(presupuesto // (4 if len(fechas) <= 2 else 2), 6)
    reserva = min(reserva, len(contrastar))  # sin nada que contrastar no se guarda nada
    # Cuantas de descubrir por cada una de contrastar. Si una de las dos listas
    # se queda corta, `_entrelazar` deja que la otra ocupe el hueco en vez de
    # devolver el presupuesto a medio gastar.
    cada = max(1, (presupuesto - reserva) // max(1, reserva))
    return _entrelazar(descubrir, contrastar, cada)[: candidatas or presupuesto]


def _entrelazar(
    muchas: list[tuple[str, date, date]],
    pocas: list[tuple[str, date, date]],
    cada: int,
) -> list[tuple[str, date, date]]:
    """Mezcla las dos listas para que CUALQUIER prefijo lleve la misma mezcla.

    Importa porque quien corta la lista es el presupuesto de consultas, y no se
    sabe por donde va a cortar: si las de contrastar fueran al final, cualquier
    corte se las llevaria por delante enteras.
    """
    salida: list[tuple[str, date, date]] = []
    i = j = 0
    while i < len(muchas) or j < len(pocas):
        for _ in range(cada):
            if i < len(muchas):
                salida.append(muchas[i])
                i += 1
        if j < len(pocas):
            salida.append(pocas[j])
            j += 1
    return salida


def run_search(req: SearchRequest, cfg: Config, history: dict, max_queries: int = 45) -> SearchResult:
    """Busca el viaje pedido en todas las fuentes disponibles.

    El orden no es casual:

    1. **Ryanair y Wizz** (APIs propias, rapidas y baratas) barren todas las
       fechas candidatas de una tacada. Dan precio, hora y enlace de reserva.
    2. **Google Flights** cubre el resto del mapa: una consulta por destino y
       fecha, empezando por los destinos de los que aun no se sabe nada.

    Antes solo existia el paso 1 con Ryanair, y Google se limitaba a repasar los
    destinos que Ryanair ya habia devuelto. Por eso una busqueda "donde sea"
    para el 6 de noviembre daba seis resultados mientras Skyscanner enseñaba
    Pisa, Bucarest o Milan mas baratos: no es que se descartaran, es que no se
    llegaban a mirar.
    """
    # Un país se puede pedir como destino o como filtro dentro de «donde sea».
    con_calendario = frozenset()
    admite_calendario = not req.horas or req.adults == 2
    if (req.destination.strip() or req.solo) and "calendarios" in cfg.providers and admite_calendario:
        from .providers.calendarios import paginas

        con_calendario = frozenset(d for _, d, _, _ in paginas(req.origin, req.adults))
    if req.destination.strip():
        encontrados_dest = resolve_many(req.destination, cfg, con_calendario=con_calendario)
        destinos: Any = [d[0] for d in encontrados_dest]
        iata = destinos[0] if len(destinos) == 1 else ""
        ciudad, pais = (encontrados_dest[0][1], encontrados_dest[0][2]) if iata else ("", "")
        nombres_dest = {d[0]: (d[1], d[2]) for d in encontrados_dest}
        universo = dict(nombres_dest)
    else:
        iata, ciudad, pais = "", "", ""
        destinos = "any"
        nombres_dest = {}
        # A donde se puede volar de verdad desde el origen, vuele quien vuele.
        # Esta es la lista que antes decidia Ryanair el solo.
        universo = rutas.destinos(req.origin, cfg)
    solo, sin = codigos_iata(req.solo), codigos_iata(req.sin)
    if destinos == "any" and solo:
        universo = {k: v for k, v in universo.items() if k in solo}
    if sin:
        universo = {k: v for k, v in universo.items() if k not in sin}

    route = Route(
        origin=req.origin,
        # De donde sales, con su nombre. Estaba escrito "Madrid" a pelo, que
        # era verdad mientras solo se pudiera salir de Madrid: buscar desde
        # Barcelona daba una busqueda titulada "Madrid".
        origin_name=_mundial(req.origin)[0] or req.origin,
        destinations=destinos,
        max_price=req.max_price or 1e6,
        max_price_weekend=req.max_price or 1e6,
        # Sin referencia inventada: si no hay historico de la ruta no hay
        # descuento que ensenar. Antes salia "-90%" comparando con un numero
        # sacado del propio presupuesto, que no significaba nada.
        baseline_price=0,
        baseline_price_weekend=0,
    )

    # El precio se pide para todo el grupo, que es como se compara de verdad.
    search_cfg = {**cfg.search, "adults": max(1, req.adults)}
    weekend_cfg = cfg.weekend
    activos = build_providers(cfg.providers, search_cfg)
    ryanair = next((p for p in activos if p.name == "ryanair"), None)
    wizz = next((p for p in activos if p.name == "wizzair"), None)
    calendarios = next((p for p in activos if p.name == "calendarios"), None)
    google = next((p for p in activos if p.name == "google_flights"), None)

    resultado = SearchResult(request=req, generated_at=date.today().isoformat())
    if not any((ryanair, wizz, google, calendarios)):
        resultado.errors.append("no hay ningun proveedor de vuelos disponible")
        return resultado

    ventanas = _candidate_trips(req, weekend_cfg)
    fechas = ventanas[:max_queries]
    log.info(
        "Busqueda %s: %d ventanas y %d destinos posibles, hasta %s",
        iata or "cualquier destino",
        len(fechas),
        len(universo),
        fechas[-1][0] if fechas else "?",
    )

    encontradas: dict[tuple, FlightOffer] = {}

    def anotar(oferta: FlightOffer) -> None:
        if nombres_dest and oferta.destination not in nombres_dest:
            return
        if req.depart and (oferta.depart_date != req.depart or (
            req.return_date and oferta.return_date != req.return_date
        )):
            return
        if not req.depart and ((req.desde and oferta.depart_date < req.desde) or (
            req.hasta and (oferta.return_date or oferta.depart_date) > req.hasta
        )):
            return
        n, pa = universo.get(oferta.destination, (ciudad, pais))
        oferta.destination_name = oferta.destination_name or n or oferta.destination
        oferta.destination_country = oferta.destination_country or pa
        # El id publico sirve para seguir un precio a lo largo del tiempo,
        # pero no distingue horarios, aerolineas de Google ni dias de vuelta.
        # Se elige la ganadora DESPUES de aplicar las preferencias del viajero.
        clave = (oferta.id, oferta.return_date, oferta.airline, oferta.airline_back,
                 oferta.depart_time, oferta.arrive_time, oferta.return_time,
                 oferta.return_arrive_time, oferta.stops)
        anterior = encontradas.get(clave)
        if anterior is None or oferta.price < anterior.price:
            encontradas[clave] = oferta

    # -- 1. Ryanair -------------------------------------------------------
    if ryanair is not None:
        for salida, regreso in fechas:
            params = {
                **ryanair._base_params(route),
                "outboundDepartureDateFrom": salida.isoformat(),
                "outboundDepartureDateTo": salida.isoformat(),
                "inboundDepartureDateFrom": regreso.isoformat(),
                "inboundDepartureDateTo": regreso.isoformat(),
                "durationFrom": (regreso - salida).days,
                "durationTo": (regreso - salida).days + 1,
            }
            if req.weekend_only and not req.depart and not req.par_de_dias and not req.horas:
                params.update(
                    outboundDepartureTimeFrom=weekend_cfg.get("outbound_after", "15:00"),
                    outboundDepartureTimeTo=weekend_cfg.get("outbound_before", "22:00"),
                    inboundDepartureTimeFrom=weekend_cfg.get("inbound_after", "15:00"),
                    inboundDepartureTimeTo=weekend_cfg.get("inbound_before", "23:59"),
                )
            try:
                for oferta in ryanair._paginate(params, route, 60):
                    if nombres_dest and oferta.destination not in nombres_dest:
                        continue
                    anotar(oferta)
            except Exception as exc:  # noqa: BLE001 - una ventana fallida no tumba la busqueda
                log.warning("Busqueda %s %s: %s", iata, salida, exc)
                resultado.errors.append(f"{salida}: {exc}")
        resultado.errors.extend(getattr(ryanair, "errores", ()))

    # -- 2. Wizz Air ------------------------------------------------------
    # Es la que vuela a Bucarest, Sofia, Tirana o Cluj desde Madrid: justo los
    # destinos que no aparecian por ningun lado.
    if wizz is not None:
        try:
            for oferta in wizz.buscar_fechas(route, list(nombres_dest), _fechas_de_calendario(req, fechas)):
                anotar(oferta)
            resultado.errors.extend(getattr(wizz, "errores", []))
        except Exception as exc:  # noqa: BLE001
            log.warning("Busqueda: Wizz fallo (%s)", exc)
            resultado.errors.append(f"wizzair: {exc}")

    # Solo easyJet publica horas de ambos trayectos en el calendario y
    # sus tarifas corresponden a una reserva de dos personas.
    sueltos = list(getattr(wizz, "sueltos", []))
    if calendarios and universo and admite_calendario:
        try:
            # El presupuesto de Seguimientos limita peticiones, no fechas
            # incluidas en una página que ya hemos descargado.
            calendario = _fechas_de_calendario(req, ventanas, completo=True)
            # Evitar que aeropuertos sin página cuenten para la rotación de rutas.
            objetivos = [d for d in universo if d in con_calendario] or list(universo)
            for oferta in calendarios.buscar_fechas(route, objetivos, calendario):
                anotar(oferta)
            sueltos.extend(calendarios.sueltos)
            resultado.errors.extend(calendarios.errores)
        except Exception as exc:  # noqa: BLE001
            resultado.errors.append(f"calendarios: {exc}")

    # -- 3. Google Flights -------------------------------------------------
    # Aqui salen Iberia, Vueling, ITA, Lufthansa, Tarom, Aer Lingus... todo lo
    # que no tiene una API publica que preguntar.
    if google is not None and universo:
        presupuesto = int(cfg.search.get("google", {}).get("max_queries_search", 90))
        # El triple de candidatas que de consultas: las rutas sin vuelos se
        # saltan y lo ahorrado se gasta en mas fechas de las que si vuelan.
        candidatas = _google_candidatas(
            universo, fechas, encontradas, presupuesto, candidatas=presupuesto * 3
        )
        google.shortlist, google.names = candidatas, dict(universo)
        google.limite = presupuesto
        try:
            for oferta in google.search(route):
                anotar(oferta)
        except Exception as exc:  # noqa: BLE001
            log.warning("Busqueda: Google fallo (%s)", exc)
            resultado.errors.append(f"google: {exc}")
        if getattr(google, "bloqueado", False):
            resultado.errors.append("Google Flights ha limitado las consultas. Puede faltar alguna tarifa.")
        elif any(getattr(google, "stats", {}).get(k) for k in ("incompletas", "errores", "pausadas")):
            resultado.errors.append("Google Flights no pudo leer todas las tarifas. La cobertura es parcial.")

    ofertas = list(encontradas.values())
    from .mixtos import completar_ryanair, mezclar

    if fechas and (req.depart or req.par_de_dias or req.weekend_only):
        n = (fechas[0][1] - fechas[0][0]).days
        noches = (n, n)
    else:
        noches = (req.nights_min, req.nights_max)
    if ryanair:
        cfg_mixtos = {**search_cfg, "nights_min": noches[0], "nights_max": noches[1]}
        sueltos += completar_ryanair(ofertas, sueltos, req.origin, cfg_mixtos, list(nombres_dest))
    exactas = {(a.isoformat(), b.isoformat()) for a, b in ventanas}
    for mixta in mezclar(ofertas, *noches, sueltos=sueltos, origen=req.origin, horarios=bool(req.horas)):
        if (req.depart or req.par_de_dias or req.weekend_only) and (
            mixta.depart_date, mixta.return_date
        ) not in exactas:
            continue
        if (req.desde and mixta.depart_date < req.desde) or (req.hasta and mixta.return_date > req.hasta):
            continue
        ofertas.append(mixta)
    # La llegada de Wizz, con lo que tarda la ruta en otros directos (ver
    # `duraciones.py`): antes de puntuar, que las horas en destino cuentan.
    from . import duraciones as dur

    dur.aprender_de(ofertas)
    dur.completar_llegadas(ofertas)
    dur.guardar()
    for o in ofertas:
        score_offer(o, history, route, weekend_cfg)
        o.useful_hours = useful_hours(o)
    if req.max_price:
        ofertas = [o for o in ofertas if o.price <= req.max_price]
    # Lo de «solo» y «sin» tambien con lo que devuelven Ryanair y Wizz, que
    # contestan con todos sus destinos.
    if destinos == "any" and solo:
        ofertas = [o for o in ofertas if o.destination in solo]
    if sin:
        ofertas = [o for o in ofertas if o.destination not in sin]
    # Con dias fijos, solo los viajes que salen y vuelven esos dias: Google y
    # Wizz devuelven lo mas barato de alrededor y se colaba un martes.
    if req.par_de_dias:
        ofertas = [o for o in ofertas if _en_sus_dias(o, req.par_de_dias)]
    # Y las horas que prefieres: salir por la mañana, volver por la tarde…
    if req.horas:
        franjas = franjas_horarias(req.horas)
        ofertas = [o for o in ofertas if en_sus_horas(o, franjas)]

    # Ryanair, Wizz y Google devuelven el mismo viaje: se fusionan por ruta y
    # fecha como en el scan, quedandose con la mas barata y guardando el resto
    # como alternativa. Sin esto cada destino salia varias veces en la lista.
    from .cli import _dedupe

    ofertas = _dedupe(ofertas)
    ofertas.sort(key=lambda o: o.price)
    resultado.offers = ofertas[:60]
    log.info(
        "Busqueda %s: %d viajes dentro de presupuesto (%d tarifas vistas)",
        iata or "cualquier destino",
        len(resultado.offers),
        len(encontradas),
    )
    return resultado
