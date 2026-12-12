"use client";

import Link from "next/link";
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  getAdminMarketplaceStatus,
  listAdminVariants,
  syncAdminMarketplaceProducts,
  type AdminVariant,
  type MarketplaceStatusResponse,
  type MarketplaceSyncResponse,
} from "../../../../lib/admin-api";
import { formatAmount } from "../../../../lib/format";
import { useLocale } from "../../../../lib/locale-context";

type ProviderChoice = "auto" | "amazon_serpapi" | "amazon_rapidapi" | "ebay";

export default function AdminMarketplaceFeedsPage() {
  const [statusData, setStatusData] = useState<MarketplaceStatusResponse | null>(null);
  const [variants, setVariants] = useState<AdminVariant[]>([]);
  const [loading, setLoading] = useState(true);
  const [syncing, setSyncing] = useState(false);
  const [error, setError] = useState("");
  const [toast, setToast] = useState<{ message: string; kind: "success" | "error" } | null>(null);

  const [query, setQuery] = useState("wireless headphones");
  const [provider, setProvider] = useState<ProviderChoice>("auto");
  const [selectedCountries, setSelectedCountries] = useState<string[]>(["IN", "SG"]);
  const [variantId, setVariantId] = useState("");
  const [mode, setMode] = useState<"LOCAL" | "BULK" | "BOTH">("BOTH");
  const [bulkMoq, setBulkMoq] = useState("10");
  const [limitPerCountry, setLimitPerCountry] = useState("3");
  const [refreshFx, setRefreshFx] = useState(true);
  const [note, setNote] = useState("");
  const [result, setResult] = useState<MarketplaceSyncResponse | null>(null);

  const { locale } = useLocale();
  const bn = locale === "bn";

  const notify = (message: string, kind: "success" | "error" = "success") => {
    setToast({ message, kind });
    window.setTimeout(() => setToast(null), 4500);
  };

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const [statusResponse, variantPage] = await Promise.all([
        getAdminMarketplaceStatus(),
        listAdminVariants({ page_size: 100, active: true }),
      ]);
      setStatusData(statusResponse);
      setVariants(variantPage.items);
      const dbCodes = statusResponse.available_countries.map(item => item.code);
      setSelectedCountries(current => {
        const valid = current.filter(code => dbCodes.includes(code));
        if (valid.length >= 2) return valid;
        const preferred = ["IN", "SG", "MY", "TR"].filter(code => dbCodes.includes(code));
        return preferred.length >= 2 ? preferred.slice(0, 2) : dbCodes.slice(0, 2);
      });
    } catch (reason) {
      setError(
        reason instanceof Error
          ? reason.message
          : (bn ? "মার্কেটপ্লেস ফিড স্ট্যাটাস লোড করা যায়নি।" : "Marketplace feed status could not be loaded."),
      );
    } finally {
      setLoading(false);
    }
  }, [bn]);

  useEffect(() => {
    void load();
  }, [load]);

  const activeProviderMeta = useMemo(
    () => statusData?.providers.find(item => item.provider === provider) ?? null,
    [provider, statusData],
  );

  const toggleCountry = (code: string) => {
    setSelectedCountries(current =>
      current.includes(code) ? current.filter(item => item !== code) : [...current, code],
    );
  };

  const handleProviderChange = (next: ProviderChoice) => {
    setProvider(next);
    if (next !== "auto" && statusData) {
      const match = statusData.providers.find(item => item.provider === next);
      if (match && match.default_countries.length > 0) {
        setSelectedCountries(match.default_countries);
      }
    }
  };

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!query.trim() || selectedCountries.length === 0) return;
    setSyncing(true);
    setError("");
    try {
      const response = await syncAdminMarketplaceProducts({
        query: query.trim(),
        countries: selectedCountries,
        provider,
        variant_id: variantId ? Number(variantId) : null,
        limit_per_country: Number(limitPerCountry) || 3,
        mode,
        bulk_moq: Number(bulkMoq) || 10,
        refresh_fx: refreshFx,
        note: note.trim() || undefined,
      });
      setResult(response);
      if (response.ok) {
        notify(
          bn
            ? `${response.countries_synced.length}টি দেশ থেকে ${response.offers_created + response.offers_updated}টি লাইভ অফার সিঙ্ক হয়েছে।`
            : `Synced ${response.offers_created + response.offers_updated} live offers across ${response.countries_synced.length} countries.`,
          Object.keys(response.countries_failed).length ? "error" : "success",
        );
        await load();
      } else {
        notify(
          response.error || (bn ? "লাইভ প্রোডাক্ট সিঙ্ক ব্যর্থ হয়েছে।" : "Live product sync failed."),
          "error",
        );
      }
    } catch (reason) {
      const message =
        reason instanceof Error
          ? reason.message
          : (bn ? "লাইভ প্রোডাক্ট সিঙ্ক করা যায়নি।" : "Live product sync request failed.");
      setError(message);
      notify(message, "error");
    } finally {
      setSyncing(false);
    }
  };

  if (loading && !statusData) {
    return (
      <div className="admin-auth-check" aria-live="polite">
        <span className="admin-spinner" aria-hidden />
        {bn ? "মার্কেটপ্লেস ফিড লোড হচ্ছে…" : "Loading marketplace feeds…"}
      </div>
    );
  }

  return (
    <div className="admin-page">
      <nav className="admin-subnav" aria-label={bn ? "Supply section" : "Supply sections"}>
        <Link href="/admin/suppliers">{bn ? "সাপ্লায়ার" : "Suppliers"}</Link>
        <Link href="/admin/suppliers/offers">{bn ? "অফার" : "Offers"}</Link>
        <Link className="admin-subnav--active" href="/admin/suppliers/feeds">
          {bn ? "লাইভ মার্কেটপ্লেস সিঙ্ক" : "Live marketplace feeds"}
        </Link>
      </nav>

      <header className="admin-page-header">
        <div>
          <p className="admin-eyebrow">{bn ? "মাল্টি-কান্ট্রি লাইভ প্রোডাক্ট ফিড" : "Multi-country live product feeds"}</p>
          <h1>{bn ? "Amazon ও eBay লাইভ প্রোডাক্ট সিঙ্ক" : "Amazon & eBay live product sync"}</h1>
          <p>
            {bn
              ? "অন্তত ২টি দেশের আসল মার্কেটপ্লেস দাম এনে verified API offer হিসেবে ক্যাটালগে যোগ করুন।"
              : "Pull live product offers from two or more countries and store them as verified API supplier offers."}
          </p>
        </div>
        <div className="admin-toolbar">
          <button className="admin-button admin-button--secondary" type="button" onClick={() => void load()} disabled={loading || syncing}>
            {bn ? "স্ট্যাটাস রিফ্রেশ" : "Refresh status"}
          </button>
        </div>
      </header>

      {error ? (
        <div className="admin-alert admin-alert--error" role="alert">
          <strong>{bn ? "ত্রুটি" : "Error"}</strong>
          <span>{error}</span>
        </div>
      ) : null}

      {statusData ? (
        <section className="admin-kpi-grid" aria-label={bn ? "প্রোভাইডার স্ট্যাটাস" : "Provider status"}>
          {statusData.providers.map(item => (
            <article className="admin-kpi" key={item.provider}>
              <div>
                <span>{item.label}</span>
                <span className={`admin-status admin-status--${item.configured ? "active" : "inactive"}`}>
                  {item.configured ? (bn ? "কনফিগার্ড" : "CONFIGURED") : (bn ? "কী সেট নেই" : "NOT CONFIGURED")}
                </span>
              </div>
              <strong>{item.active_db_countries.join(" · ") || "—"}</strong>
              <small>
                {bn ? "প্রয়োজনীয় env: " : "Env vars: "}
                {item.setup_env_vars.join(", ")}
              </small>
            </article>
          ))}
          <article className="admin-kpi">
            <div>
              <span>{bn ? "লাইভ API কভারেজ" : "Live API coverage"}</span>
            </div>
            <strong>
              {statusData.live_countries_count} {bn ? "দেশ" : "countries"}
            </strong>
            <small>
              {Object.keys(statusData.api_offers_by_country).length
                ? Object.entries(statusData.api_offers_by_country)
                    .map(([code, count]) => `${code}: ${count}`)
                    .join(" · ")
                : (bn ? "এখনো কোনো API অফার সিঙ্ক হয়নি" : "No live API offers synced yet")}
            </small>
          </article>
        </section>
      ) : null}

      <section className="admin-card">
        <h2>{bn ? "নতুন মাল্টি-কান্ট্রি সিঙ্ক চালান" : "Run multi-country sync"}</h2>
        <p>
          {bn
            ? "একটি প্রোডাক্ট নাম লিখে ২ বা ততোধিক দেশ সিলেক্ট করুন। নতুন তুলনামূলক প্রোডাক্ট তৈরি হবে অথবা বিদ্যমান কোনো ভ্যারিয়েন্টে লাইভ অফার যুক্ত হবে।"
            : "Enter a product search query and pick 2+ countries to create a unified multi-country product or update an existing variant."}
        </p>

        <form className="admin-modal__form" onSubmit={submit}>
          <div className="admin-form-grid">
            <label>
              <span>{bn ? "প্রোডাক্ট সার্চ কুয়েরি" : "Product search query"}</span>
              <input
                type="text"
                minLength={2}
                maxLength={120}
                required
                value={query}
                onChange={event => setQuery(event.target.value)}
                placeholder={bn ? "যেমন: Sony WH-1000XM5 বা USB-C hub" : "e.g. Sony WH-1000XM5 or USB-C hub"}
              />
            </label>

            <label>
              <span>{bn ? "মার্কেটপ্লেস প্রোভাইডার" : "Marketplace provider"}</span>
              <select value={provider} onChange={event => handleProviderChange(event.target.value as ProviderChoice)}>
                <option value="auto">{bn ? "অটো (কনফিগার্ড প্রোভাইডার)" : "Auto (configured providers)"}</option>
                <option value="amazon_serpapi">Amazon (SerpApi)</option>
                <option value="amazon_rapidapi">Amazon (RapidAPI)</option>
                <option value="ebay">eBay Browse API (Official)</option>
              </select>
            </label>

            <label>
              <span>{bn ? "অফার মোড" : "Offer mode"}</span>
              <select value={mode} onChange={event => setMode(event.target.value as "LOCAL" | "BULK" | "BOTH")}>
                <option value="BOTH">{bn ? "BOTH — রিটেইল (AIR) + হোলসেল (SEA)" : "BOTH — Retail (AIR) + Wholesale (SEA)"}</option>
                <option value="BULK">{bn ? "BULK — শুধু হোলসেল (SEA)" : "BULK — Wholesale only (SEA)"}</option>
                <option value="LOCAL">{bn ? "LOCAL — শুধু রিটেইল (AIR)" : "LOCAL — Retail only (AIR)"}</option>
              </select>
            </label>

            <label>
              <span>{bn ? "হোলসেল MOQ (BULK)" : "Wholesale MOQ (BULK)"}</span>
              <input
                type="number"
                min={1}
                max={1000}
                required
                disabled={mode === "LOCAL"}
                value={bulkMoq}
                onChange={event => setBulkMoq(event.target.value)}
              />
            </label>

            <label>
              <span>{bn ? "প্রতি দেশে অফার সংখ্যা" : "Offers per country"}</span>
              <input
                type="number"
                min={1}
                max={10}
                required
                value={limitPerCountry}
                onChange={event => setLimitPerCountry(event.target.value)}
              />
            </label>
          </div>

          <fieldset style={{ border: "1px solid var(--border, #d7dde5)", borderRadius: 10, padding: "12px 14px" }}>
            <legend style={{ padding: "0 6px", fontWeight: 600 }}>
              {bn ? "উৎস দেশ নির্বাচন করুন (কমপক্ষে ২টি বেছে নিন)" : "Select origin countries (pick 2+ for comparison)"}
            </legend>
            <div style={{ display: "flex", flexWrap: "wrap", gap: 12, marginTop: 6 }}>
              {(statusData?.available_countries || []).map(country => {
                const supported = !activeProviderMeta || activeProviderMeta.supported_countries.includes(country.code);
                const checked = selectedCountries.includes(country.code);
                return (
                  <label
                    key={country.code}
                    style={{
                      display: "inline-flex",
                      alignItems: "center",
                      gap: 6,
                      opacity: supported ? 1 : 0.45,
                      cursor: "pointer",
                    }}
                  >
                    <input
                      type="checkbox"
                      checked={checked}
                      onChange={() => toggleCountry(country.code)}
                    />
                    <span>
                      <strong>{country.code}</strong> · {country.name}
                    </span>
                  </label>
                );
              })}
            </div>
          </fieldset>

          <div className="admin-form-grid">
            <label>
              <span>{bn ? "বিদ্যমান ভ্যারিয়েন্টে যুক্ত করুন (ঐচ্ছিক)" : "Attach to existing variant (optional)"}</span>
              <select value={variantId} onChange={event => setVariantId(event.target.value)}>
                <option value="">
                  {bn ? "নতুন মাল্টি-কান্ট্রি প্রোডাক্ট তৈরি/আপডেট করুন" : "Create / update unified multi-country product"}
                </option>
                {variants.map(item => (
                  <option key={item.id} value={item.id}>
                    #{item.id} · {item.product_name} ({item.variant_name || item.sku || "Standard"})
                  </option>
                ))}
              </select>
            </label>

            <label>
              <span>{bn ? "অডিট নোট (ঐচ্ছিক)" : "Audit note (optional)"}</span>
              <input
                type="text"
                maxLength={1000}
                value={note}
                onChange={event => setNote(event.target.value)}
                placeholder={bn ? "যেমন: ভারত ও সিঙ্গাপুরের লাইভ দাম সিঙ্ক" : "e.g. Sync live IN + SG market prices"}
              />
            </label>
          </div>

          <label style={{ display: "inline-flex", alignItems: "center", gap: 8 }}>
            <input
              type="checkbox"
              checked={refreshFx}
              onChange={event => setRefreshFx(event.target.checked)}
            />
            <span>
              {bn
                ? "নতুন মুদ্রা (INR/MYR/TRY) যোগ করে ExchangeRate-API থেকে লাইভ FX রিফ্রেশ করুন"
                : "Auto-add missing currencies (INR/MYR/TRY) and refresh live FX rates"}
            </span>
          </label>

          <div className="admin-modal__actions">
            <button
              className="admin-button admin-button--primary"
              type="submit"
              disabled={syncing || query.trim().length < 2 || selectedCountries.length === 0}
            >
              {syncing
                ? (bn ? "লাইভ ডেটা আনা হচ্ছে…" : "Syncing live offers…")
                : (bn ? "লাইভ প্রোডাক্ট সিঙ্ক করুন" : "Sync live products")}
            </button>
          </div>
        </form>
      </section>

      {result ? (
        <section className="admin-card admin-list-card">
          <div className="admin-page-header" style={{ marginBottom: 12 }}>
            <div>
              <h2>{bn ? "সর্বশেষ সিঙ্ক ফলাফল" : "Latest sync result"}</h2>
              <p>
                {result.product_name ? (
                  <>
                    <strong>{result.product_name}</strong>
                    {" · "}
                    {bn ? "নতুন অফার:" : "Created:"} {result.offers_created}
                    {" · "}
                    {bn ? "আপডেট:" : "Updated:"} {result.offers_updated}
                    {result.currencies_added.length ? ` · +FX: ${result.currencies_added.join(", ")}` : ""}
                  </>
                ) : (
                  result.error || (bn ? "কোনো অফার সিঙ্ক হয়নি।" : "No offers were synced.")
                )}
              </p>
            </div>
            {result.product_slug ? (
              <Link className="admin-button admin-button--secondary" href={`/products/${result.product_slug}`}>
                {bn ? "স্টোরফ্রন্টে তুলনা দেখুন" : "View comparison on storefront"}
              </Link>
            ) : null}
          </div>

          {Object.keys(result.countries_failed).length > 0 ? (
            <div className="admin-alert admin-alert--error" role="alert" style={{ marginBottom: 12 }}>
              <strong>{bn ? "কিছু দেশে ত্রুটি হয়েছে" : "Some countries reported errors"}</strong>
              <span>
                {Object.entries(result.countries_failed)
                  .map(([code, reason]) => `${code}: ${reason}`)
                  .join(" | ")}
              </span>
            </div>
          ) : null}

          {Object.keys(result.items_by_country).length > 0 ? (
            <div className="admin-table-wrap">
              <table className="admin-data-table">
                <thead>
                  <tr>
                    <th>{bn ? "দেশ" : "Country"}</th>
                    <th>{bn ? "মোড / MOQ" : "Mode / MOQ"}</th>
                    <th>{bn ? "প্রোভাইডার" : "Provider"}</th>
                    <th>{bn ? "প্রোডাক্ট" : "Item"}</th>
                    <th>{bn ? "সাপ্লায়ার" : "Seller"}</th>
                    <th>{bn ? "মূল্য" : "Origin price"}</th>
                    <th>{bn ? "অবস্থা" : "Action"}</th>
                  </tr>
                </thead>
                <tbody>
                  {Object.entries(result.items_by_country).flatMap(([code, items]) =>
                    items.map(item => (
                      <tr key={`${code}-${item.offer_id}`}>
                        <td><strong>{code}</strong></td>
                        <td>{item.mode || "LOCAL"} · MOQ {item.moq ?? 1}</td>
                        <td>{item.provider}</td>
                        <td>
                          {item.source_url ? (
                            <a href={item.source_url} target="_blank" rel="noreferrer">
                              {item.title}
                            </a>
                          ) : (
                            item.title
                          )}
                        </td>
                        <td>{item.seller}</td>
                        <td>
                          {item.currency} {formatAmount(item.price_origin)}
                        </td>
                        <td>
                          <span className="admin-status admin-status--active">{item.action.toUpperCase()}</span>
                        </td>
                      </tr>
                    )),
                  )}
                </tbody>
              </table>
            </div>
          ) : null}
        </section>
      ) : null}

      {toast ? (
        <div className={`admin-toast admin-toast--${toast.kind}`} role="status">
          {toast.message}
        </div>
      ) : null}
    </div>
  );
}
