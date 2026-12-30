# Gated Community Kitchen (Emerald Heights)

Full-stack, role-isolated resident food & tiffin platform built with **Flask**, **MongoDB / MongoDB Atlas**, **Werkzeug**, **Groq**, **Bootstrap 5**, and **Chart.js**.

## Project Files

- `index.html` — Exact Dark Obsidian & Amber Gold frontend UI across Customer, Home Chef, Delivery Partner, Administrator, and About Us modules.
- `static/backend_sync.js` — Client-side bridge connecting the UI to Flask REST endpoints (`/api/bootstrap`, `/api/sync`, `/api/auth/login`, `/api/auth/logout`, `/api/search/parse`).
- `app.py` — Flask application server, session-based role isolation, REST APIs, and Groq natural-language search integration.
- `db.py` — PyMongo + Certifi MongoDB Atlas manager across all 15 collections (`users`, `customers`, `chefs`, `delivery_partners`, `food_items`, `food_inventory`, `orders`, `cart`, `payments`, `reviews`, `notifications`, `food_waste_records`, `promotions`, `marketing_campaigns`, `marketing_analytics`) with automatic local fallback when MongoDB is unavailable (on Render the app stops with an error instead).
- `test_app.py` — Automated `unittest` suite (47 tests).
- `requirements.txt` — Python dependencies.
- `.env.example` — Environment variable template (`FLASK_SECRET_KEY`, `MONGO_URI`, `MONGO_DB_NAME`, `GROQ_API_KEY`).

## Demo Resident Accounts

**The demo passwords are for local use only.** They are public, so never use them on a site other people can reach. For an online site, set your own `DEMO_PASSWORD` (customer, chef and delivery accounts) and `ADMIN_DEFAULT_PASSWORD` before the first start. On Render the app does not start without both.

| Role | Email | Flat / Unit | Password |
| :--- | :--- | :--- | :--- |
| Customer | `ananya@emeraldheights.in` | `B-402` | `customer123` |
| Home Chef | `priya.chef@emeraldheights.in` | `A-204` | `chef123` |
| Delivery Partner | `arun.delivery@emeraldheights.in` | `Ground Floor` | `delivery123` |
| Administrator | `admin@emeraldheights.in` | `Admin-01` | set by you in `ADMIN_DEFAULT_PASSWORD` before the first start |

## Setup & Run

```bash
pip install -r requirements.txt
cp .env.example .env      # then set FLASK_SECRET_KEY to a long random value
python app.py
```

Production WSGI:

```bash
gunicorn app:app
```

Run automated tests (47 tests, including security regression tests):

```bash
python -m unittest test_app.py -v
```

## Security notes

- **Admin accounts** cannot be created by sign-up; only seeded/existing Administrators exist.
- **Prices are decided by the server**: menu prices, server-validated coupons and the fixed 10% bulk discount. Totals sent by the browser are ignored.
- **Payments**: `GCK_DEMO_PAYMENTS=1` simulates payments for demos (free wallet top-ups, UPI marked paid). With `GCK_DEMO_PAYMENTS=0` (use this for real residents) top-ups are refused, UPI orders show *Payment Pending Verification*, meal plans are paid from the wallet, and an Administrator credits wallets with `POST /api/admin/wallet/credit` (`{"email": "...", "amount": 500, "reference": "UPI ref"}`).
- **Delivery OTP** is random per order, visible only to the customer (and Admin), and required to mark an order delivered. Wrong guesses are limited.
- Chefs can only change their own dishes, orders and reviews; delivery partners only their own assigned deliveries.
- Cancelling or rejecting an order refunds wallet payments and returns stock.
- Sign-in attempts are rate-limited, cross-site requests are blocked, and HTML is stripped from all API responses.
- The dev server listens on `127.0.0.1` only. Set `HOST=0.0.0.0` to share it; `FLASK_DEBUG=1` works only on localhost.
