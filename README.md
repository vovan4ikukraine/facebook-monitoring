# facebook-monitoring

Python scanner for Facebook Marketplace listings with conservative UK flip evaluation.

## Market estimate

Gemini performs a second, more detailed assessment of promising listings using the original photos, description, asking price, and the model's general knowledge of UK resale values. No SoldComps, eBay Developer API, Back Market scraper, or other market-data credentials are required.

**Important:** this is an approximate AI estimate, not a live search. Gemini cannot verify today's eBay sold prices or current listings in this mode. It must label uncertain estimates conservatively, reduce confidence when the exact model/storage/condition is unclear, and never invent completed-sale examples. Programmatic profit, confidence, liquidity and implausible-price gates still apply before Telegram delivery.

The second Gemini assessment uses the configured Gemini API models and consumes an additional model request for each promising candidate. Free-tier quotas and rate limits still apply.

## Free credentials

Add these values to the local `.env` file. Never commit `.env`.

- `SOLDCOMPS_API_KEY`: create a free key at [SoldComps.io](https://www.soldcomps.io). Its published free plan currently includes 2,000 credits/month. This is a third-party service, not eBay.
- `EBAY_CLIENT_ID` and `EBAY_CLIENT_SECRET`: create an eBay developer application to enable current active listings through the official Browse API. These are required while `market_required: true`.
- Back Market lookup uses its public UK search page and may be unavailable if the page changes or blocks automated requests.

Market results are cached in the existing SQLite state table for the configured number of days. Successful sold-price results use the configured cache lifetime; failed or empty results are retried after 15 minutes. The default sold lookup returns at most 8 sales per query to limit free-credit use. Failed requests or missing source data are not invented.

Google Search Grounding is not used, so this feature does not require Google Cloud billing.
