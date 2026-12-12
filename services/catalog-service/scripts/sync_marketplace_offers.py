"""Sync live multi-country marketplace offers (Amazon / eBay) into the catalog.

Examples:
    python -m scripts.sync_marketplace_offers --query "wireless headphones" --countries IN,SG
    python -m scripts.sync_marketplace_offers --query "usb-c hub" --countries SG,MY --provider ebay
"""

from __future__ import annotations

import argparse
import json
import sys

from app.config import get_settings
from app.db import SessionLocal
from app.services.marketplace_feeds import sync_marketplace_products


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync live multi-country marketplace offers into SourceAI.")
    parser.add_argument("--query", required=True, help="Product search query to compare across countries.")
    parser.add_argument(
        "--countries",
        default="IN,SG",
        help="Comma-separated ISO country codes (default: IN,SG; eBay supports SG,MY,US,GB,AU).",
    )
    parser.add_argument(
        "--provider",
        default="auto",
        choices=["auto", "amazon_serpapi", "amazon_rapidapi", "ebay"],
        help="Marketplace provider adapter (default: auto).",
    )
    parser.add_argument("--variant-id", type=int, default=None, help="Attach live offers to an existing variant ID.")
    parser.add_argument("--category-slug", default=None, help="Optional target category slug for new products.")
    parser.add_argument("--limit", type=int, default=3, help="Offers per country (1-10, default: 3).")
    parser.add_argument(
        "--mode",
        default="BOTH",
        choices=["BOTH", "LOCAL", "BULK"],
        help="Offer mode: BOTH (retail AIR + wholesale SEA), LOCAL, or BULK (default: BOTH).",
    )
    parser.add_argument("--bulk-moq", type=int, default=10, help="MOQ for BULK wholesale offers (default: 10).")
    parser.add_argument("--no-fx-refresh", action="store_true", help="Skip live FX refresh after syncing offers.")
    args = parser.parse_args(argv)

    countries = [code.strip().upper() for code in args.countries.split(",") if code.strip()]
    settings = get_settings()
    with SessionLocal() as session:
        result = sync_marketplace_products(
            session,
            settings,
            query=args.query,
            countries=countries,
            provider=args.provider,
            variant_id=args.variant_id,
            category_slug=args.category_slug,
            limit_per_country=args.limit,
            mode=args.mode,
            bulk_moq=args.bulk_moq,
            refresh_fx=not args.no_fx_refresh,
        )
        if result.ok:
            session.commit()
        else:
            session.rollback()
    print(json.dumps(result.as_dict(), indent=2))
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
