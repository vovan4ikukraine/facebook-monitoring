# facebook-monitoring

Python scanner for Facebook Marketplace listings with conservative UK flip evaluation.

## Gemini-only market estimate

For a promising listing, Gemini performs a second, more detailed assessment using the same original photos, title, description, asking price and seller details. It estimates a realistic UK resale value from its general knowledge and the listing evidence. No SoldComps, eBay Developer API, Back Market scraper, or separate market-data credentials are used.

**This is an approximate AI estimate, not a live market search.** Gemini cannot verify today's eBay sold prices or current listings in this mode. It must not claim that it checked current listings, invent sold examples, statistics or URLs, and should lower confidence when the exact model, storage, condition or battery health is unclear.

Existing programmatic profitability, confidence, liquidity and implausible-price checks remain in place. Only listings that pass all checks and the final Gemini verdict are sent to Telegram.

The second assessment consumes an additional Gemini API request for each promising candidate. Gemini free-tier quotas and rate limits still apply. The scanner does not require Google Cloud billing or separate market-data API keys.
