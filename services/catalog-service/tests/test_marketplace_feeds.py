from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.admin_schemas import MarketplaceSyncIn
from app.api.routes.admin_operations import admin_marketplace_status, admin_marketplace_sync
from app.config import Settings
from app.models import (
    AdminAuditEvent,
    Base,
    Category,
    Country,
    CurrencyRate,
    DutyRule,
    Product,
    ProductVariant,
    SellerOffer,
    ShippingRateCard,
)
from app.schemas import QuoteRequestIn
from app.services import marketplace_feeds
from app.services.marketplace_feeds import (
    marketplace_provider_status,
    sync_marketplace_products,
)
from app.services.sourcing import build_quote

ADMIN = {"sub": 9001, "role": "admin"}
OPERATOR = {"sub": 9002, "role": "operator"}
NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as db:
        category = Category(name="Electronics", slug="electronics")
        countries = [
            Country(code="IN", name="India"),
            Country(code="SG", name="Singapore"),
            Country(code="MY", name="Malaysia"),
            Country(code="TR", name="Turkey"),
        ]
        db.add(category)
        db.add_all(countries)
        db.flush()

        for country in countries:
            for method, cost in (("AIR", Decimal("650")), ("SEA", Decimal("1150"))):
                db.add(
                    ShippingRateCard(
                        country_id=country.id,
                        method=method,
                        min_kg=Decimal("0"),
                        max_kg=Decimal("50"),
                        cost_bdt=cost,
                        price_source="admin",
                        verified_at=NOW,
                    )
                )
            db.add(
                DutyRule(
                    country_id=country.id,
                    category_id=None,
                    percent=Decimal("10"),
                    fixed_bdt=Decimal("0"),
                    price_source="admin",
                    verified_at=NOW,
                )
            )

        db.add_all(
            [
                CurrencyRate(currency="USD", rate_to_bdt=Decimal("121.5"), price_source="api", verified_at=NOW),
                CurrencyRate(currency="SGD", rate_to_bdt=Decimal("89.2"), price_source="api", verified_at=NOW),
            ]
        )
        db.commit()
        yield db
    engine.dispose()


def _fake_fx_fetch(_url: str) -> tuple[dict[str, Decimal], datetime]:
    return (
        {
            "USD": Decimal("1"),
            "BDT": Decimal("120"),
            "SGD": Decimal("1.35"),
            "INR": Decimal("84"),
            "MYR": Decimal("4.45"),
            "TRY": Decimal("35"),
        },
        NOW,
    )


def test_amazon_serpapi_syncs_two_countries_and_quotes_are_verified(session: Session) -> None:
    settings = Settings(serpapi_api_key="test-serpapi-key")

    def fake_http(url: str, method: str, headers: dict[str, str], body: bytes | None, timeout: float) -> dict[str, Any]:
        assert method == "GET"
        if "amazon.in" in url:
            return {
                "organic_results": [
                    {
                        "asin": "B0INHEAD01",
                        "title": "Sony WH-1000XM5 Wireless Headphones (India)",
                        "price": "₹29,990",
                        "extracted_price": 29990,
                        "link": "https://www.amazon.in/dp/B0INHEAD01",
                        "thumbnail": "https://m.media-amazon.com/images/in-headphones.jpg",
                        "rating": 4.6,
                    }
                ]
            }
        if "amazon.sg" in url:
            return {
                "organic_results": [
                    {
                        "asin": "B0SGHEAD01",
                        "title": "Sony WH-1000XM5 Wireless Headphones (Singapore)",
                        "price": "S$469.00",
                        "extracted_price": 469.0,
                        "link": "https://www.amazon.sg/dp/B0SGHEAD01",
                        "thumbnail": "https://m.media-amazon.com/images/sg-headphones.jpg",
                        "rating": 4.7,
                    }
                ]
            }
        raise AssertionError(f"Unexpected URL: {url}")

    result = sync_marketplace_products(
        session,
        settings,
        query="Sony WH-1000XM5",
        countries=["IN", "SG"],
        provider="amazon_serpapi",
        http_fetch=fake_http,
        fx_fetch=_fake_fx_fetch,
        now=NOW,
    )
    session.commit()

    assert result.ok is True
    assert result.countries_synced == ["IN", "SG"]
    assert result.countries_failed == {}
    assert result.offers_created == 4  # LOCAL + BULK for each of the 2 countries
    assert result.offers_updated == 0
    assert result.currencies_added == ["INR"]
    assert result.fx_refreshed is True
    assert result.variant_id is not None

    # Both countries can now be quoted in LOCAL (retail/AIR) and BULK (wholesale/SEA) modes.
    quote_in = build_quote(
        session,
        QuoteRequestIn(variant_id=result.variant_id, country="IN", mode="LOCAL", qty=1, delivery_type="DOOR"),
    )
    quote_sg_bulk = build_quote(
        session,
        QuoteRequestIn(variant_id=result.variant_id, country="SG", mode="BULK", qty=10, delivery_type="DOOR"),
    )
    assert quote_in["pricing"]["components"][0]["source"] == "api"
    assert quote_in["pricing"]["components"][0]["currency"] == "INR"
    assert quote_sg_bulk["pricing"]["components"][0]["source"] == "api"
    assert quote_sg_bulk["pricing"]["components"][0]["currency"] == "SGD"
    assert quote_sg_bulk["pricing"]["components"][2]["method"] == "SEA"

    # Re-running the same sync updates offers idempotently without creating duplicates.
    second = sync_marketplace_products(
        session,
        settings,
        query="Sony WH-1000XM5",
        countries=["IN", "SG"],
        provider="amazon_serpapi",
        http_fetch=fake_http,
        fx_fetch=_fake_fx_fetch,
        now=NOW,
    )
    session.commit()
    assert second.ok is True
    assert second.offers_created == 0
    assert second.offers_updated == 4
    assert len(session.scalars(select(SellerOffer)).all()) == 4


