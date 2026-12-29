# facebook-monitoring

Python scanner for Facebook Marketplace listings with conservative UK flip evaluation.

## AI assessment and provider fallback

Each promising listing receives one complete AI assessment; the scanner does not send a duplicate second Gemini request for a market estimate. The model uses the listing text and original photos to estimate a cautious UK resale value from its general knowledge. It does not perform a live market search and must not invent sold examples, current listings, statistics or URLs. A separate short, text-only Gemini verdict remains as the final decision gate after the programmatic profitability checks; it intentionally sends no photos. A successful candidate therefore normally needs an image assessment plus a compact final verdict, rather than the previous extra image-based market pass.

Gemini is the primary provider. If Gemini is rate-limited or unavailable, the scanner can try:
- Gemini fallback model: `gemini-3.5-flash-lite`
- Groq vision: `qwen/qwen3.8-27b`
- OpenRouter free vision model: `google/gemma-4-31b-it:free`

Gemini remains required as the configured primary API key. An optional second Google account can be configured with `GEMINI_BACKUP_API_KEY`; the bot tries the primary and fallback Gemini models on the first account, then both models on the secondary account. Groq and OpenRouter are optional: add `GROQ_API_KEY` and/or `OPENROUTER_API_KEY` to your local `.env`. Never commit real keys. The optional providers are called only after Gemini fails. Their free-tier limits and model availability can change; check each provider dashboard. Groq and OpenRouter are independent services and have their own limits.

The same photos and listing context are passed to the fallback provider. A fallback model may assess condition or resale value differently, so its result remains subject to the scanner's existing programmatic profitability, confidence, liquidity, geography and final-verdict checks.

## API resilience

Gemini calls use a bounded HTTP timeout and at most one retry for transient overloads. A daily free-tier quota error opens a 24-hour process-local circuit breaker rather than repeatedly requesting a quota that cannot recover during the day. Telegram polling uses exponential reconnect backoff and bounded shutdown.
