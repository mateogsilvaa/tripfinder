/* Filtrar el tablón por la hora de salida, los viajes con ida y vuelta en
   compañías distintas, y la lente de la barra cuando el gesto se corta. */
const { test, expect } = require("@playwright/test");
const fs = require("node:fs");
const path = require("node:path");

const BASE = JSON.parse(fs.readFileSync(path.join(__dirname, "datos", "offers.json"), "utf8"));

const MIXTO = {
  ...BASE.offers[1],
  id: "mixto-MAD-BUD-20270108",
  provider: "mixto",
  destination: "BUD",
  destination_name: "Budapest",
  destination_country: "Hungría",
  depart_time: "07:15",
  airline: "Ryanair",
  airline_back: "Wizz Air",
  deep_link: "https://www.ryanair.com/ida",
  deep_link_back: "https://www.wizzair.com/vuelta",
  price: 45,
  score: 70,
};

const SEPARADOS = {
  ...MIXTO, id: "calendarios-MAD-RIX-20270108", provider: "calendarios",
  destination: "RIX", destination_name: "Riga", destination_country: "Letonia",
  airline: "airBaltic", airline_back: "", airline_link: "",
  deep_link: "https://example.com/mad-rix", deep_link_back: "https://example.com/rix-mad",
  depart_time: "", arrive_time: "", return_time: "", return_arrive_time: "", stops: null,
};

const servir = (page, offers) =>
  page.route("**/data/offers.json*", (r) =>
    r.fulfill({ contentType: "application/json", body: JSON.stringify({ ...BASE, offers }) })
  );

const ciudades = (page) => page.locator("#hero .ticket .dest, .brow .city").allTextContents();

test("el filtro de salida deja solo lo que sale en esa franja", async ({ page }) => {
  await servir(page, [...BASE.offers, MIXTO]);
  await page.goto("/index.html", { waitUntil: "domcontentloaded" });
  await expect(page.locator(".brow").first()).toBeVisible();
  await page.selectOption("#hora", "6-12");
  await expect.poll(async () => (await ciudades(page)).join("|")).toContain("Budapest");
  const quedan = await ciudades(page);
  // Las de ejemplo salen por la tarde (o sin hora): con «mañana» solo queda la de las 07:15.
  expect(quedan.filter((c) => /Bergamo|Manchester|Lanzarote/.test(c))).toEqual([]);
  await page.selectOption("#hora", "");
  await expect.poll(async () => (await ciudades(page)).length).toBeGreaterThan(2);
});

test("ida con una compañía y vuelta con otra: lo dice y da los dos enlaces", async ({ page }) => {
  await servir(page, [...BASE.offers, MIXTO]);
  await page.goto("/index.html", { waitUntil: "domcontentloaded" });
  // El de ejemplo de Bérgamo puntúa más: Budapest va en el feed, no arriba.
  const fila = page.locator(".brow", { hasText: "Budapest" });
  await expect(fila).toContainText("Ryanair + Wizz Air");
  await fila.locator(".city").click();
  await expect(fila.locator(".det-acciones")).toContainText("Ida con Ryanair");
  await expect(fila.locator('a[href="https://www.wizzair.com/vuelta"]')).toContainText("Vuelta con Wizz Air");
});

test("dos billetes de la misma compañía conservan su enlace en el destacado", async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 800 });
  await servir(page, [SEPARADOS]);
  await page.goto("/index.html", { waitUntil: "domcontentloaded" });
  const ficha = page.locator("#hero .ticket");
  await expect(ficha).toContainText("escalas por confirmar");
  await expect(ficha).not.toContainText("directo");
  await expect(ficha).not.toContainText("airBaltic + airBaltic");
  await expect(ficha.getByRole("link", { name: "Ida con airBaltic" })).toHaveAttribute("href", SEPARADOS.deep_link);
  await expect(ficha.getByRole("link", { name: "Vuelta con airBaltic" })).toHaveAttribute("href", SEPARADOS.deep_link_back);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(360);
});

test("al seguir un vuelo se conservan ambos enlaces aunque sean de la misma compañía", async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem("tf_sesion", JSON.stringify({ uid: "u-prueba", user: "prueba", name: "Prueba" }));
  });
  await servir(page, [SEPARADOS]);
  await page.goto("/index.html", { waitUntil: "domcontentloaded" });
  const seguir = page.locator("#hero [data-fav]");
  await seguir.click();
  await expect(seguir).toHaveAttribute("aria-pressed", "true");
  await page.goto("/seguimientos.html", { waitUntil: "domcontentloaded" });
  const enlaces = page.locator("#favoritos .favacc a");
  await expect(enlaces).toHaveCount(2);
  await expect(enlaces.first()).toHaveAttribute("href", SEPARADOS.deep_link);
  await expect(enlaces.last()).toHaveAttribute("href", SEPARADOS.deep_link_back);
});

