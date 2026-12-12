"""Multi-country live marketplace product sync adapters.

Supports fetching real product offers across multiple origin countries from:
- Amazon via SerpApi (free tier, supports IN, SG, TR, US, GB, AE)
- Amazon via RapidAPI Real-Time Amazon Data (free tier, supports IN, SG, TR, US, GB, AE)
- Official eBay Browse API v1 (free OAuth2 developer access, supports SG, MY, US, GB, AU)

Synced offers are stored as `SellerOffer` rows with `price_source = "api"`,
`source_reference`, `source_url`, `verified_at`, and `valid_until`, so the
existing deterministic landed-cost and freshness policy engine treats them as
live verified supplier inputs without changing any quote math.
"""

from __future__ import annotations

import base64
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import Settings
from ..models import Category, Country, CurrencyRate, Product, ProductVariant, Seller, SellerOffer
from .pricing import refresh_currency_rates, utc_now

logger = logging.getLogger(__name__)

LIVE_CATEGORY_SLUG = "live-marketplace-imports"
LIVE_CATEGORY_NAME = "Live Marketplace Imports"
USER_AGENT = "SourceAI-MarketplaceSync/1.0"

AMAZON_COUNTRY_DOMAINS: dict[str, tuple[str, str]] = {
    "IN": ("amazon.in", "INR"),
    "SG": ("amazon.sg", "SGD"),
    "TR": ("amazon.com.tr", "TRY"),
    "US": ("amazon.com", "USD"),
    "GB": ("amazon.co.uk", "GBP"),
    "AE": ("amazon.ae", "AED"),
}

EBAY_COUNTRY_MARKETPLACES: dict[str, tuple[str, str]] = {
    "SG": ("EBAY_SG", "SGD"),
    "MY": ("EBAY_MY", "MYR"),
    "US": ("EBAY_US", "USD"),
    "GB": ("EBAY_GB", "GBP"),
    "AU": ("EBAY_AU", "AUD"),
}

# Conservative fallback BDT rates used only if a synced currency is missing
# from pricing_currency_rates AND the live ExchangeRate-API refresh cannot be
# reached during sync. When live FX succeeds, these rows are immediately
# replaced with live api-verified rates.
FALLBACK_BDT_RATES: dict[str, Decimal] = {
    "USD": Decimal("121.50000000"),
    "CNY": Decimal("16.80000000"),
    "SGD": Decimal("89.20000000"),
    "THB": Decimal("3.35000000"),
    "INR": Decimal("1.44000000"),
    "MYR": Decimal("27.20000000"),
    "TRY": Decimal("3.45000000"),
    "GBP": Decimal("153.50000000"),
    "AED": Decimal("33.08000000"),
    "AUD": Decimal("78.50000000"),
    "EUR": Decimal("130.00000000"),
}

PROVIDER_METADATA: dict[str, dict[str, Any]] = {
    "amazon_serpapi": {
        "label": "Amazon (SerpApi)",
        "supported_countries": list(AMAZON_COUNTRY_DOMAINS.keys()),
        "default_countries": ["IN", "SG"],
        "setup_env_vars": ["CATALOG_SERPAPI_API_KEY"],
    },
    "amazon_rapidapi": {
        "label": "Amazon (RapidAPI Real-Time)",
        "supported_countries": list(AMAZON_COUNTRY_DOMAINS.keys()),
        "default_countries": ["IN", "SG"],
        "setup_env_vars": ["CATALOG_RAPIDAPI_KEY", "CATALOG_RAPIDAPI_AMAZON_HOST"],
    },
    "ebay": {
        "label": "eBay Browse API (Official)",
        "supported_countries": list(EBAY_COUNTRY_MARKETPLACES.keys()),
        "default_countries": ["SG", "MY"],
        "setup_env_vars": ["CATALOG_EBAY_CLIENT_ID", "CATALOG_EBAY_CLIENT_SECRET"],
    },
}

VALID_PROVIDERS = ("auto", "amazon_serpapi", "amazon_rapidapi", "ebay")

HttpFetcher = Callable[[str, str, dict[str, str], bytes | None, float], dict[str, Any]]


