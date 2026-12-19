"""Onboard a customer into the two-database split.

Writes the minimal set of rows each host actually reads:

    Cockroach   fty.customer          login (email + password_hash) and name
                fty.customer_league   leagues the entry point lists and maps
    Jetson      fty.customer_league   leagues the fty ingestion connects to
                fty.customer_platform ESPN credentials for a league nobody
                                      else already covers

``fty.customer`` is never written to the Jetson (nothing there reads it), and
``fty.customer_platform`` is never written to Cockroach (nothing there reads
it). See docs/CUSTOMER_ONBOARDING.md.

Password comes from NBA_SET_PASSWORD (or a prompt); ESPN credentials, only
needed when the league has no credentialed customer yet, come from ESPN_SWID
and ESPN_S2. Secrets are never accepted on the command line.

Usage:
    uv run python scripts/onboard_customer.py --dry-run ...
    uv run python scripts/onboard_customer.py ...
"""

import argparse
import getpass
import json
import os
import re
import sys

import bcrypt
import sqlalchemy
from scs_hub import Database
from scs_hub.context import Context

DEFAULT_BCRYPT_COST = 12


def slugify(value: str) -> str:
    slug = re.sub(r'[^a-z0-9]+', '-', value.lower()).strip('-')
    if not slug:
        raise SystemExit(f'cannot derive a slug from {value!r}; pass --slug')
    return slug


def read_one(conn, query: str, params: dict):
    return conn.execute(sqlalchemy.text(query), params).mappings().first()


def read_all(conn, query: str, params: dict):
    return conn.execute(sqlalchemy.text(query), params).mappings().all()


def get_password() -> str:
    password = os.environ.get('NBA_SET_PASSWORD')
    if password is None:
        if not sys.stdin.isatty():
            raise SystemExit('set NBA_SET_PASSWORD (stdin is not a terminal)')
        password = getpass.getpass('Customer password: ')
    if not password:
        raise SystemExit('password must not be empty')
    return password


def get_bcrypt_cost() -> int:
    raw = os.environ.get('NBA_SET_COST', str(DEFAULT_BCRYPT_COST))
    try:
        cost = int(raw)
    except ValueError as exc:
        raise SystemExit(f'NBA_SET_COST must be an integer, got {raw!r}') from exc
    if not 4 <= cost <= 31:
        raise SystemExit('NBA_SET_COST must be between 4 and 31')
    return cost


def check_competitor(jetson: Database, args: argparse.Namespace) -> None:
    """Validate competitor_id against the league's ingested competitors.

    A league that has not been ingested yet has no competitor rows, so it
    cannot be validated; warn and continue so a new league can be onboarded
    before its first fty run.
    """
    with jetson.engine.connect() as conn:
        rows = read_all(
            conn,
            """
            SELECT competitor_id, competitor_name
            FROM fty.league_competitor
            WHERE season = :season AND platform = :platform
              AND league_id = :league_id
            ORDER BY competitor_id
            """,
            {
                'season': args.season,
                'platform': args.platform,
                'league_id': args.league_id,
            },
        )
    if not rows:
        print(
            'warning: no fty.league_competitor rows for '
            f'{args.platform} {args.league_id} {args.season} — '
            'cannot validate competitor_id (new league?)'
        )
        return
    known = {row['competitor_id'] for row in rows}
    if args.competitor_id not in known:
        choices = ', '.join(f'{row["competitor_id"]} ({row["competitor_name"]})' for row in rows)
        raise SystemExit(
            f'competitor_id {args.competitor_id} is not in {args.platform} '
            f'{args.league_id} {args.season}; known: {choices}'
        )


def gather(cockroach: Database, jetson: Database, args: argparse.Namespace) -> dict:
    """Read current state from both databases without writing."""
    with jetson.engine.connect() as conn:
        cover = read_all(
            conn,
            """
            SELECT cl.customer_id
            FROM fty.customer_league cl
            JOIN fty.customer_platform cp
              ON cp.customer_id = cl.customer_id AND cp.platform = cl.platform
            WHERE cl.season = :season AND cl.platform = :platform
              AND cl.league_id = :league_id
            LIMIT 1
            """,
            {
                'season': args.season,
                'platform': args.platform,
                'league_id': args.league_id,
            },
        )

    with cockroach.engine.connect() as conn:
        customer = read_one(
            conn,
            """
            SELECT customer_id, name, slug
            FROM fty.customer
            WHERE lower(email) = lower(:email)
            """,
            {'email': args.email},
        )

    return {
        'league_has_credentials': bool(cover),
        'customer': dict(customer) if customer else None,
    }