def test_amazon_rapidapi_parses_turkish_and_indian_prices(session: Session) -> None:
    settings = Settings(rapidapi_key="test-rapid-key")

    def fake_http(url: str, method: str, headers: dict[str, str], body: bytes | None, timeout: float) -> dict[str, Any]:
        assert headers["X-RapidAPI-Key"] == "test-rapid-key"
        if "country=TR" in url:
            return {
                "data": {
                    "products": [
                        {
                            "asin": "B0TRUSB001",
                            "product_title": "Anker 7-in-1 USB-C Hub",
                            "product_price": "1.299,50 TL",
                            "product_url": "https://www.amazon.com.tr/dp/B0TRUSB001",
                            "product_photo": "https://m.media-amazon.com/images/tr-hub.jpg",
                            "product_star_rating": "4.8",
                        }
                    ]
                }
            }
        return {
            "data": {
                "products": [
                    {
                        "asin": "B0INUSB001",
                        "product_title": "Anker 7-in-1 USB-C Hub",
                        "product_price": "₹2,499",
                        "product_url": "https://www.amazon.in/dp/B0INUSB001",
                        "product_photo": "https://m.media-amazon.com/images/in-hub.jpg",
                        "product_star_rating": "4.5",
                    }
                ]
            }
        }

    result = sync_marketplace_products(
        session,
        settings,
        query="Anker USB-C Hub",
        countries=["IN", "TR"],
        provider="amazon_rapidapi",
        http_fetch=fake_http,
        fx_fetch=_fake_fx_fetch,
        now=NOW,
    )
    session.commit()

    assert result.ok is True
    assert result.countries_synced == ["IN", "TR"]
    assert result.items_by_country["TR"][0]["price_origin"] == "1299.50"
    assert result.items_by_country["TR"][0]["currency"] == "TRY"
    assert result.items_by_country["IN"][0]["price_origin"] == "2499.00"
    assert result.items_by_country["IN"][0]["currency"] == "INR"