@dataclass(frozen=True)
class NormalizedMarketplaceItem:
    provider: str
    country_code: str
    external_id: str
    title: str
    price: Decimal
    currency: str
    source_url: str | None = None
    image_url: str | None = None
    seller_name: str | None = None
    rating: Decimal = Decimal("4.40")
    stock: int = 25
    moq: int = 1
    weight_kg: Decimal = Decimal("0.750")


@dataclass
class MarketplaceSyncResult:
    ok: bool
    provider_requested: str
    query: str
    product_id: int | None = None
    product_slug: str | None = None
    product_name: str | None = None
    variant_id: int | None = None
    countries_requested: list[str] = field(default_factory=list)
    countries_synced: list[str] = field(default_factory=list)
    countries_failed: dict[str, str] = field(default_factory=dict)
    providers_used: dict[str, str] = field(default_factory=dict)
    offers_created: int = 0
    offers_updated: int = 0
    currencies_added: list[str] = field(default_factory=list)
    fx_refreshed: bool = False
    items_by_country: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "provider_requested": self.provider_requested,
            "query": self.query,
            "product_id": self.product_id,
            "product_slug": self.product_slug,
            "product_name": self.product_name,
            "variant_id": self.variant_id,
            "countries_requested": self.countries_requested,
            "countries_synced": self.countries_synced,
            "countries_failed": self.countries_failed,
            "providers_used": self.providers_used,
            "offers_created": self.offers_created,
            "offers_updated": self.offers_updated,
            "currencies_added": self.currencies_added,
            "fx_refreshed": self.fx_refreshed,
            "items_by_country": self.items_by_country,
            "error": self.error,
        }


def _default_http_json(
    url: str,
    method: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout_seconds: float,
) -> dict[str, Any]:
    parsed = urlsplit(url)
    if parsed.scheme not in {"https", "http"}:
        raise ValueError("Unsupported URL scheme")
    merged_headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        **headers,
    }
    request = Request(url, data=body, headers=merged_headers, method=method)
    with urlopen(request, timeout=timeout_seconds) as response:  # noqa: S310 - operator configured API host
        status_code = int(response.status)
        if not 200 <= status_code < 300:
            raise ValueError(f"Upstream marketplace API returned HTTP {status_code}")
        raw = response.read(2_500_000).decode("utf-8")
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("Marketplace API response must be a JSON object")
    return payload


def _sanitize_https_url(url: Any, *, max_length: int = 500) -> str | None:
    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"https", "http"} or not parsed.netloc:
        return None
    return cleaned[:max_length]


def _slugify(value: str, *, max_length: int = 160) -> str:
    lowered = re.sub(r"[^a-z0-9]+", "-", (value or "").strip().lower()).strip("-")
    if not lowered:
        lowered = "marketplace-item"
    return lowered[:max_length].rstrip("-") or "marketplace-item"