test("un precio de ida y vuelta sin escalas confirmadas mantiene un solo enlace", async ({ page }) => {
  await servir(page, [{ ...SEPARADOS, deep_link_back: "" }]);
  await page.goto("/index.html", { waitUntil: "domcontentloaded" });
  const ficha = page.locator("#hero .ticket");
  await expect(ficha).toContainText("escalas por confirmar");
  await expect(ficha.getByRole("link", { name: "Ver vuelo" })).toHaveAttribute("href", SEPARADOS.deep_link);
  await expect(ficha.getByRole("link", { name: /Vuelta con/ })).toHaveCount(0);
});

test("no se duplica un enlace de ida y vuelta ni se reducen cuatro tramos a dos", async ({ page }) => {
  await page.goto("/index.html", { waitUntil: "domcontentloaded" });
  const casos = await page.evaluate(async (o) => {
    const { dosBilletes } = await import("./js/propuesta-vuelo.js");
    return [
      dosBilletes({ ...o, deep_link_back: o.deep_link }),
      dosBilletes({ ...o, via: "BLQ" }),
      dosBilletes({ ...o, provider: "escala" }),
      dosBilletes({ ...o, id: "escala-MAD-BLQ-BCN" }),
      dosBilletes({ ...o, airline_back: o.airline }),
    ];
  }, SEPARADOS);
  expect(casos).toEqual([false, false, false, false, true]);
});

test("el detalle y las alternativas ofrecen los dos billetes sin duplicar la compañía", async ({ page }) => {
  const otra = { ...SEPARADOS, airline: "AEGEAN", airline_back: "AEGEAN",
    deep_link: "https://example.com/a", deep_link_back: "https://example.com/b" };
  await servir(page, [BASE.offers[1], { ...SEPARADOS, alternatives: [otra] }]);
  await page.goto("/index.html", { waitUntil: "domcontentloaded" });
  const fila = page.locator(".brow", { hasText: "Riga" });
  await fila.press("Enter");
  await expect(fila.locator(".det-nota")).toContainText("escalas por confirmar");
  await expect(fila.locator(".det-nota")).toContainText("por separado");
  await expect(fila.locator(".det-acciones a.det-ver")).toHaveCount(2);
  await expect(fila.getByRole("link", { name: "Vuelta con airBaltic" })).toHaveAttribute("href", SEPARADOS.deep_link_back);
  await expect(fila.locator(".alts a")).toHaveCount(2);
  await expect(fila.locator(".alts a").last()).toHaveAttribute("href", otra.deep_link_back);
});

test("las escalas sin confirmar sobreviven al compartir y no pasan por directos", async ({ page }) => {
  await page.goto("/index.html", { waitUntil: "domcontentloaded" });
  const datos = await page.evaluate(async (oferta) => {
    const compartir = await import("./js/compartir.js");
    const motor = await import("./js/motor.js");
    const { propuestaDeVuelo } = await import("./js/propuesta-vuelo.js");
    const recibida = compartir.vueloDelEnlace(new URL(compartir.enlaceDe(oferta)).searchParams);
    return {
      escalas: recibida.stops,
      vueloVuelta: recibida.deep_link_back,
      horario: propuestaDeVuelo(recibida).horario,
      filtro: [null, 0, undefined, 1].map((stops) => motor.pasaLosFiltros({ ...oferta, stops }, { directo: true }, 500)),
    };
  }, SEPARADOS);
  expect(datos.escalas).toBeNull();
  expect(datos.vueloVuelta).toBe(SEPARADOS.deep_link_back);
  expect(datos.horario).toContain("escalas por confirmar");
  expect(datos.filtro).toEqual([false, true, true, false]);
});

test("si el gesto se corta a medias, la lente vuelve a su pestaña", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/index.html", { waitUntil: "domcontentloaded" });
  const barra = page.locator(".tabbar");
  await expect(barra.locator(".tab-lente")).toBeAttached();
  const antes = await barra.locator(".tab-lente").evaluate((l) => l.style.transform);
  const caja = await barra.boundingBox();
  await barra.dispatchEvent("pointerdown", { pointerId: 7, clientX: caja.x + 40, button: 0, pointerType: "touch" });
  await barra.dispatchEvent("pointermove", { pointerId: 7, clientX: caja.x + 200, pointerType: "touch" });
  expect(await barra.locator(".tab-lente").evaluate((l) => l.style.transform)).not.toBe(antes);
  await barra.dispatchEvent("pointercancel", { pointerId: 7, clientX: caja.x + 200, pointerType: "touch" });
  await expect.poll(() => barra.locator(".tab-lente").evaluate((l) => l.style.transform)).toBe(antes);
  await expect(page.locator("html")).not.toHaveClass(/tf-arrastrando/);
});
