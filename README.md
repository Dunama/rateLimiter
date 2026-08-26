# Rate Limiter

A FastAPI + [SlowAPI](https://slowapi.readthedocs.io/) service demonstrating request rate limiting, with notes on how rate limiting is designed and applied in production systems.

```
GET /        → 2 requests / minute
GET /home    → 5 requests / minute
```

## Table of contents

- [What is a rate limiter](#what-is-a-rate-limiter)
- [Why rate limit](#why-rate-limit)
- [Core algorithms](#core-algorithms)
- [Where rate limiting happens (the stages)](#where-rate-limiting-happens-the-stages)
- [This project](#this-project)
- [How to improve this rate limiter](#how-to-improve-this-rate-limiter)
- [Real-life scenarios](#real-life-scenarios)
  - [Payment platforms](#payment-platforms)
  - [Subscription / SaaS tiers](#subscription--saas-tiers)
  - [Social & consumer apps](#social--consumer-apps)
  - [Infrastructure & auth](#infrastructure--auth)
- [How companies actually operate this](#how-companies-actually-operate-this)
- [Further reading](#further-reading)

## What is a rate limiter

A rate limiter is a control that caps how many operations a client (a user, API key, IP address, device, or service) can perform in a given time window. It sits between a consumer and a resource — an API endpoint, a database, a queue, a login form — and rejects, delays, or degrades requests once a threshold is crossed.

It answers one question over and over: **"has this identity already used its budget for this window?"**

## Why rate limit

- **Availability** — stop one client (buggy retry loop, scraper, DDoS) from starving the resource for everyone else.
- **Cost control** — every request has a cost (compute, a downstream LLM/API call, a database read). Limiting caps spend.
- **Fairness** — enforce that free-tier users don't consume the capacity paid for by enterprise customers.
- **Security** — slow down brute-force login attempts, credential stuffing, OTP-guessing, and enumeration attacks.
- **Contractual/legal** — enforce the terms a customer actually paid for (e.g., "1,000 API calls/day on the Starter plan").
- **Protect upstream dependencies** — you may be fine handling 10k req/s, but the card network or SMS provider behind you isn't.

## Core algorithms

| Algorithm | How it works | Good for | Weakness |
|---|---|---|---|
| **Fixed window** | Count requests in a clock-aligned window (e.g. 00:00–00:59) | Simple, cheap | Burst at window boundary can double the effective rate |
| **Sliding window log** | Store a timestamp per request, count how many fall in the trailing window | Accurate | Memory grows with request volume |
| **Sliding window counter** | Weighted average of current + previous fixed window | Good accuracy, low memory | Approximation, not exact |
| **Token bucket** | Bucket refills at a fixed rate; each request consumes a token; allows short bursts up to bucket size | Most APIs (Stripe, GitHub) | Slightly more state to manage |
| **Leaky bucket** | Requests queue and drain at a constant rate | Smooths bursty traffic into a steady output rate | Adds latency; queue can overflow |
| **Concurrency limiter** | Caps *simultaneous* in-flight requests rather than requests/time | Protects resources sensitive to concurrency, not just volume (DB connections, GPU workers) | Different problem than throughput limiting — often combined with the above |

`slowapi` (used here) implements a fixed/sliding window strategy on top of [`limits`](https://limits.readthedocs.io/), storing counters in memory by default or in Redis/Memcached for multi-process deployments.

## Where rate limiting happens (the stages)

Rate limiting isn't one layer — production systems typically apply it in several places, each catching a different failure mode:

1. **Edge / CDN / WAF** (Cloudflare, AWS WAF, Akamai) — blocks volumetric abuse and bots before it ever reaches your infrastructure.
2. **API Gateway / Load balancer** (Kong, AWS API Gateway, NGINX, Envoy) — coarse per-IP or per-API-key limits, often the first configurable layer app teams touch.
3. **Application layer** (this project — SlowAPI/FastAPI, Django-ratelimit, Express `rate-limiter-flexible`) — business-aware limits: per-user, per-plan, per-endpoint, per-action (e.g. "3 password resets/hour" vs "1000 reads/hour").
4. **Service-to-service / internal** — one microservice throttling calls to another to protect shared infra (DB, cache, message broker).
5. **Third-party/downstream dependency** — throttling *your own outbound* calls to a partner API (payment processor, SMS gateway) to stay under *their* limit and avoid getting banned.
6. **Client-side / SDK** — official SDKs (Stripe's, Twilio's) implement backoff and self-throttling so well-behaved clients rarely hit a 429 in the first place.

A mature system layers cheap/coarse limits at the edge and precise/business-aware limits close to the resource.

## This project

- `main.py` — FastAPI app with two endpoints, limited by client IP (`get_remote_address`) using `slowapi`.
- In-memory storage (`Limiter` default) — counters reset on restart and are **not shared across worker processes**.
- Exceeding the limit returns `429 Too Many Requests` via `_rate_limit_exceeded_handler`.

Run it:

```bash
pip install -r requirements.txt
fastapi dev main.py
# then hit http://127.0.0.1:8000/ more than twice in a minute
```

## How to improve this rate limiter

Concrete, ordered by impact:

1. **Fix the endpoint bug** — `@limiter.limit("5/minutes")` uses `minutes` (plural); `limits`' grammar expects `minute`/`second`/`hour`/`day`. As written this either fails to parse as intended or silently falls back — always use the singular unit (`"5/minute"`).
2. **Move off in-memory storage** — the default backend is per-process and resets on restart. In production, back it with **Redis** (`Limiter(storage_uri="redis://localhost:6379")`) so limits are shared across workers/replicas and survive restarts.
3. **Key by more than raw IP.**
   - IPs are shared behind NAT/corporate proxies and rotate on mobile networks — one abusive user can throttle many innocent ones, and IP-hopping attackers evade it entirely.
   - Prefer keying by **authenticated identity** (user ID, API key) when available, falling back to IP for anonymous traffic:
     ```python
     def rate_limit_key(request: Request) -> str:
         api_key = request.headers.get("X-API-Key")
         return api_key or get_remote_address(request)

     limiter = Limiter(key_func=rate_limit_key)
     ```
4. **Differentiate limits by endpoint sensitivity**, not one blanket number. Auth/OTP/password-reset endpoints need tight limits (e.g. `5/hour`); read-only public endpoints can be generous.
5. **Add tiered limits by plan/role** — decorate or configure per-user-tier limits (see [Subscription tiers](#subscription--saas-tiers) below) rather than a single hardcoded string.
6. **Return standard rate-limit headers** so well-behaved clients can self-throttle instead of guessing:
   - `X-RateLimit-Limit`, `X-RateLimit-Remaining`, `X-RateLimit-Reset`, and `Retry-After` on `429` responses. `slowapi` can be configured to emit these; make sure they're actually wired up.
7. **Use token bucket instead of fixed window for burst tolerance** — a strict fixed window either blocks legitimate short bursts (a user double-clicking) or allows a 2x burst at the window boundary. `limits` supports `MovingWindow`/token-bucket-style strategies — pick deliberately rather than accepting the default.
8. **Add a concurrency limit alongside the rate limit** for expensive endpoints (file processing, LLM calls, report generation) — throughput limits don't stop 50 slow requests running at once from exhausting a thread/connection pool.
9. **Fail open vs fail closed, on purpose.** If Redis is down, decide explicitly: block all traffic (safer for security-critical limits) or allow all traffic (safer for availability-critical, low-risk endpoints). The default library behavior may not match what you want for each endpoint.
10. **Log and alert on 429s** — a spike in rate-limit rejections is itself a signal (attack, misbehaving client, or a limit set too aggressively) and should be observable, not just silently returned to the caller.
11. **Test the limiter** — assert `429` is returned after N+1 requests within a window, and that the counter resets correctly after the window elapses.

## Real-life scenarios

Rate limiting is not one-size-fits-all — the *shape* of the limit reflects the business risk it's protecting against.

### Payment platforms

Payment APIs combine several limiter types simultaneously because the cost of getting it wrong is money or fraud, not just server load:

- **Stripe** — publishes explicit limits (roughly 100 read + 100 write requests/second in live mode, lower in test mode), implements **token bucket** limiting, and returns `Retry-After` headers. Stripe also rate-limits **card-testing/fraud patterns** specifically — repeated small-value or repeated-declined charges from the same source get throttled or blocked independent of the general API limit, because that pattern indicates stolen-card testing, not legitimate traffic.
- **PayPal / Adyen** — apply tighter limits on **authorization/charge** endpoints than on read endpoints (fetching a transaction), and apply separate, much stricter limits to **retry/refund** endpoints to prevent duplicate-charge or refund-fraud loops.
- **Card networks (Visa/Mastercard) via processors** — enforce **velocity limits** per card (e.g. max N transactions or max $ amount in 24h) — this is a rate limiter applied to a *payment instrument*, not an API client, to catch stolen-card fraud regardless of which merchant/API is used.
- Common pattern: **idempotency keys** are paired with rate limiting — a client can safely retry a failed payment request without it counting as a second charge or consuming double the rate budget.

### Subscription / SaaS tiers

This is where rate limiting becomes a **product/pricing** mechanism, not just an ops control:

| Plan | Typical limit shape | Example |
|---|---|---|
| Free | Low request/day cap, low concurrency, no burst | GitHub API: 60 req/hour unauthenticated |
| Authenticated/Hobby | Higher cap, per-user key | GitHub API: 5,000 req/hour authenticated |
| Pro/Team | Much higher cap, priority queueing | OpenAI/Anthropic: tier-based requests-per-minute *and* tokens-per-minute, tiers unlock automatically as spend history grows |
| Enterprise | Custom/negotiated limits, dedicated capacity, SLA-backed | Twilio, Stripe: account managers can raise limits on request; some offer dedicated infrastructure |

Examples of how companies operationalize this:

- **GitHub** — unauthenticated requests: 60/hour by IP. Authenticated: 5,000/hour by token, higher for GitHub Apps/Enterprise. This directly incentivizes signing up (identity-based limiting as a growth lever, not just abuse control).
- **Anthropic / OpenAI** — limits are two-dimensional: **requests per minute (RPM)** *and* **tokens per minute (TPM)**, because token volume is the real cost driver, not request count. Usage tiers increase automatically as an account's billing history grows — the limit is a function of trust/spend, not a flat plan tier.
- **Twilio** — separate limits per channel (SMS throughput per number is limited by carrier rules, not just Twilio's own infra) — this is a case where the rate limit is inherited from a *downstream* dependency (the carrier network) and Twilio's API limiter exists partly to protect that relationship.
- **Slack** — tiered rate limits per API method (`Tier 1`–`Tier 4`), because some methods (posting a message) are far cheaper to serve than others (searching all messages in a workspace) — the limit is scoped per-endpoint, not per-app.

### Social & consumer apps

- **Action-based, not just API-based limits** — Twitter/X limits *actions* like follows, DMs, and posts per day, independent of general API rate limits, specifically to slow spam/bot behavior. A "like" and a "read timeline" call are not equally rate-limited even at the same volume.
- **Login/auth throttling** — most consumer apps rate-limit login attempts per account *and* per IP (e.g. 5 attempts, then a cooldown or CAPTCHA) to blunt credential-stuffing without permanently locking out a legitimate user who mistypes a password.

### Infrastructure & auth

- **OTP/2FA endpoints** — extremely tight limits (e.g. 3–5/hour) because each attempt either costs money (SMS) or is a brute-force vector against a short numeric code.
- **Password reset** — rate-limited per account to prevent email/SMS-bombing a user as a harassment vector, separate from the general API limit.
- **DNS/CDN providers** (Cloudflare) — apply rate limiting as a first line of DDoS defense, often before any application-layer logic runs at all.

## How companies actually operate this

Patterns that recur across the examples above:

- **Limits scale with trust, not just plan.** Anthropic/OpenAI raise limits automatically based on account age and spend history; new accounts start conservative regardless of the card on file, to blunt abuse from freshly-created accounts.
- **The limit unit matches the real cost driver.** Token-based APIs limit tokens, not just requests. Payment APIs limit both request rate *and* transaction velocity per instrument. SMS providers are bounded by carrier throughput, not just their own infra.
- **Security-sensitive actions get their own, much stricter budget**, decoupled from general throughput limits (login, OTP, password reset, refunds).
- **429s are a UX surface, not a dead end.** `Retry-After` headers and clear error bodies let well-built clients back off gracefully instead of hammering harder.
- **Enterprise customers get an escape hatch** — negotiated limits, dedicated infrastructure, or account-manager-adjustable caps — because a flat limit that works for a hobbyist breaks a large customer's legitimate traffic.

## Further reading

- [Stripe: Rate limiters](https://stripe.com/blog/rate-limiters)
- [Cloudflare: What is rate limiting?](https://www.cloudflare.com/learning/bots/what-is-rate-limiting/)
- [SlowAPI docs](https://slowapi.readthedocs.io/)
- [`limits` library (strategies used by SlowAPI)](https://limits.readthedocs.io/)