def _parse_decimal_price(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            parsed = Decimal(str(value))
        except InvalidOperation:
            return None
        return parsed.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if parsed > 0 else None
    if isinstance(value, dict):
        for key in ("extracted", "value", "raw"):
            parsed = _parse_decimal_price(value.get(key))
            if parsed is not None:
                return parsed
        return None
    if not isinstance(value, str):
        return None

    # Extract the first numeric token from strings like "₹3,999.00", "S$89.90", "1.299,00 TL"
    cleaned = value.strip()
    match = re.search(r"\d[\d.,]*", cleaned)
    if not match:
        return None
    token = match.group(0)
    if "," in token and "." in token:
        # Decide decimal separator by whichever appears last
        if token.rfind(",") > token.rfind("."):
            token = token.replace(".", "").replace(",", ".")
        else:
            token = token.replace(",", "")
    elif "," in token:
        parts = token.split(",")
        if len(parts) == 2 and len(parts[1]) in {1, 2}:
            token = f"{parts[0]}.{parts[1]}"
        else:
            token = token.replace(",", "")
    try:
        parsed = Decimal(token)
    except InvalidOperation:
        return None
    if not parsed.is_finite() or parsed <= 0:
        return None
    return parsed.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _parse_rating(value: Any, *, default: Decimal = Decimal("4.40")) -> Decimal:
    if value is None or isinstance(value, bool):
        return default
    raw = str(value).strip()
    match = re.search(r"\d+(?:\.\d+)?", raw)
    if not match:
        return default
    try:
        num = Decimal(match.group(0))
    except InvalidOperation:
        return default
    if num > Decimal("5") and num <= Decimal("100"):
        num = (num / Decimal("20")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    num = max(Decimal("0.00"), min(Decimal("5.00"), num))
    return num.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _infer_currency(raw_currency: Any, raw_price: Any, default_currency: str) -> str:
    if isinstance(raw_currency, str):
        code = raw_currency.strip().upper()
        if re.fullmatch(r"[A-Z]{3}", code):
            return code
    if isinstance(raw_price, str):
        text = raw_price.strip()
        if "S$" in text or "SGD" in text.upper():
            return "SGD"
        if "RM" in text.upper() or "MYR" in text.upper():
            return "MYR"
        if "₹" in text or "INR" in text.upper():
            return "INR"
        if "TL" in text.upper() or "₺" in text or "TRY" in text.upper():
            return "TRY"
        if "£" in text or "GBP" in text.upper():
            return "GBP"
        if "AED" in text.upper():
            return "AED"
        if "€" in text or "EUR" in text.upper():
            return "EUR"
        if "$" in text and default_currency == "USD":
            return "USD"
    return default_currency.upper()


def fetch_amazon_serpapi_items(
    settings: Settings,
    *,
    query: str,
    country_code: str,
    limit: int = 3,
    http_fetch: HttpFetcher | None = None,
) -> list[NormalizedMarketplaceItem]:
    api_key = settings.serpapi_api_key.get_secret_value().strip() if settings.serpapi_api_key else ""
    if not api_key:
        raise ValueError("CATALOG_SERPAPI_API_KEY is not configured")
    code = country_code.strip().upper()
    if code not in AMAZON_COUNTRY_DOMAINS:
        raise ValueError(f"Amazon SerpApi does not support country {code}")
    domain, default_currency = AMAZON_COUNTRY_DOMAINS[code]
    params = urlencode(
        {
            "engine": "amazon",
            "amazon_domain": domain,
            "k": query.strip(),
            "api_key": api_key,
        }
    )
    url = f"{settings.serpapi_base_url.rstrip('?')}?{params}"
    fetcher = http_fetch or _default_http_json
    payload = fetcher(url, "GET", {}, None, settings.marketplace_sync_timeout_seconds)
    if payload.get("error"):
        raise ValueError(f"SerpApi error: {payload['error']}")
    raw_items = payload.get("organic_results") or []
    if not isinstance(raw_items, list):
        return []

    items: list[NormalizedMarketplaceItem] = []
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title") or "").strip()
        price = _parse_decimal_price(entry.get("extracted_price")) or _parse_decimal_price(entry.get("price"))
        if not title or price is None:
            continue
        external_id = str(entry.get("asin") or entry.get("position") or len(items) + 1).strip()[:64]
        currency = _infer_currency(entry.get("currency"), entry.get("price"), default_currency)
        items.append(
            NormalizedMarketplaceItem(
                provider="amazon_serpapi",
                country_code=code,
                external_id=external_id,
                title=title[:200],
                price=price,
                currency=currency,
                source_url=_sanitize_https_url(entry.get("link")) or f"https://www.{domain}/dp/{external_id}",
                image_url=_sanitize_https_url(entry.get("thumbnail")),
                seller_name=f"Amazon {code} Marketplace",
                rating=_parse_rating(entry.get("rating")),
            )
        )
        if len(items) >= limit:
            break
    return items


def fetch_amazon_rapidapi_items(
    settings: Settings,
    *,
    query: str,
    country_code: str,
    limit: int = 3,
    http_fetch: HttpFetcher | None = None,
) -> list[NormalizedMarketplaceItem]:
    api_key = settings.rapidapi_key.get_secret_value().strip() if settings.rapidapi_key else ""
    host = (settings.rapidapi_amazon_host or "").strip()
    if not api_key or not host:
        raise ValueError("CATALOG_RAPIDAPI_KEY is not configured")
    code = country_code.strip().upper()
    if code not in AMAZON_COUNTRY_DOMAINS:
        raise ValueError(f"Amazon RapidAPI does not support country {code}")
    domain, default_currency = AMAZON_COUNTRY_DOMAINS[code]
    params = urlencode({"query": query.strip(), "page": "1", "country": code})
    url = f"https://{host}/search?{params}"
    headers = {
        "X-RapidAPI-Key": api_key,
        "X-RapidAPI-Host": host,
    }
    fetcher = http_fetch or _default_http_json
    payload = fetcher(url, "GET", headers, None, settings.marketplace_sync_timeout_seconds)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    raw_items = data.get("products") if isinstance(data, dict) else []
    if not isinstance(raw_items, list):
        return []

    items: list[NormalizedMarketplaceItem] = []
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("product_title") or entry.get("title") or "").strip()
        raw_price = entry.get("product_price") or entry.get("price")
        price = _parse_decimal_price(raw_price)
        if not title or price is None:
            continue
        external_id = str(entry.get("asin") or len(items) + 1).strip()[:64]
        currency = _infer_currency(entry.get("currency"), raw_price, default_currency)
        items.append(
            NormalizedMarketplaceItem(
                provider="amazon_rapidapi",
                country_code=code,
                external_id=external_id,
                title=title[:200],
                price=price,
                currency=currency,
                source_url=_sanitize_https_url(entry.get("product_url")) or f"https://www.{domain}/dp/{external_id}",
                image_url=_sanitize_https_url(entry.get("product_photo")),
                seller_name=f"Amazon {code} Marketplace",
                rating=_parse_rating(entry.get("product_star_rating")),
            )
        )
        if len(items) >= limit:
            break
    return items


def _ebay_hosts(environment: str) -> str:
    return "https://api.sandbox.ebay.com" if (environment or "").strip().lower() == "sandbox" else "https://api.ebay.com"


def _fetch_ebay_access_token(
    settings: Settings,
    *,
    http_fetch: HttpFetcher,
) -> str:
    client_id = (settings.ebay_client_id or "").strip()
    client_secret = (
        settings.ebay_client_secret.get_secret_value().strip() if settings.ebay_client_secret else ""
    )
    if not client_id or not client_secret:
        raise ValueError("CATALOG_EBAY_CLIENT_ID and CATALOG_EBAY_CLIENT_SECRET are not configured")
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
    token_url = f"{_ebay_hosts(settings.ebay_environment)}/identity/v1/oauth2/token"
    body = urlencode(
        {
            "grant_type": "client_credentials",
            "scope": "https://api.ebay.com/oauth/api_scope",
        }
    ).encode("utf-8")
    payload = http_fetch(
        token_url,
        "POST",
        {
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        body,
        settings.marketplace_sync_timeout_seconds,
    )
    token = str(payload.get("access_token") or "").strip()
    if not token:
        raise ValueError("eBay OAuth2 response did not contain access_token")
    return token


def fetch_ebay_browse_items(
    settings: Settings,
    *,
    query: str,
    country_code: str,
    limit: int = 3,
    http_fetch: HttpFetcher | None = None,
    access_token: str | None = None,
) -> list[NormalizedMarketplaceItem]:
    code = country_code.strip().upper()
    if code not in EBAY_COUNTRY_MARKETPLACES:
        raise ValueError(f"eBay Browse API does not support country {code}")
    marketplace_id, default_currency = EBAY_COUNTRY_MARKETPLACES[code]
    fetcher = http_fetch or _default_http_json
    token = access_token or _fetch_ebay_access_token(settings, http_fetch=fetcher)
    params = urlencode({"q": query.strip(), "limit": str(max(1, min(limit, 20)))})
    search_url = f"{_ebay_hosts(settings.ebay_environment)}/buy/browse/v1/item_summary/search?{params}"
    payload = fetcher(
        search_url,
        "GET",
        {
            "Authorization": f"Bearer {token}",
            "X-EBAY-C-MARKETPLACE-ID": marketplace_id,
        },
        None,
        settings.marketplace_sync_timeout_seconds,
    )
    raw_items = payload.get("itemSummaries") or []
    if not isinstance(raw_items, list):
        return []

    items: list[NormalizedMarketplaceItem] = []
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title") or "").strip()
        price_obj = entry.get("price") if isinstance(entry.get("price"), dict) else {}
        price = _parse_decimal_price(price_obj.get("value"))
        if not title or price is None:
            continue
        external_id = str(entry.get("itemId") or entry.get("legacyItemId") or len(items) + 1).strip()[:64]
        currency = _infer_currency(price_obj.get("currency"), None, default_currency)
        seller_obj = entry.get("seller") if isinstance(entry.get("seller"), dict) else {}
        seller_username = str(seller_obj.get("username") or "").strip()
        seller_name = f"eBay {code} · {seller_username}"[:120] if seller_username else f"eBay {code} Marketplace"
        image_obj = entry.get("image") if isinstance(entry.get("image"), dict) else {}
        thumbs = entry.get("thumbnailImages") if isinstance(entry.get("thumbnailImages"), list) else []
        first_thumb = thumbs[0].get("imageUrl") if thumbs and isinstance(thumbs[0], dict) else None
        items.append(
            NormalizedMarketplaceItem(
                provider="ebay",
                country_code=code,
                external_id=external_id,
                title=title[:200],
                price=price,
                currency=currency,
                source_url=_sanitize_https_url(entry.get("itemWebUrl")),
                image_url=_sanitize_https_url(image_obj.get("imageUrl") or first_thumb),
                seller_name=seller_name,
                rating=_parse_rating(seller_obj.get("feedbackPercentage")),
            )
        )
        if len(items) >= limit:
            break
    return items


def _is_provider_configured(settings: Settings, provider: str) -> bool:
    if provider == "amazon_serpapi":
        return settings.serpapi_configured
    if provider == "amazon_rapidapi":
        return settings.rapidapi_amazon_configured
    if provider == "ebay":
        return settings.ebay_browse_configured
    return False


def _select_provider_for_country(settings: Settings, requested: str, country_code: str) -> str | None:
    code = country_code.upper()
    if requested != "auto":
        if not _is_provider_configured(settings, requested):
            return None
        supported = PROVIDER_METADATA.get(requested, {}).get("supported_countries", [])
        return requested if code in supported else None

    # Auto mode prefers official free eBay when configured for SG/MY, and Amazon
    # (SerpApi then RapidAPI) for IN/SG/TR/US/GB/AE.
    order = ("ebay", "amazon_serpapi", "amazon_rapidapi") if code in {"MY"} else ("amazon_serpapi", "amazon_rapidapi", "ebay")
    for candidate in order:
        if _is_provider_configured(settings, candidate) and code in PROVIDER_METADATA[candidate]["supported_countries"]:
            return candidate
    return None


def marketplace_provider_status(session: Session, settings: Settings) -> dict[str, Any]:
    """Return provider configuration health and live API offer coverage per country."""

    db_countries = session.scalars(select(Country).order_by(Country.code.asc())).all()
    db_country_codes = {country.code.upper() for country in db_countries}

    offer_rows = session.execute(
        select(Country.code, func.count(SellerOffer.id))
        .join(Country, Country.id == SellerOffer.country_id)
        .where(SellerOffer.is_active.is_(True), SellerOffer.price_source == "api")
        .group_by(Country.code)
    ).all()
    api_offers_by_country = {str(code).upper(): int(count) for code, count in offer_rows}

    providers: list[dict[str, Any]] = []
    for provider_key, meta in PROVIDER_METADATA.items():
        active_supported = [code for code in meta["supported_countries"] if code in db_country_codes]
        providers.append(
            {
                "provider": provider_key,
                "label": meta["label"],
                "configured": _is_provider_configured(settings, provider_key),
                "supported_countries": meta["supported_countries"],
                "active_db_countries": active_supported,
                "default_countries": [code for code in meta["default_countries"] if code in db_country_codes]
                or active_supported[:2],
                "setup_env_vars": meta["setup_env_vars"],
            }
        )

    return {
        "any_configured": any(item["configured"] for item in providers),
        "providers": providers,
        "available_countries": [{"id": c.id, "code": c.code, "name": c.name} for c in db_countries],
        "api_offers_by_country": api_offers_by_country,
        "live_countries_count": len(api_offers_by_country),
    }


def _ensure_live_category(session: Session, category_slug: str | None) -> Category:
    if category_slug:
        existing = session.scalar(
            select(Category).where(Category.slug == category_slug.strip().lower(), Category.is_active.is_(True))
        )
        if existing:
            return existing
    live_cat = session.scalar(select(Category).where(Category.slug == LIVE_CATEGORY_SLUG))
    if live_cat:
        if not live_cat.is_active:
            live_cat.is_active = True
            live_cat.archived_at = None
        return live_cat
    live_cat = Category(name=LIVE_CATEGORY_NAME, slug=LIVE_CATEGORY_SLUG, is_active=True)
    session.add(live_cat)
    session.flush()
    return live_cat


def _ensure_comparison_variant(
    session: Session,
    *,
    query: str,
    category: Category,
    representative_item: NormalizedMarketplaceItem,
    variant_id: int | None,
) -> tuple[Product, ProductVariant]:
    if variant_id is not None:
        variant = session.get(ProductVariant, variant_id)
        if not variant or not variant.is_active:
            raise ValueError(f"Active product variant #{variant_id} not found")
        product = session.get(Product, variant.product_id)
        if not product or not product.is_active:
            raise ValueError(f"Active product for variant #{variant_id} not found")
        return product, variant

    slug = f"live-{_slugify(query, max_length=150)}"
    product = session.scalar(select(Product).where(Product.slug == slug))
    if product is None:
        product = Product(
            name=query.strip().title()[:200],
            slug=slug,
            model=representative_item.external_id[:120],
            description=(
                f"Multi-country live marketplace comparison for '{query.strip()}'. "
                "Offers are synced directly from external marketplace APIs."
            ),
            image=representative_item.image_url,
            category_id=category.id,
            is_active=True,
        )
        session.add(product)
        session.flush()
    else:
        if not product.is_active:
            product.is_active = True
            product.archived_at = None
        if not product.image and representative_item.image_url:
            product.image = representative_item.image_url

    variant = session.scalar(
        select(ProductVariant)
        .where(ProductVariant.product_id == product.id, ProductVariant.is_active.is_(True))
        .order_by(ProductVariant.id.asc())
        .limit(1)
    )
    if variant is None:
        sku = f"LIVE-{_slugify(query, max_length=40).upper()}"
        existing_sku = session.scalar(select(ProductVariant).where(ProductVariant.sku == sku))
        if existing_sku:
            sku = f"{sku[:60]}-{product.id}"
        variant = ProductVariant(
            product_id=product.id,
            sku=sku[:80],
            variant_name="Standard",
            weight_kg=representative_item.weight_kg,
            length_cm=Decimal("20.00"),
            width_cm=Decimal("15.00"),
            height_cm=Decimal("10.00"),
            is_active=True,
        )
        session.add(variant)
        session.flush()
    return product, variant


def _ensure_seller(session: Session, *, country: Country, name: str, rating: Decimal) -> Seller:
    cleaned = name.strip()[:120]
    seller = session.scalar(
        select(Seller).where(Seller.country_id == country.id, Seller.name == cleaned)
    )
    if seller is not None:
        if not seller.is_active:
            seller.is_active = True
            seller.archived_at = None
        seller.rating = rating
        return seller
    seller = Seller(
        country_id=country.id,
        name=cleaned,
        rating=rating,
        note="Synced automatically from live marketplace API",
        is_active=True,
    )
    session.add(seller)
    session.flush()
    return seller


def _ensure_currencies_exist(session: Session, currencies: set[str]) -> list[str]:
    added: list[str] = []
    normalized = {code.strip().upper() for code in currencies if code and code.strip().upper() != "BDT"}
    if not normalized:
        return added
    existing = {
        row.currency.upper(): row
        for row in session.scalars(select(CurrencyRate).where(CurrencyRate.currency.in_(normalized))).all()
    }
    for code in sorted(normalized):
        row = existing.get(code)
        if row is None:
            fallback = FALLBACK_BDT_RATES.get(code, Decimal("120.00000000"))
            session.add(
                CurrencyRate(
                    currency=code,
                    rate_to_bdt=fallback,
                    is_active=True,
                    price_source="seeded",
                    source_reference="Marketplace sync baseline pending FX refresh",
                )
            )
            added.append(code)
        elif not row.is_active:
            row.is_active = True
            row.archived_at = None
    session.flush()
    return added


def sync_marketplace_products(
    session: Session,
    settings: Settings,
    *,
    query: str,
    countries: list[str],
    provider: str = "auto",
    variant_id: int | None = None,
    category_slug: str | None = None,
    limit_per_country: int = 3,
    mode: str = "BOTH",
    bulk_moq: int = 10,
    bulk_stock: int = 250,
    refresh_fx: bool = True,
    http_fetch: HttpFetcher | None = None,
    fx_fetch: Callable[[str], tuple[dict[str, Decimal], datetime | None]] | None = None,
    now: datetime | None = None,
) -> MarketplaceSyncResult:
    """Fetch live marketplace items for multiple countries and upsert SellerOffers."""

    cleaned_query = (query or "").strip()
    normalized_provider = (provider or "auto").strip().lower()
    normalized_mode = (mode or "BOTH").strip().upper()
    normalized_countries: list[str] = []
    for code in countries:
        c = str(code or "").strip().upper()
        if c and c not in normalized_countries:
            normalized_countries.append(c)

    result = MarketplaceSyncResult(
        ok=False,
        provider_requested=normalized_provider,
        query=cleaned_query,
        countries_requested=normalized_countries,
    )

    if len(cleaned_query) < 2:
        result.error = "Search query must be at least 2 characters"
        return result
    if normalized_provider not in VALID_PROVIDERS:
        result.error = f"Unsupported provider '{normalized_provider}'"
        return result
    if normalized_mode not in {"LOCAL", "BULK", "BOTH"}:
        result.error = "Mode must be LOCAL, BULK, or BOTH"
        return result
    if not normalized_countries:
        result.error = "At least one country code is required"
        return result

    limit = max(1, min(int(limit_per_country), 10))
    resolved_bulk_moq = max(1, min(int(bulk_moq), 1000))
    resolved_bulk_stock = max(resolved_bulk_moq, min(int(bulk_stock), 10000))
    target_modes = ("LOCAL", "BULK") if normalized_mode == "BOTH" else (normalized_mode,)
    now = now or utc_now()
    valid_until = now + timedelta(days=max(1, settings.marketplace_offer_ttl_days))

    country_rows = {
        row.code.upper(): row
        for row in session.scalars(select(Country).where(Country.code.in_(normalized_countries))).all()
    }

    fetched_by_country: dict[str, list[NormalizedMarketplaceItem]] = {}
    ebay_token_cache: str | None = None
    fetcher = http_fetch or _default_http_json

    for code in normalized_countries:
        if code not in country_rows:
            result.countries_failed[code] = f"Country '{code}' is not configured in sourcing_countries"
            continue

        chosen_provider = _select_provider_for_country(settings, normalized_provider, code)
        if not chosen_provider:
            if normalized_provider == "auto":
                result.countries_failed[code] = (
                    f"No configured marketplace provider supports country {code}. "
                    "Set CATALOG_SERPAPI_API_KEY, CATALOG_RAPIDAPI_KEY, or CATALOG_EBAY_CLIENT_ID/SECRET."
                )
            elif not _is_provider_configured(settings, normalized_provider):
                env_vars = ", ".join(PROVIDER_METADATA[normalized_provider]["setup_env_vars"])
                result.countries_failed[code] = f"{PROVIDER_METADATA[normalized_provider]['label']} is not configured ({env_vars})"
            else:
                result.countries_failed[code] = f"{PROVIDER_METADATA[normalized_provider]['label']} does not support country {code}"
            continue

        try:
            if chosen_provider == "amazon_serpapi":
                items = fetch_amazon_serpapi_items(
                    settings,
                    query=cleaned_query,
                    country_code=code,
                    limit=limit,
                    http_fetch=fetcher,
                )
            elif chosen_provider == "amazon_rapidapi":
                items = fetch_amazon_rapidapi_items(
                    settings,
                    query=cleaned_query,
                    country_code=code,
                    limit=limit,
                    http_fetch=fetcher,
                )
            else:
                if ebay_token_cache is None:
                    ebay_token_cache = _fetch_ebay_access_token(settings, http_fetch=fetcher)
                items = fetch_ebay_browse_items(
                    settings,
                    query=cleaned_query,
                    country_code=code,
                    limit=limit,
                    http_fetch=fetcher,
                    access_token=ebay_token_cache,
                )
        except (HTTPError, URLError, OSError, TimeoutError, ValueError, json.JSONDecodeError, UnicodeDecodeError) as error:
            logger.warning("Marketplace sync failed for %s via %s: %s", code, chosen_provider, error)
            result.countries_failed[code] = f"{chosen_provider} fetch failed: {error}"
            continue

        if not items:
            result.countries_failed[code] = f"No priced items returned by {chosen_provider} for '{cleaned_query}'"
            continue

        fetched_by_country[code] = items
        result.providers_used[code] = chosen_provider

    if not fetched_by_country:
        result.error = "No live marketplace offers could be fetched for any requested country"
        return result

    first_country = next(iter(fetched_by_country))
    representative = fetched_by_country[first_country][0]
    try:
        category = _ensure_live_category(session, category_slug)
        product, variant = _ensure_comparison_variant(
            session,
            query=cleaned_query,
            category=category,
            representative_item=representative,
            variant_id=variant_id,
        )
    except ValueError as error:
        result.error = str(error)
        return result

    result.product_id = product.id
    result.product_slug = product.slug
    result.product_name = product.name
    result.variant_id = variant.id

    imported_currencies: set[str] = set()
    for code, items in fetched_by_country.items():
        country = country_rows[code]
        country_summary: list[dict[str, Any]] = []
        for item in items:
            seller = _ensure_seller(
                session,
                country=country,
                name=item.seller_name or f"{item.provider} {code}",
                rating=item.rating,
            )
            reference = f"{item.provider}:{code}:{item.external_id}"[:255]
            for offer_mode in target_modes:
                offer_moq = resolved_bulk_moq if offer_mode == "BULK" else item.moq
                offer_stock = resolved_bulk_stock if offer_mode == "BULK" else item.stock
                existing_offer = session.scalar(
                    select(SellerOffer).where(
                        SellerOffer.variant_id == variant.id,
                        SellerOffer.country_id == country.id,
                        SellerOffer.seller_id == seller.id,
                        SellerOffer.mode == offer_mode,
                        SellerOffer.source_reference == reference,
                    )
                )
                if existing_offer is None:
                    # Also match by seller + variant + country + mode so repeated syncs
                    # for the same marketplace seller update cleanly instead of spamming duplicates.
                    existing_offer = session.scalar(
                        select(SellerOffer).where(
                            SellerOffer.variant_id == variant.id,
                            SellerOffer.country_id == country.id,
                            SellerOffer.seller_id == seller.id,
                            SellerOffer.mode == offer_mode,
                            SellerOffer.price_source == "api",
                            SellerOffer.source_url == item.source_url,
                        )
                    )

                if existing_offer is None:
                    offer = SellerOffer(
                        variant_id=variant.id,
                        country_id=country.id,
                        seller_id=seller.id,
                        mode=offer_mode,
                        price_origin=item.price,
                        currency=item.currency,
                        stock=offer_stock,
                        moq=offer_moq,
                        source_url=item.source_url,
                        is_active=True,
                        price_source="api",
                        source_reference=reference,
                        verified_at=now,
                        valid_until=valid_until,
                    )
                    session.add(offer)
                    session.flush()
                    result.offers_created += 1
                    action = "created"
                else:
                    existing_offer.price_origin = item.price
                    existing_offer.currency = item.currency
                    existing_offer.stock = offer_stock
                    existing_offer.moq = offer_moq
                    existing_offer.source_url = item.source_url
                    existing_offer.is_active = True
                    existing_offer.archived_at = None
                    existing_offer.price_source = "api"
                    existing_offer.source_reference = reference
                    existing_offer.verified_at = now
                    existing_offer.valid_until = valid_until
                    offer = existing_offer
                    result.offers_updated += 1
                    action = "updated"

                imported_currencies.add(item.currency)
                country_summary.append(
                    {
                        "offer_id": offer.id,
                        "action": action,
                        "mode": offer_mode,
                        "moq": offer.moq,
                        "provider": item.provider,
                        "external_id": item.external_id,
                        "title": item.title,
                        "seller": seller.name,
                        "price_origin": format(item.price, "f"),
                        "currency": item.currency,
                        "source_url": item.source_url,
                    }
                )
        result.countries_synced.append(code)
        result.items_by_country[code] = country_summary

    result.currencies_added = _ensure_currencies_exist(session, imported_currencies)
    if refresh_fx:
        fx_result = refresh_currency_rates(session, settings, fetch=fx_fetch, now=now)
        result.fx_refreshed = fx_result.ok

    result.ok = True
    return result