def validate_credentials(
    args: argparse.Namespace, state: dict, swid: str | None, espn_s2: str | None
) -> bool:
    """Return True when a customer_platform row should be written to the Jetson."""
    provided = [value for value in (swid, espn_s2) if value]
    if provided and len(provided) != 2:
        raise SystemExit('set both ESPN_SWID and ESPN_S2, or neither')
    if provided:
        if args.platform != 'ESPN':
            raise SystemExit(f'credentials are only supported for ESPN, not {args.platform}')
        return True
    if state['league_has_credentials']:
        print(
            'note: league already has credentialed customer(s) on the Jetson — '
            'skipping fty.customer_platform'
        )
        return False
    raise SystemExit(
        f'no customer_platform credentials exist for {args.platform} '
        f'{args.league_id} {args.season} on the Jetson; set ESPN_SWID and ESPN_S2'
    )


def write_cockroach(
    db: Database,
    args: argparse.Namespace,
    password_hash: str,
    existing: dict | None,
    dry_run: bool,
) -> str:
    with db.engine.begin() as conn:
        customer = existing
        if customer is None:
            row = read_one(conn, 'SELECT fty.generate_customer_id() AS id', {})
            customer_id = row['id']
            if not dry_run:
                conn.execute(
                    sqlalchemy.text(
                        """
                        INSERT INTO fty.customer
                            (customer_id, name, slug, email, password_hash, created_at)
                        VALUES
                            (:customer_id, :name, :slug, :email, :password_hash, CURRENT_DATE)
                        """
                    ),
                    {
                        'customer_id': customer_id,
                        'name': args.name,
                        'slug': args.slug,
                        'email': args.email,
                        'password_hash': password_hash,
                    },
                )
            print(f'cockroach fty.customer: insert {customer_id}')
        else:
            customer_id = customer['customer_id']
            if not dry_run:
                conn.execute(
                    sqlalchemy.text(
                        """
                        UPDATE fty.customer
                        SET name = :name, slug = :slug, password_hash = :password_hash
                        WHERE customer_id = :customer_id
                        """
                    ),
                    {
                        'customer_id': customer_id,
                        'name': args.name,
                        'slug': args.slug,
                        'password_hash': password_hash,
                    },
                )
            print(f'cockroach fty.customer: update {customer_id} (password reset)')

        link_params = {
            'customer_id': customer_id,
            'season': args.season,
            'platform': args.platform,
            'league_id': args.league_id,
            'competitor_id': args.competitor_id,
        }
        link = read_one(
            conn,
            """
            SELECT competitor_id
            FROM fty.customer_league
            WHERE customer_id = :customer_id AND season = :season
              AND platform = :platform AND league_id = :league_id
            """,
            link_params,
        )
        if link is None:
            if not dry_run:
                conn.execute(
                    sqlalchemy.text(
                        """
                        INSERT INTO fty.customer_league
                            (customer_id, season, platform, league_id, competitor_id)
                        VALUES
                            (:customer_id, :season, :platform, :league_id, :competitor_id)
                        """
                    ),
                    link_params,
                )
            print(
                'cockroach fty.customer_league: insert '
                f'{args.platform} {args.league_id} {args.season} '
                f'competitor {args.competitor_id}'
            )
        elif link['competitor_id'] != args.competitor_id:
            if not dry_run:
                conn.execute(
                    sqlalchemy.text(
                        """
                        UPDATE fty.customer_league
                        SET competitor_id = :competitor_id
                        WHERE customer_id = :customer_id AND season = :season
                          AND platform = :platform AND league_id = :league_id
                        """
                    ),
                    link_params,
                )
            print(
                'cockroach fty.customer_league: update competitor_id '
                f'{link["competitor_id"]} -> {args.competitor_id}'
            )
        else:
            print('cockroach fty.customer_league: unchanged')

    return customer_id