def test_ebay_oauth_and_auto_multi_provider_sync(session: Session) -> None:
    settings = Settings(
        serpapi_api_key="test-serpapi-key",
        ebay_client_id="ebay-client-id",
        ebay_client_secret="ebay-client-secret",
    )
    token_calls = 0

    def fake_http(url: str, method: str, headers: dict[str, str], body: bytes | None, timeout: float) -> dict[str, Any]:
        nonlocal token_calls
        if "/oauth2/token" in url:
            token_calls += 1
            assert method == "POST"
            return {"access_token": "ebay-live-token", "expires_in": 7200}
        if "api.ebay.com/buy/browse" in url:
            marketplace = headers["X-EBAY-C-MARKETPLACE-ID"]
            currency = "MYR" if marketplace == "EBAY_MY" else "SGD"
            return {
                "itemSummaries": [
                    {
                        "itemId": f"v1|{marketplace}|0",
                        "title": f"Mechanical Keyboard ({marketplace})",
                        "price": {"value": "245.50", "currency": currency},
                        "itemWebUrl": f"https://www.ebay.com/itm/{marketplace}",
                        "image": {"imageUrl": "https://i.ebayimg.com/images/kb.jpg"},
                        "seller": {"username": f"techstore_{marketplace.lower()}", "feedbackPercentage": "98.5"},
                    }
                ]
            }
        if "serpapi.com" in url:
            return {
                "organic_results": [
                    {
                        "asin": "B0INKB001",
                        "title": "Mechanical Keyboard (India)",
                        "extracted_price": 4599,
                        "link": "https://www.amazon.in/dp/B0INKB001",
                        "rating": 4.4,
                    }
                ]
            }
        raise AssertionError(f"Unexpected URL: {url}")

    # Direct eBay sync across SG and MY only requests one OAuth token for both countries.
    ebay_result = sync_marketplace_products(
        session,
        settings,
        query="Mechanical Keyboard",
        countries=["SG", "MY"],
        provider="ebay",
        http_fetch=fake_http,
        fx_fetch=_fake_fx_fetch,
        now=NOW,
    )
    session.commit()
    assert ebay_result.ok is True
    assert ebay_result.countries_synced == ["SG", "MY"]
    assert token_calls == 1
    assert ebay_result.items_by_country["MY"][0]["currency"] == "MYR"

    # Auto mode routes IN -> Amazon SerpApi and MY -> eBay in one call.
    auto_result = sync_marketplace_products(
        session,
        settings,
        query="Mechanical Keyboard",
        countries=["IN", "MY"],
        provider="auto",
        http_fetch=fake_http,
        fx_fetch=_fake_fx_fetch,
        now=NOW,
    )
    session.commit()
    assert auto_result.ok is True
    assert auto_result.providers_used == {"IN": "amazon_serpapi", "MY": "ebay"}


def test_admin_routes_status_permissions_and_audit(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    test_settings = Settings(serpapi_api_key="secret-should-never-leak")
    monkeypatch.setattr("app.api.routes.admin_operations.get_settings", lambda: test_settings)

    status_payload = admin_marketplace_status(session=session, user=OPERATOR)
    assert status_payload["any_configured"] is True
    assert "secret-should-never-leak" not in str(status_payload)
    assert any(p["provider"] == "amazon_serpapi" and p["configured"] for p in status_payload["providers"])

    with pytest.raises(HTTPException) as exc_info:
        admin_marketplace_sync(
            payload=MarketplaceSyncIn(query="usb-c hub", countries=["IN", "SG"]),
            session=session,
            user=OPERATOR,
        )
    assert exc_info.value.status_code == 403

    def fake_sync(db: Session, settings: Settings, **kwargs: Any) -> marketplace_feeds.MarketplaceSyncResult:
        return marketplace_feeds.MarketplaceSyncResult(
            ok=True,
            provider_requested=kwargs["provider"],
            query=kwargs["query"],
            product_id=1,
            product_slug="live-usb-c-hub",
            product_name="Usb-C Hub",
            variant_id=10,
            countries_requested=kwargs["countries"],
            countries_synced=["IN", "SG"],
            providers_used={"IN": "amazon_serpapi", "SG": "amazon_serpapi"},
            offers_created=2,
        )

    monkeypatch.setattr("app.api.routes.admin_operations.sync_marketplace_products", fake_sync)
    sync_response = admin_marketplace_sync(
        payload=MarketplaceSyncIn(query="usb-c hub", countries=["IN", "SG"], note="Defense sync"),
        session=session,
        user=ADMIN,
    )
    assert sync_response["ok"] is True
    audit = session.scalar(select(AdminAuditEvent).where(AdminAuditEvent.action == "marketplace.live_sync"))
    assert audit is not None
    assert audit.note == "Defense sync"


def test_status_reports_live_country_counts_after_sync(session: Session) -> None:
    settings = Settings()
    initial = marketplace_provider_status(session, settings)
    assert initial["any_configured"] is False
    assert initial["live_countries_count"] == 0

    failed = sync_marketplace_products(
        session,
        settings,
        query="smart watch",
        countries=["IN", "SG"],
        provider="auto",
        now=NOW,
    )
    assert failed.ok is False
    assert "IN" in failed.countries_failed
    assert "SG" in failed.countries_failed
