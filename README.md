# Zero-Bot reseller starter

A small billing site built on the [Zero-Bot](https://zero-bot.net) reseller API. Fork it, add your payment provider and
your prices, and sell Zero-Bot servers under your own name. Your customers sign in to **your** site and never see
Zero-Bot.

Python 3.10+, FastAPI, SQLite. Small feature modules under `starter/`, one small API client (`zb.py`), plain HTML templates.

> **API version.** This starter uses the reseller API **v1** (`/api/reseller/v1`): webhooks, wallet history
> (`/transactions`), key scopes, the daily spending cap and `renewalCost`. v1 is being rolled out. If your account
> doesn't have it yet, the site still starts, but webhooks and some price checks won't work until it does.

You need a Zero-Bot reseller account. The reseller program is by invitation: ask at [zero-bot.net](https://zero-bot.net).

It is a starting point, not a finished shop.

## What it already does right

Keep these when you change it:

| | How |
|---|---|
| The API key | `ZB_KEY`, an environment variable on your server. Never in a page, an app or a repository. |
| Your customers | Your own accounts here: scrypt passwords, sessions in the database, a CSRF token on every form. Zero-Bot never sees their passwords. |
| Buying and renewing | An order is paid first, then done on Zero-Bot with an `Idempotency-Key` made with the order. After a timeout the same key is sent again, so your wallet is charged once. `/order` lets the customer pick 1 to 100 cycles; the price is the node's real per-cycle price (exact plan/location price, else the location's percent for the plan's tier) plus its surcharge, times cycles, and that most is sent as `expectedTotal`. A 409 spend-lock answer ("Another purchase from this shop is running") or still-running reply waits and retries with the same key, never a refusal. |
| Managing a server | `/servers/{id}` fetches the server fresh from the API and checks it is the signed-in customer's. From there: renew, change plan (a paid `plan` order priced from the server's node with Zero-Bot's daily-rate difference; `expectedTotal` is sent; a downgrade costs nothing), auto-renew on or off, and delete (confirm dialog; nothing is refunded). The page links the customer's recent orders for that server and hides the plan form until the server has a live term ("Renew the server first to change its plan."); it shows only the customer price, not your wallet's renewal cost. Suspending a server is the shop's control, in the `/shop` admin desk (or the Zero-Bot dashboard), never the customer's; a suspended server shows why and stays off until the shop switches it back on. |
| Account edit | `/account` fills the form from the Zero-Bot customer row and saves it with `PATCH /customers/{id}`; Zero-Bot validates the fields and its message is shown back. |
| Price changes | The most Zero-Bot can charge is sent as `expectedTotal`. A price that rose since is refused (409, nothing taken) instead of sold at a loss. |
| What is on sale | `/order` (and the admin's `/shop/buy`) list only server plans of your allowed tiers (`planType: "server"`, so app plans are left out, and retiring plans with `retireAt` are off sale), the server types (eggs) and the sellable locations (nodes) of those tiers, with a node's monthly surcharge shown. The "from" and "up to" quotes are the real node prices (exact or location percent). An order whose plan, egg and location do not go together is refused with Zero-Bot's own message before any order is made or charged. Renewing reads the server fresh from the API, never this site's cache. |
| Shop admin | `/shop` is a small desk for the reseller, behind HTTP Basic (`SHOP_ADMIN_PASSWORD`; off, 404, until it is set; non-ASCII credentials are a 401, not an error): the wallet and tenant, customers (suspend, invite, delete), servers (suspend, auto-renew, panel access, delete, renew one cycle, change plan with `expectedTotal`), buying a server for a customer through the reseller API (with `expectedTotal` and an `Idempotency-Key`), wallet transactions, webhook deliveries (test, retry) and the brand / panel-domain settings. Its forms use their own CSRF cookie. A charging form keeps its same `Idempotency-Key` across every error page (validation, 4xx, 5xx, timeout) until a success, so a retry cannot charge twice; an unrecognised key is replaced with a fresh one. |
| Signup | This site remembers each Zero-Bot customer its own signup just made until the local account is saved; a 409 on a later signup adopts only such a pending customer (matched email, no servers, at most an hour old) and never one made elsewhere, such as from the dashboard. |
| Password reset | The shop's desk gets a set-password link from the reseller API (`POST /customers/{id}/invite`, also on a customer's create) and passes it on: it opens `/auth/reset-password?token=…` here, which verifies the token at Zero-Bot's auth API and sets the customer's Zero-Bot (panel) password. For a link made from `/shop/customers` the same customer's login password on this site is set to the same new password and their old sessions are signed out. `/forgot-password` flags the account so the desk shows `(reset requested)`; Zero-Bot mails reseller customers nothing, so the shop sends the link itself. |
| Panel sign-in | The game panel sends a signed-out customer to `/sso/panel`. This site checks who they are and asks Zero-Bot for a one-use sign-in link. |
| Staying in step | Webhooks (`/webhooks/zero-bot`, signature checked, each event acted on once), plus a full sync every `SYNC_MINUTES`. Every event type is handled: the cache is refreshed for any event with `data.serverId`; `wallet.low_balance`, `server.auto_renew_failed` and `server.expired` log a warning; `ping` logs the test webhook. |

## What is yours to write

- **Payments.** `pay_stub` in `starter/orders.py` only pretends, and only with `STUB_PAYMENTS=1`. Mark an order paid from your
  provider's own confirmation (its webhook or a verified callback), never from what the customer's browser says.
  A working **PayStation** example is included (`starter/payments.py`, off until configured): set
  `PAYSTATION_MERCHANT_ID`, `PAYSTATION_PASSWORD` and `SITE_URL`, and the Pay button starts a PayStation hosted
  checkout for the order's price. The customer's return (`/payments/paystation/callback`), PayStation's IPN
  (`/payments/paystation/ipn`) and the Check payment button all ask PayStation's status API over HTTPS and settle the
  order once, only for a verified `success` answer of at least the order's price; a short payment is refused and an
  unknown answer is never paid. Replace it with your own provider if you use another gateway.
- **Prices.** `MARKUP` (30% by default), `buy_cost`, `renew_cost`. The markup is on the most Zero-Bot can charge your
  wallet, not on the list price: the dearest location's price (`priceTo`), the node's surcharge, and a server's own
  renewal cost (`renewalCost`).
- **Refunds.** An order Zero-Bot refused (`failed`, a 4xx answer) took nothing from your wallet, so refund your
  customer. A 5xx (Cloudflare's 52x too), 408 or 429 doesn't say whether you were charged: the order stays `paid` and the
  sync retries it with the same key. One still not settled 20 hours after its first try goes to `check` (the key lives 24
  hours). Look at `GET /transactions` before you refund or finish it.
- The look, emails to your customers (reset links are passed on by hand from `/shop` until you add mail), and anything else a shop needs.

## Run it

```bash
git clone https://github.com/Zero-Bot-net/reseller-starter.git
cd reseller-starter
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env    # then fill it in
set -a; . ./.env; set +a
.venv/bin/uvicorn app:app --port 8080
```

[uv](https://docs.astral.sh/uv/) works too: `uv venv .venv && uv pip install -p .venv/bin/python -r requirements.txt`.

To try it on your own machine without real payments, set `STUB_PAYMENTS=1` and `COOKIE_SECURE=0`, then open
http://127.0.0.1:8080.

For real use, put it behind https (nginx, Caddy). Then, in the Zero-Bot dashboard under **Reseller**:

1. **API:** make a key. This needs two-factor sign-in on your account. The site needs the `manage`, `spend` and
   `delete` scopes for every feature: `manage` for the customer and server switches and the account edit, `spend`
   for buying, renewing, plan changes and auto-renew, and `delete` only for deleting a server (or a customer). Drop
   `delete` — and the Delete button in `templates/server.html` — if you do not want customers deleting servers.
   Limit the key to your server's address.
2. **API → Daily spending cap:** the most a day's orders may take, so a leaked key costs at most that.
3. **API → Webhook:** `https://<your site>/webhooks/zero-bot`. Its secret goes in `ZB_WEBHOOK_SECRET`.
4. **Brand → Your own billing site:** `https://<your site>`, so the panel sends your customers to `/sso/panel`.

## Settings

| Variable | Meaning | Default |
|---|---|---|
| `ZB_KEY` | your reseller API key (`zbr_…`) | required |
| `ZB_API` | the API's address | `https://zero-bot.net/api/reseller/v1` |
| `ZB_SITE` | the Zero-Bot site for auth calls (reset-password); default is `ZB_API`'s site | derived |
| `ZB_WEBHOOK_SECRET` | the webhook's secret; without it every webhook is refused | empty |
| `SITE_NAME` | your shop's name | `My Hosting` |
| `SHOP_ADMIN_USER` | the `/shop` admin desk's Basic-auth user | `admin` |
| `SHOP_ADMIN_PASSWORD` | its password; empty leaves `/shop` off (404) | empty |
| `DB_PATH` | the SQLite file | `starter.db` |
| `STUB_PAYMENTS` | `1`: the Pay button marks an order paid. For trying it out only | `0` |
| `PAYSTATION_MERCHANT_ID` | PayStation merchant id (enables the PayStation checkout with the next two) | empty |
| `PAYSTATION_PASSWORD` | PayStation merchant password; never reaches a page or a log | empty |
| `PAYSTATION_SANDBOX` | `1`: talk to PayStation's sandbox host | `0` |
| `SITE_URL` | this site's public origin, e.g. `https://shop.example.com`; PayStation returns to `<SITE_URL>/payments/paystation/callback` | empty |
| `SYNC_MINUTES` | how often the full sync runs | `10` |
| `SYNC` | `0` turns the background sync off (the tests use this) | `1` |
| `COOKIE_SECURE` | `0` only for plain-http local testing | `1` |

## Shop admin

`/shop` is the reseller's own desk, guarded by HTTP Basic (`SHOP_ADMIN_USER`, default `admin`, and
`SHOP_ADMIN_PASSWORD`). With no password set the whole area answers 404, so a fresh copy has none. Put the site
behind https: Basic auth sends the password on every request. Admin forms carry their own CSRF token in the
`shop_csrf` cookie, separate from a customer's session.

- `/shop` — tenant, wallet credits, spent today and the daily cap, customer and server counts, domains.
- `/shop/customers` — search and page through Zero-Bot customers, see which have an account on this site, suspend,
  unsuspend, make a one-time invite link (that sets the customer's Zero-Bot password, not their login here), or delete.
  Suspending or deleting signs them out of this site too.
- `/shop/buy` — buy a server for any customer through the reseller API (`POST /customers/{id}/servers` with
  `planId`, `eggId`, `nodeId`, `cycles` and `expectedTotal` as the most the wallet may be charged, plus a hidden
  `Idempotency-Key`). Wallet credits are shown; there is no customer payment step here. The customer `/order` and
  pay flow still exists; this page is for reseller-side purchases and battletesting the server API.
- `/shop/servers` and `/shop/servers/{id}` — filter and page; suspend/unsuspend (the customer's page has no such
  button), toggle auto-renew, make the shop's own Zero-Bot account a subuser on the server's panel, delete (clears
  the local cache row), renew one cycle (`POST /servers/{id}/renew` with `cycles: 1` and `expectedTotal`) and change
  plan (`POST /servers/{id}/plan` with `newPlanId`, only to the plans offered for it; no `expectedTotal`). Both admin
  charges send hidden `Idempotency-Key` values made with the page.
- `/shop/transactions` — Zero-Bot's charges to your wallet (filter by type), to reconcile what you billed.
- `/shop/webhooks` — webhook URL and secret state, event list, recent deliveries with a retry button and a test
  button.
- `/shop/settings` — brand (name, logo, accent colour, support and site URL) and panel domain: set the host, verify
  it (point its proxied DNS at the panel per the CNAME / Zero-Bot's docs so `https://<host>/.well-known/zero-bot-panel`
  answers first), or remove it.

Changed only in the signed-in Zero-Bot dashboard, not here (an API key gets 403): the daily spending cap, the
webhook URL and secret, and API keys. The admin desk needs the `manage` scope for customer/server switches, webhook
test/retry, brand and panel domain; `spend` for buying, renewing, plan changes and auto-renew; and `delete` only for
deleting a server or customer.

## How an order flows

```
customer → /order → order "unpaid" → your payment provider confirms → "paid"
        → POST /customers/{id}/servers (Idempotency-Key, expectedTotal) → "done"
             ↘ 4xx refused                → "failed" (refund the customer)
             ↘ timeout / 5xx / 408 / 429  → stays "paid", the sync retries with the same key
             ↘ not settled after 20 hours → "check" (look at GET /transactions)
```

Renewals work the same way through `POST /servers/{id}/renew`. Plan changes are a `plan` order through
`POST /servers/{id}/plan` with `newPlanId` and `expectedTotal`: the estimate is the daily-rate difference over the
days left, priced from the server's node (exact plan/location price or location percent, and a due lower
`nextRenewalPrice`), rounded half-up as Zero-Bot does.

A customer's own pages show the plan, server type and location picked on the payment page, link a done order to its
server, list recent orders on the home page whatever their status, and list a server's orders on its page. An
unexpected Zero-Bot failure on a page (or a request it did not answer) is a short 502 page with its message.

## Test

```bash
.venv/bin/pip install pytest && .venv/bin/python -m pytest -q
```

The tests run the site against a fake API. They cover: signup creates the Zero-Bot customer; the catalog keeps to your
tiers; the catalog leaves out app plans, retiring plans and unsellable nodes; node exact/percent pricing and plan-change
estimates match Zero-Bot's rounding and `expectedTotal` is sent; an order with a mismatched egg or node is refused
before it is made; a buy that times out is retried with the same key and done once, and a spend-lock 409 waits
instead of failing; a refusal fails the order; an in-flight answer
waits; a form without its token is refused; `/sso/panel` signs in only a signed-in customer; a webhook is checked and
acted on once, and every event type is logged; a server page shows only its owner's server and its actions call the API;
a plan change is a paid order done once; the account edit updates Zero-Bot and the local email; a `/shop` invite link's
token sets both the Zero-Bot password and this site's login once (old sessions signed out, a short or mismatched
password never reaches Zero-Bot, a bad token shows Zero-Bot's message), `/forgot-password` flags the desk and the reset
auth call posts to Zero-Bot's auth API; the shop admin desk is
404 without a password, 401 without Basic auth, refuses forms without its CSRF token, and its customer/server actions
call the API and clean up local sessions, users and cached rows; the shop admin buys a server for a customer
(plan, egg, node, cycles, `expectedTotal`, idempotency key) and renews or changes plan from the server page (allowed
plans only), showing the API's refusals back; its transactions, webhook deliveries (test/retry), brand save and
panel-domain set/verify/remove call the API and show its refusals back; a customer renewal reads the server fresh
(not the cache), a completed order shows the plan, server type and location and links to the server, and an
unexpected Zero-Bot failure answers 502 with its message instead of a traceback. Admin charging forms keep their
Idempotency-Key across errors and a retry; non-ASCII Basic auth is a 401; a customer picks cycles on `/order`;
signup adopts only pending customers its own signup made; the server page hides the plan form without a live term
and does not leak `renewalCost`. The PayStation example is tested against a fake gateway: the checkout is started
with the order's price and one reference reused on retries; the callback, IPN and Check payment settle only on a
verified `success` of at least the price, once; a short payment and an unknown invoice settle nothing; an unreachable
status API answers 503 to the IPN; no provider means "Payments are not set up yet."

## Files

```
app.py                entry point: `uvicorn app:app`
zb.py                 the API client and the webhook signature check
starter/server.py     builds the FastAPI app from the route modules
starter/config.py     env settings
starter/db.py         SQLite schema, connection and clock
starter/auth.py       passwords, sessions, Zero-Bot customers
starter/web.py        pages, safe redirects, CSRF check
starter/admin.py      the shop admin desk's Basic auth and CSRF helpers
starter/catalog.py    catalog, pricing and markup
starter/servers.py    the cached servers
starter/orders.py     orders, payment stub, fulfilment and retries
starter/payments.py   optional PayStation checkout, status check and settlement
starter/routes/payments.py  PayStation callback and IPN
starter/sync.py       the periodic full sync
starter/routes/       one module per feature:
  auth.py             signup, login, logout
  account.py          /account (view and edit the customer's details)
  panel.py            /sso/panel
  shop.py             home, order, pay, server page and its actions (renew, plan, auto-renew, delete)
  webhooks.py         /webhooks/zero-bot
  admin.py            /shop (dashboard, buy, customers, servers, renew/plan, transactions, webhooks, settings) behind Basic auth
templates/            the pages (home, order, pay, server, account, login, signup, shop_*)
test_starter.py       tests against a fake API
```

## API reference

The full reference is in the Zero-Bot dashboard (**Reseller → API**), with an OpenAPI file to download. To try the API
by hand, use [reseller-console](https://github.com/Zero-Bot-net/reseller-console).

## Security

Found a security problem in this starter or the API? Please don't open a public issue. Contact Zero-Bot support through
[zero-bot.net](https://zero-bot.net) instead.

## License

[MIT](LICENSE)
