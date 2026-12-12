import { expect, test } from "@playwright/test";

test("admin syncs live multi-country marketplace offers from the feeds screen", async ({ page }) => {
  let synced = false;
  const captured: { syncBody: Record<string, unknown> | null } = { syncBody: null };

  await page.route("**/api/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();

    if (path === "/api/auth/session/") {
      return route.fulfill({
        json: {
          authenticated: true,
          can_refresh: true,
          user: { id: 7, username: "marketplace-admin", role: "admin" },
        },
      });
    }

    if (path === "/api/admin/marketplace/status/" && method === "GET") {
      return route.fulfill({
        json: {
          any_configured: true,
          providers: [
            {
              provider: "amazon_serpapi",
              label: "Amazon (SerpApi)",
              configured: true,
              supported_countries: ["IN", "SG", "TR", "US", "GB", "AE"],
              active_db_countries: ["IN", "SG", "TR"],
              default_countries: ["IN", "SG"],
              setup_env_vars: ["CATALOG_SERPAPI_API_KEY"],
            },
            {
              provider: "amazon_rapidapi",
              label: "Amazon (RapidAPI Real-Time)",
              configured: false,
              supported_countries: ["IN", "SG", "TR", "US", "GB", "AE"],
              active_db_countries: ["IN", "SG", "TR"],
              default_countries: ["IN", "SG"],
              setup_env_vars: ["CATALOG_RAPIDAPI_KEY", "CATALOG_RAPIDAPI_AMAZON_HOST"],
            },
            {
              provider: "ebay",
              label: "eBay Browse API (Official)",
              configured: false,
              supported_countries: ["SG", "MY", "US", "GB", "AU"],
              active_db_countries: ["SG", "MY"],
              default_countries: ["SG", "MY"],
              setup_env_vars: ["CATALOG_EBAY_CLIENT_ID", "CATALOG_EBAY_CLIENT_SECRET"],
            },
          ],
          available_countries: [
            { id: 4, code: "IN", name: "India" },
            { id: 2, code: "SG", name: "Singapore" },
            { id: 6, code: "TR", name: "Turkey" },
          ],
          api_offers_by_country: synced ? { IN: 2, SG: 2 } : {},
          live_countries_count: synced ? 2 : 0,
        },
      });
    }

    if (path === "/api/admin/variants/" && method === "GET") {
      return route.fulfill({
        json: { items: [], total: 0, page: 1, page_size: 100, pages: 1 },
      });
    }

    if (path === "/api/admin/marketplace/sync/" && method === "POST") {
      synced = true;
      captured.syncBody = request.postDataJSON() as Record<string, unknown>;
      return route.fulfill({
        json: {
          ok: true,
          provider_requested: "auto",
          query: "Anker USB-C Hub",
          product_id: 612,
          product_slug: "live-anker-usb-c-hub",
          product_name: "Anker Usb-C Hub",
          variant_id: 612,
          countries_requested: ["IN", "SG"],
          countries_synced: ["IN", "SG"],
          countries_failed: {},
          providers_used: { IN: "amazon_serpapi", SG: "amazon_serpapi" },
          offers_created: 4,
          offers_updated: 0,
          currencies_added: ["INR"],
          fx_refreshed: true,
          items_by_country: {
            IN: [
              {
                offer_id: 101,
                action: "created",
                mode: "LOCAL",
                moq: 1,
                provider: "amazon_serpapi",
                external_id: "B0INHUB1",
                title: "Anker 8-in-1 USB-C Hub (IN)",
                seller: "Amazon IN Marketplace",
                price_origin: "4498.00",
                currency: "INR",
                source_url: "https://www.amazon.in/dp/B0INHUB1",
              },
              {
                offer_id: 102,
                action: "created",
                mode: "BULK",
                moq: 10,
                provider: "amazon_serpapi",
                external_id: "B0INHUB1",
                title: "Anker 8-in-1 USB-C Hub (IN)",
                seller: "Amazon IN Marketplace",
                price_origin: "4498.00",
                currency: "INR",
                source_url: "https://www.amazon.in/dp/B0INHUB1",
              },
            ],
            SG: [
              {
                offer_id: 103,
                action: "created",
                mode: "LOCAL",
                moq: 1,
                provider: "amazon_serpapi",
                external_id: "B0SGHUB1",
                title: "Anker 8-in-1 USB-C Hub (SG)",
                seller: "Amazon SG Marketplace",
                price_origin: "73.31",
                currency: "SGD",
                source_url: "https://www.amazon.sg/dp/B0SGHUB1",
              },
              {
                offer_id: 104,
                action: "created",
                mode: "BULK",
                moq: 10,
                provider: "amazon_serpapi",
                external_id: "B0SGHUB1",
                title: "Anker 8-in-1 USB-C Hub (SG)",
                seller: "Amazon SG Marketplace",
                price_origin: "73.31",
                currency: "SGD",
                source_url: "https://www.amazon.sg/dp/B0SGHUB1",
              },
            ],
          },
          error: null,
        },
      });
    }

    return route.fulfill({ status: 404, json: { detail: `Unhandled mock path: ${path}` } });
  });

  await page.goto("/admin/suppliers/feeds");

  await expect(page.getByRole("heading", { name: /Amazon & eBay live product sync/i })).toBeVisible();
  await expect(page.getByText("Amazon (SerpApi)")).toBeVisible();
  await expect(page.getByText("CONFIGURED")).toBeVisible();

  await page.getByLabel(/Product search query/i).fill("Anker USB-C Hub");
  await page.getByRole("button", { name: /Sync live products/i }).click();

  await expect(page.getByText("Anker 8-in-1 USB-C Hub (IN)").first()).toBeVisible();
  await expect(page.getByText("Anker 8-in-1 USB-C Hub (SG)").first()).toBeVisible();
  await expect(page.getByRole("link", { name: /View comparison on storefront/i })).toHaveAttribute(
    "href",
    "/products/live-anker-usb-c-hub",
  );
  expect(captured.syncBody?.mode).toBe("BOTH");
  expect(captured.syncBody?.bulk_moq).toBe(10);
});
