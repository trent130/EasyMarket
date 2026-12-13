# EasyMarket

EasyMarket is a student marketplace where students can buy and sell items within their school community.

## Features

- CustomUser Registration: Students can create an account to start buying or selling.
- Item Listing: Sellers can list their items with details and images.
- Search and Filter: Buyers can search for items and filter results based on categories.
- Secure Transactions: The platform ensures secure transactions between buyers and sellers.

## Getting Started

These instructions will get you a copy of the project up and running on your local machine for development and testing purposes.

### Prerequisites
- git config --global http.postBuffer 524288000

- Python 3.14
- [uv](https://docs.astral.sh/uv/)
- sql

### Installation

1. Clone the repo
   ```
   git clone https://github.com/trent130/Easymarket.git
   ```
2. Create a Python 3.14 environment and install packages
   ```
   uv venv --python 3.14 easymarket
   source easymarket/bin/activate
   uv pip install -r requirements.txt -r test-requirements.txt -c constraints.txt
   ```
3. Create local configuration from the example and replace the placeholder
   `SECRET_KEY` with a random value:
   ```bash
   cp .env.example .env
   python -c "import secrets; print(secrets.token_urlsafe(50))"
   ```
   The example ships `DEBUG=True`, which boots with SQLite and in-memory
   fallbacks. A `DEBUG=False` boot requires the full production configuration
   described in [Running with Docker](#running-with-docker).

## Usage

After setting up, run the development server:

```bash
python manage.py runserver
```

For ASGI and WebSocket support, use Daphne instead:

```bash
daphne -p 8000 students.asgi:application
```

Open your browser and visit `http://localhost:8000/`.

## Running with Docker

The image runs as an unprivileged user and only serves the application; it
does **not** migrate the database on start.

```bash
docker build -t easymarket .
# One-off deploy step, run before (re)starting the app container:
docker run --rm --env-file .env easymarket python manage.py migrate
docker run --env-file .env -p 8000:8000 easymarket
```

With `DEBUG=False` the settings refuse to start unless the production
configuration is complete: `SECRET_KEY`, `ALLOWED_HOSTS`, `FRONTEND_URL`,
`CORS_ALLOWED_ORIGINS`, `DB_NAME` (PostgreSQL) and `REDIS_HOST` must be set.
`ALLOW_SQLITE=1` / `ALLOW_IN_MEMORY_CHANNEL_LAYER=1` are explicit opt-ins for
the local-dev fallbacks and should not be used in production. Set
`TRUSTED_PROXY_COUNT` when running behind a reverse proxy so
`X-Forwarded-Proto` is trusted.

## Contributing

Contributions are what make the open source community such an amazing place to learn, inspire, and create. Any contributions you make are **greatly appreciated**.

1. Fork the Project
2. Create your Feature Branch (`git checkout -b feature/AmazingFeature`)
3. Commit your Changes (`git commit -m 'Add some AmazingFeature'`)
4. Push to the Branch (`git push origin feature/AmazingFeature`)
5. Open a Pull Request

## License

Distributed under the MIT License. See `LICENSE` for more information.

## Contact

trent130 - lawrencewafula408@gmail.com - email

Project Link: [https://github.com/trent130/Easymarket.git](https://github.com/trent130/Easymarket.git)

## Acknowledgements

- [greyworm](http://127.0.0.1:8000)