def write_jetson(
    db: Database,
    args: argparse.Namespace,
    customer_id: str,
    write_credentials: bool,
    swid: str | None,
    espn_s2: str | None,
    dry_run: bool,
) -> None:
    with db.engine.begin() as conn:
        link_params = {
            'customer_id': customer_id,
            'season': args.season,
            'platform': args.platform,
            'league_id': args.league_id,
            'competitor_id': args.competitor_id,
        }
        link = read_one(
            conn,
            """
            SELECT competitor_id
            FROM fty.customer_league
            WHERE customer_id = :customer_id AND season = :season
              AND platform = :platform AND league_id = :league_id
            """,
            link_params,
        )
        if link is None:
            if not dry_run:
                conn.execute(
                    sqlalchemy.text(
                        """
                        INSERT INTO fty.customer_league
                            (customer_id, season, platform, league_id, competitor_id)
                        VALUES
                            (:customer_id, :season, :platform, :league_id, :competitor_id)
                        """
                    ),
                    link_params,
                )
            print(
                'jetson fty.customer_league: insert '
                f'{args.platform} {args.league_id} {args.season} '
                f'competitor {args.competitor_id}'
            )
        elif link['competitor_id'] != args.competitor_id:
            if not dry_run:
                conn.execute(
                    sqlalchemy.text(
                        """
                        UPDATE fty.customer_league
                        SET competitor_id = :competitor_id
                        WHERE customer_id = :customer_id AND season = :season
                          AND platform = :platform AND league_id = :league_id
                        """
                    ),
                    link_params,
                )
            print(
                'jetson fty.customer_league: update competitor_id '
                f'{link["competitor_id"]} -> {args.competitor_id}'
            )
        else:
            print('jetson fty.customer_league: unchanged')

        if not write_credentials:
            return

        platform_params = {'customer_id': customer_id, 'platform': args.platform}
        credentials = json.dumps({'swid': swid, 'espn_s2': espn_s2})
        existing = read_one(
            conn,
            """
            SELECT customer_id
            FROM fty.customer_platform
            WHERE customer_id = :customer_id AND platform = :platform
            """,
            platform_params,
        )
        if existing is None:
            if not dry_run:
                conn.execute(
                    sqlalchemy.text(
                        """
                        INSERT INTO fty.customer_platform
                            (customer_id, platform, credentials)
                        VALUES
                            (:customer_id, :platform, CAST(:credentials AS jsonb))
                        """
                    ),
                    {**platform_params, 'credentials': credentials},
                )
            print(f'jetson fty.customer_platform: insert {args.platform} credentials')
        else:
            if not dry_run:
                conn.execute(
                    sqlalchemy.text(
                        """
                        UPDATE fty.customer_platform
                        SET credentials = CAST(:credentials AS jsonb)
                        WHERE customer_id = :customer_id AND platform = :platform
                        """
                    ),
                    {**platform_params, 'credentials': credentials},
                )
            print(f'jetson fty.customer_platform: update {args.platform} credentials')


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument('--email', required=True)
    parser.add_argument('--name', required=True)
    parser.add_argument('--slug')
    parser.add_argument('--platform', default='ESPN')
    parser.add_argument('--league-id', type=int, required=True)
    parser.add_argument('--competitor-id', type=int, required=True)
    parser.add_argument('--season')
    parser.add_argument('--cockroach-section', default='cockroach-write')
    parser.add_argument('--jetson-section', default='jetson-write')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()

    args.platform = args.platform.upper()
    args.email = args.email.strip()
    args.name = args.name.strip()
    args.slug = args.slug or slugify(args.name)

    cockroach = Database(args.cockroach_section)
    jetson = Database(args.jetson_section)
    args.season = args.season or Context(jetson).cur_season

    print(
        f'customer: {args.email} / {args.name} ({args.slug}) '
        f'-> {args.platform} {args.league_id} {args.season} '
        f'competitor {args.competitor_id}'
    )
    if args.dry_run:
        print('dry run: no writes')

    check_competitor(jetson, args)
    state = gather(cockroach, jetson, args)

    swid = os.environ.get('ESPN_SWID')
    espn_s2 = os.environ.get('ESPN_S2')
    write_credentials = validate_credentials(args, state, swid, espn_s2)

    password = get_password()
    cost = get_bcrypt_cost()
    # R's bcrypt 1.2.1 (used by core::verify_password) rejects $2b$ hashes.
    password_hash = bcrypt.hashpw(
        password.encode('utf-8'), bcrypt.gensalt(rounds=cost, prefix=b'2a')
    ).decode('ascii')

    customer_id = write_cockroach(cockroach, args, password_hash, state['customer'], args.dry_run)
    write_jetson(jetson, args, customer_id, write_credentials, swid, espn_s2, args.dry_run)

    if args.dry_run:
        print('dry run complete — nothing written')
        return
    print(f'onboarded {args.email} as {customer_id}')
    print(
        'next: the next fty ingestion run connects the league; run '
        'scripts/publish_registry.py on the NUC if the league is new, and '
        'deploy with PROVISION=1 only if it needs a new Space'
    )


if __name__ == '__main__':
    main()
