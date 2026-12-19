# Customer onboarding

How to give a customer a login and get their fantasy league connected.
Use the script — never insert rows by hand on only one database.

```bash
cd nba/database
uv run python scripts/onboard_customer.py --dry-run ...
uv run python scripts/onboard_customer.py ...
```

Run it from the NUC with the normal write sections (`cockroach-write`,
`jetson-write`).

## Why two databases

Since the 2026-11-14 cutover, customer data is split on purpose:

- **CockroachDB** serves the hosted entry point. It authenticates logins and
  lists the leagues a customer can open (runtime read on every session).
- **Jetson Postgres** serves ingestion. The scheduled `fty.*` jobs read the
  registered leagues and ESPN credentials there.

`scripts/publish_registry.py` only copies `fty.league` and
`fty.league_competitor` from the Jetson back to Cockroach (weekly on the NUC).
It does **not** copy any `customer*` table. A new customer therefore always
requires writes to both databases; writing only one leaves onboarding broken.

## Required tables per database

| Database | Table | Why it is required | Written by |
| --- | --- | --- | --- |
| CockroachDB | `fty.customer` | Entry authenticates against `fty.customer_vw` (email → `customer_id`, `password_hash`) and reads the display name. | `onboard_customer.py` |
| CockroachDB | `fty.customer_league` | Entry lists the customer's leagues from `fty.customer_league_vw` joined to `fty.league_vw`; `competitor_id` is bound into the signed handoff token. | `onboard_customer.py` |
| Jetson | `fty.customer_league` | Ingestion decides which leagues to connect from this table (`nba/database/__main__.py::connect_leagues`; `scs_hub.fty.FtyComponent._registered_leagues` for manual runs). | `onboard_customer.py` |
| Jetson | `fty.customer_platform` | ESPN `swid` / `espn_s2` JSONB credentials used by ingestion to connect to the league. Only needed when no other customer already covers the league. | `onboard_customer.py` |

Deliberately **not** written:

- `fty.customer` on the Jetson — nothing there reads it; the copy is a cutover
  seed leftover.
- `fty.customer_platform` on CockroachDB — nothing there reads it (entry does
  not touch credentials); the copy is a cutover seed leftover.
- `fty.league` / `fty.league_competitor` — ingestion writes them from ESPN on
  the Jetson; `publish_registry.py` publishes them to Cockroach.

If any required row is missing:

- no Cockroach `fty.customer` → login fails ("Invalid email or password");
- no Cockroach `fty.customer_league` → login succeeds but no league is listed;
- no Jetson `fty.customer_league` → the league is never fetched/updated;
- no Jetson `fty.customer_platform` and no other credentialed customer on the
  same league → ingestion cannot connect.

Multiple customers can share a league. Credentials are joined through
`customer_platform`, so a second customer joining an already-covered league
does not need their own `fty.customer_platform` row.

## Inputs

Collect from the customer:

- name, email, desired password, slug (optional; derived from the name);
- platform (default `ESPN`), league ID, season (defaults to the current season
  from `scs_hub.Context`), and their `competitor_id` in that league.

If this is a **new league** nobody else covers, also collect their ESPN `SWID`
and `espn_s2` via the helper in `nba/fty/customer` (`docs/index.html` /
`get_espn_credentials.py`). Never pass secrets on the command line or paste
them into chat/commits.

Environment variables used by the script:

| Variable | Required | Purpose |
| --- | --- | --- |
| `NBA_SET_PASSWORD` | yes (or interactive prompt) | Customer password, hashed with bcrypt cost 12 by default (`NBA_SET_COST` overrides) |
| `ESPN_SWID`, `ESPN_S2` | only if the league has no credentialed customer yet | ESPN session cookies stored in `fty.customer_platform.credentials` |

Example:

```bash
NBA_SET_PASSWORD='...' \
  uv run python scripts/onboard_customer.py \
  --email customer@example.com \
  --name "Customer Name" \
  --league-id 123456 \
  --competitor-id 7
```

`--dry-run` validates the competitor against `fty.league_competitor` on the
Jetson and prints every row it would insert/update without writing. The script
is idempotent: rerunning by email reuses the existing `customer_id` and resets
the password; `fty.customer_league` is updated in place if `competitor_id`
changes.

## After onboarding

Existing league (already ingested and deployed): nothing else is needed. The
entry reads Cockroach at runtime, so the customer can log in immediately; the
next scheduled ingestion run already has the league registered.

New league or new league-season:

1. The next `fty.*` database run connects the league on the Jetson (or run
   `hub.fty.connect_leagues()` + the `fty.get_*` methods manually against
   `jetson-write`). This populates `fty.league`, `fty.league_competitor`, etc.
2. On the NUC run `uv run python scripts/publish_registry.py` so Cockroach's
   `fty.league_vw` / `fty.league_competitor_vw` include it (or wait for the
   Monday 12:30 UTC cron).
3. The NUC dashboard cron provisions a missing `shaggycamel/espn-<league_id>`
   HF Space automatically once the league is active on the Jetson; to do it
   now run `PROVISION=1 bash deploy/cron.sh` in `nba/fty/league_dash`.
   See `nba/fty/league_dash/docs/NUC_DEPLOY.md`.

## Verify

- `--dry-run`, then the real run, prints the `customer_id` and each row
  changed.
- Log in at `https://shaggycamel-entry.hf.space/` (or run the e2e suite with
  `E2E_EMAIL` / `E2E_PASSWORD` from `~/.config/scs_e2e.env`).
- Never print or log `password_hash`, `swid`, or `espn_s2`.

## Password resets only

Rerun `onboard_customer.py` with the same email (safe, updates
`password_hash`), or from `nba/fty/league_dash`:

```bash
NBA_DB_SECTION=cockroach-write NBA_SET_PASSWORD='...' \
  Rscript scripts/set_customer_password.R customer@example.com
```

`cockroach-read` cannot write `fty.customer`; the old `NUC_DEPLOY.md` example
using it was wrong.
