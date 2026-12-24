# Charles Schwab Trader API Setup

Live accounts, what is stored, the order locks and how to stop everything: `docs/brokerage.md`.

## Developer Portal App Configuration

When creating an app on the Charles Schwab Developer Portal (`Production` environment):

- **API Products:** Select **Market Data Production** and **Accounts and Trading Production**.
- **Order Limit:** `120` requests per minute (maximum).
- **App Name:** Must be globally unique across Schwab developers (e.g., `Bullward-Workstation`).
- **App Description:** State clearly that it is for personal, self-directed trading and research (e.g., *"Personal trading workstation, market data research, and automated trading."*).
- **Callback URLs (strict exact-match rules):**
  1. Primary (local automatic OAuth listener): `https://127.0.0.1:8182`
  2. Fallback (click **Add Another**): `https://127.0.0.1`
  - Must use **`https://`** (not `http://`), **`127.0.0.1`** (not `localhost`), and **no trailing slash**.
  - Changing Callback URLs after an app reaches `Ready For Use` triggers a multi-day Schwab re-approval review, so register both up front.

## Credentials and OAuth 2.0 Lifecycle

In Schwab's portal, **Client ID / App Key** is your API key and **Client Secret** is your API secret. Store them only in the git-ignored root `.env` (never in code, logs, docs, or Git):

```dotenv
SCHWAB_CLIENT_ID=your_app_key_here
SCHWAB_CLIENT_SECRET=your_secret_here
SCHWAB_CALLBACK_URL=https://127.0.0.1:8182
SCHWAB_TOKEN_PATH=backend/data/schwab-token.json
```

- **Access Token:** Valid for **30 minutes** (refreshed automatically in the background).
- **Refresh Token:** Valid for **7 days** (requires a brief browser login + 2FA once per week to renew).
- **Paper Trading Note:** Schwab's Trader API has no official paper-trading sandbox; route simulated Schwab-fed tests through Bullward's local NBBO simulator.
