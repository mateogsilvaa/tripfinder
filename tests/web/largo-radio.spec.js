const { test, expect } = require("@playwright/test");

const montreal = {
  id: "calendarios-MAD-YUL-20990201", provider: "calendarios", airline: "Air Canada",
  origin: "MAD", origin_name: "Madrid", destination: "YUL", destination_name: "Montréal",
  destination_country: "Canadá", depart_date: "2099-02-01", return_date: "2099-02-09", nights: 8,
  price: 564, adults: 1, currency: "EUR", score: 78, stops: null, long_haul: true,
  deep_link: "https://www.aircanada.com/en-es/flights-from-madrid-to-montreal",
};
const cerca = {
  ...montreal, id: "calendarios-MAD-LIS-20990201", destination: "LIS", destination_name: "Lisboa",
  destination_country: "Portugal", airline: "TAP Air Portugal", long_haul: false,
  return_date: "2099-02-03", nights: 2, price: 78, deep_link: "https://www.flytap.com/",
};
const ficha = `#offer-${montreal.id}`;

async function tablon(page, soloEnCompleto = false) {
  const datos = (offers) => ({ offers, count: offers.length, generated_at: "2099-01-15" });
  await page.route("**/data/offers.json*", (r) =>
    r.fulfill({ json: datos(soloEnCompleto ? [cerca] : [cerca, montreal]) })
  );
  await page.route("**/data/tablon/MAD.json*", (r) => r.fulfill({ json: datos([cerca, montreal]) }));
  await page.route("**/data/continentes.json*", (r) =>
    r.fulfill({ json: { Europa: "LIS", "América del Norte": "YUL" } })
  );
}

test("el enlace de largo radio abre el vuelo aunque haya otro origen y país guardados", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.addInitScript(() => {
    localStorage.setItem("tf_desde", "BCN");
    localStorage.setItem("tf_paises", '["IT"]');
  });
  await page.route("**/data/tablon/BCN.json*", (r) => r.fulfill({ json: { offers: [cerca] } }));
  await tablon(page);
  await page.goto(`/index.html?offer=${montreal.id}`, { waitUntil: "domcontentloaded" });
  await expect(page.locator(ficha)).toBeVisible();
  await expect(page.locator("#cont")).toHaveValue("__lejos__");
  await expect(page.locator("#mundoBtn")).toHaveText("Otros continentes");
  await expect(page.locator(`${ficha} a[href*="aircanada.com"]`)).toHaveAttribute("href", montreal.deep_link);
  expect(await page.evaluate(() => [localStorage.tf_desde, localStorage.tf_paises])).toEqual(["BCN", '["IT"]']);
});

test("el vuelo del enlace también se encuentra si llega en el tablón completo", async ({ page }) => {
  await tablon(page, true);
  await page.goto(`/index.html?offer=${montreal.id}`, { waitUntil: "domcontentloaded" });
  await expect(page.locator(ficha)).toBeVisible();
  await expect(page.locator("#cont")).toHaveValue("__lejos__");
});

test("al llegar el precio actual sustituye al antiguo del enlace compartido", async ({ page }) => {
  await tablon(page, true);
  const anterior = Buffer.from(JSON.stringify({ ...montreal, price: 700 })).toString("base64url");
  await page.goto(`/index.html?offer=${montreal.id}&v=${anterior}`, { waitUntil: "domcontentloaded" });
  await expect(page.locator(`#hero ${ficha}`)).toContainText("564");
  await expect(page.locator("#compartido")).toHaveCount(0);
  await expect(page.locator(ficha)).toHaveCount(1);
});

test("al filtrar por Canadá aparece Montreal y se mantiene el límite de precio", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("tf_paises", '["CA"]'));
  await tablon(page);
  await page.goto("/index.html", { waitUntil: "domcontentloaded" });
  await expect(page.locator(ficha)).toBeVisible();
  await expect(page.locator(`#offer-${cerca.id}`)).toHaveCount(0);
  await page.locator("#price").fill("200");
  await expect(page.locator(ficha)).toHaveCount(0);
});

test("Montreal sale por nombre, código y continente sin cambiar la portada por defecto", async ({ page }) => {
  await tablon(page);
  await page.goto("/index.html", { waitUntil: "domcontentloaded" });
  await expect(page.locator(`#offer-${cerca.id}`)).toBeVisible();
  await expect(page.locator(ficha)).toHaveCount(0);
  for (const q of ["Montreal", "YUL", "canada"]) {
    await page.locator("#q").fill(q);
    await expect(page.locator(ficha)).toBeVisible();
  }
  await page.locator("#q").fill("");
  await page.locator("#mundoBtn").click();
  await page.locator('.mundo-zona[data-zona="América del Norte"]').click();
  await expect(page.locator(ficha)).toBeVisible();
  await expect(page.locator(`#offer-${cerca.id}`)).toHaveCount(0);
});
