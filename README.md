# facebook-monitoring

Python scanner for Facebook Marketplace listings with conservative UK flip evaluation.

## Market research

Potential flip candidates can be checked against:
- eBay UK sold comparables through [SoldComps.io](https://www.soldcomps.io) (third-party provider; free plan currently advertises 2,000 credits/month).
- Current eBay UK asking prices through the official eBay Browse API.
- Public Back Market UK product pages for refurbished prices and, where exposed by the page, the displayed new-price reference.

Sold prices and active asking prices are kept separate. Gemini receives the sourced market context together with the original listing photos and description, then reassesses the realistic resale price and risks. Programmatic profit, confidence, liquidity and implausible-price gates still apply before Telegram delivery. Listings without enough sold-price evidence are not sent when `market_required: true`.

### Free credentials

Add these optional values to the local `.env` file. Never commit `.env`.

- `SOLDCOMPS_API_KEY`: create a free key at [SoldComps.io](https://www.soldcomps.io). Its published free plan currently includes 2,000 credits/month. This is a third-party service, not eBay.
- `EBAY_CLIENT_ID` and `EBAY_CLIENT_SECRET`: create an eBay developer application to enable current active listings through the official Browse API. These credentials are optional; without them, the active eBay price comparison is unavailable.
- Back Market lookup uses its public UK search page and may be unavailable if the page changes or blocks automated requests.

Market results are cached in the existing SQLite state table for the configured number of days. Successful sold-price results use the configured cache lifetime; failed or empty results are retried after 15 minutes. The default sold lookup returns at most 8 sales per query to limit free-credit use. Failed requests or missing source data are not invented.

Google Search Grounding is not used, so this feature does not require Google Cloud billing.
