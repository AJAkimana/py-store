# D2DTx Tracker API

The backend of Day 2 Day Transactions Tracker (D2DTx), a money tracker for a household. It stores transactions, budgets, assets and recurring charges (subscriptions, rent, loans), converts every amount to the household's currency at the rate of its date, and runs the scheduled jobs that record due payments and send budget alerts.

Serves the [D2DTx Tracker UI](../ui) through a GraphQL API.

## Stack

Python 3.12 · Django 5.2 · graphene-django (JWT auth) · PostgreSQL 14+ · Pipenv

## Setup

1. Have Python 3.12 and PostgreSQL 14 or later. `psycopg2` builds from source: on macOS put Homebrew's `postgresql` and `openssl` on the build path first. Use a `pg_dump` at least as new as the server, or backups fail.
2. Install the dependencies: `pipenv install --dev`
3. Copy `.env.example` to `app.env` and fill in the database and mail settings.
4. Create the tables: `pipenv run migrate`
5. Start the dev server: `pipenv run start` (http://localhost:8000)

## Everyday commands

| Command | What it does |
|---|---|
| `pipenv run manage test` | Run the tests |
| `pipenv run format` | Format the code (autopep8) |
| `pipenv run lint` | Lint (pylint) |
| `pipenv run graphql-schema` | Export the schema to `schema.graphql` for the UI |

## Deployment

Production runs gunicorn behind nginx, with scheduled jobs installed through `manage.py crontab add`; the unit files are in [deploy/](deploy). Production installs from `requirements.txt`, regenerated with `pipenv requirements --hash > requirements.txt` after changing the `Pipfile`.
