# EasyMarket

EasyMarket is a student-focused marketplace that enables students to buy and sell products within their school community.

The platform provides a dedicated marketplace where students can discover items, connect with sellers, manage listings, and conduct transactions within a familiar community.

## Features

* **User Accounts** — Students can register, authenticate, and manage their accounts.
* **Product Listings** — Sellers can create listings with product details, pricing, categories, and images.
* **Search & Filtering** — Buyers can search the marketplace and filter products by category.
* **Buyer & Seller Experience** — Users can browse available products and manage their own listings.
* **Real-Time Support** — Built with Django Channels and Daphne for asynchronous and real-time functionality.
* **API Support** — REST API functionality powered by Django REST Framework.
* **Authentication & Security** — Includes JWT and OTP-related authentication capabilities.
* **Payment Integration** — Includes support for M-Pesa integration through Daraja.

## Tech Stack

* **Backend:** Python 3.14, Django 6.1
* **API:** Django REST Framework
* **ASGI:** Django Channels, Daphne
* **Database:** SQLite for local development, PostgreSQL in production
* **Caching / Messaging:** Redis (in-memory fallbacks for local development)
* **Authentication:** JWT, Django OTP
* **Payments:** M-Pesa / Daraja
* **Frontend:** Next.js application in the separate EasyMarket-frontend repository; Django admin and legacy templates for back-office views
* **Media:** Pillow

## Getting Started

### Prerequisites

* Python 3.14
* [uv](https://docs.astral.sh/uv/) (recommended) or pip
* Git
* PostgreSQL and Redis only if you run with production-like settings (development defaults use SQLite and in-memory channels)

### Installation

1. Clone the repository:

```bash
git clone https://github.com/trent130/EasyMarket.git
cd EasyMarket
```

2. Create a Python 3.14 environment and install the pinned dependencies:

```bash
uv venv --python 3.14 easymarket
source easymarket/bin/activate
uv pip install -r requirements.txt -r test-requirements.txt -c constraints.txt
```

3. Create your local configuration and replace the `SECRET_KEY` and `JWT_SIGNING_KEY` placeholders with two different random values:

```bash
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(50))"  # run once per key
```

The example ships `DEBUG=True`, which boots with SQLite and in-memory fallbacks. It is a development template - deployments start from `.env.production.example` instead (see [Running with Docker](#running-with-docker)).

4. Apply database migrations:

```bash
python manage.py migrate
```

5. Start the development server:

```bash
python manage.py runserver
```

The application will be available at:

```text
http://localhost:8000
```

### Running with Daphne

Because EasyMarket supports ASGI (HTTP and WebSockets), you can also run it with Daphne:

```bash
daphne -p 8000 students.asgi:application
```

or use the development auto-reloader:

```bash
python3 watcher.py
```

## Running with Docker

The image runs as an unprivileged user and only serves the application; it does **not** migrate the database on start.

`.env.example` is a **development** template (`DEBUG=True`). Never deploy with it: for a real deployment copy `.env.production.example` to `.env.production` and fill in every value (it documents each setting inline).

Production:

```bash
cp .env.production.example .env.production   # then edit it
docker build -t easymarket .
# One-off deploy step, run before (re)starting the app container:
docker run --rm --env-file .env.production easymarket python manage.py migrate
docker run --env-file .env.production -p 8000:8000 easymarket
```

Local Docker (development only):

```bash
docker build -t easymarket .
docker run --env-file .env -p 8000:8000 easymarket
```

`SECRET_KEY` and `JWT_SIGNING_KEY` are always required, must differ from each other and are rejected if they are known placeholders (DEBUG included). With `DEBUG=False` the settings refuse to start unless the production configuration is complete: `ALLOWED_HOSTS`, `FRONTEND_URL`, `CORS_ALLOWED_ORIGINS`, `DB_NAME` (PostgreSQL), `REDIS_HOST`, `PAYMENT_HOST` (must be HTTPS) and the M-Pesa configuration (`MPESA_ENVIRONMENT` set to `sandbox` or `production`, plus `MPESA_CONSUMER_KEY`, `MPESA_CONSUMER_SECRET` and `MPESA_PASSKEY`) must be set. `ALLOW_SQLITE=1` / `ALLOW_IN_MEMORY_CHANNEL_LAYER=1` are explicit opt-ins for the local-dev fallbacks and should not be used in production. Set `TRUSTED_PROXY_COUNT` when running behind a reverse proxy so `X-Forwarded-Proto` is trusted.

The container exposes an unauthenticated `GET /healthz` endpoint that checks the database and the cache; the image declares a `HEALTHCHECK` against it, so `docker ps` shows the container as `healthy` once both dependencies answer.

## Media storage and backups

Uploads live under `MEDIA_ROOT` (default `./media`, overridable with the
`MEDIA_ROOT` environment variable) and `MEDIA_URL` (default `/media/`). In
production mount a persistent volume there - otherwise every redeploy loses
product images, avatars and verification documents:

```bash
docker volume create easymarket-media
# One-off deploy step: migrate, then run the app with the volume attached.
docker run --rm --env-file .env easymarket python manage.py migrate
docker run --env-file .env -p 8000:8000 -v easymarket-media:/app/media easymarket
```

S3-compatible object storage is an alternative, but it needs the optional
`django-storages[s3]` package and storage wiring that this repository does not
ship; the volume setup above is the supported configuration.

The public part of `MEDIA_ROOT` may be served by a reverse proxy, but the
`private/` sub-directory (verification documents, backups) must never be
exposed - those files are only downloaded through authenticated views. Example
nginx configuration:

```nginx
server {
    listen 443 ssl;
    server_name example.com;

    # Longest prefix wins: block the private media before the public alias.
    location /media/private/ {
        return 404;
    }
    location /media/ {
        alias /srv/easymarket/media/;
        add_header X-Content-Type-Options nosniff;
        expires 7d;
    }
    location /static/ {
        alias /srv/easymarket/staticfiles/;
        expires 30d;
    }
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
}
```

Admin backups (the `system/backup/` API) are JSON `dumpdata` files written
under `MEDIA_ROOT/private/backups/` and restored from there, so they survive
redeploys together with the media volume. Copy that volume off-host regularly;
an on-disk backup is not a disaster-recovery plan.


## Project Structure

EasyMarket is built around Django's application architecture, separating marketplace functionality, user management, persistence, authentication, and supporting services into maintainable components: `users`, `products`, `marketplace`, `orders`, `payment`, `chat`, `events`, `adminapp`, `staticpages`, with the project configuration in `students/`.

## Testing

See `docs/testing.md` for the exact commands (targeted tests, full suite, linting, coverage, migration check).

## Contributing

Contributions are welcome.

1. Fork the repository.
2. Create a feature branch:

```bash
git checkout -b feature/my-feature
```

3. Commit your changes:

```bash
git commit -m "Add my feature"
```

4. Push your branch:

```bash
git push origin feature/my-feature
```

5. Open a pull request.

For larger changes, consider opening an issue first to discuss the proposed implementation.

### Code size rules

Keep code files at 500 lines or fewer and break large changes into smaller commits. The pre-commit hook and CI enforce both limits; see `docs/code-size-rules.md` for the scope, the exclusions, and how to bypass the commit-size guard for intentional bulk changes.

## License

This project is distributed under the MIT License. See the `LICENSE` file for details.

## Author

**Lawrence Nyongesa**

* GitHub: `trent130`
* Website: `nyyongesa.me`
* Email: `nyyongesa@gmail.com`

## Repository

EasyMarket is available on GitHub under `trent130/EasyMarket`.
