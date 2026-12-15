# Aigle API

## Development

### Prerequisites

- Python 3.12.3
- Docker (for PostGIS and Redis)

### Set-up

1. Create a virtual environment and activate it

```bash
python3 -m venv venv
source venv/bin/activate
```

2. Install dependencies

```bash
pip3 install -r requirements.txt
```

3. Create `.env` file and replace values

```bash
cp .env.template .env
```

The `.env` file uses plain `KEY=value` format (no `export` prefix). It is read directly by Docker Compose and loaded into your shell with `set -a && source .env && set +a`.

4. Run local server

```bash
source venv/bin/activate
set -a && source .env && set +a
make start
```

### Local database with seed data

Instead of connecting to preprod, you can run a fully local PostGIS with seed data.

**Quick start** (pre-generated seed from S3):

```bash
# 1. Download the seed file
mkdir -p scripts
# Replace <S3_URL> with the actual seed file URL
curl -o scripts/seed_data.sql <S3_URL>

# 2. Start DB, run migrations, load seed (all-in-one)
make local-setup

# 3. Start the server
make server
```

**Generate your own seed** (requires prod/preprod DB access):

```bash
python scripts/extract_dev_data.py \
    --host <DB_HOST> --port <DB_PORT> --dbname <DB_NAME> --user <DB_USER>
# Follow interactive prompts to select regions, departments, communes
# Output: scripts/seed_data.sql

make load-seed
```

**Reset local DB** (start fresh):

```bash
docker compose down -v
make local-setup
```

**Dev users** (password for all: `aigle-dev`):

| Email | Role | Group | Rights |
|-------|------|-------|--------|
| `super-admin@aigle-dev.local` | SUPER_ADMIN | — | — |
| `admin@aigle-dev.local` | ADMIN | — | — |
| `regular@aigle-dev.local` | REGULAR | — | — |
| `ddtm-rw@aigle-dev.local` | REGULAR | DDTM (department) | read/write/annotate |
| `ddtm-ro@aigle-dev.local` | REGULAR | DDTM (department) | read only |
| `ddtm-admin@aigle-dev.local` | ADMIN | DDTM (department) | read/write/annotate |
| `collectivity-rw@aigle-dev.local` | REGULAR | Collectivity (commune) | read/write/annotate |
| `collectivity-ro@aigle-dev.local` | REGULAR | Collectivity (commune) | read only |
| `collectivity-admin@aigle-dev.local` | ADMIN | Collectivity (commune) | read/write/annotate |

### Authentication

Authentication is managed with [djoser](https://djoser.readthedocs.io/en/latest/getting_started.html).

```bash
python manage.py create_super_admin --email myemail@email.com --password mypassword
```

During development, Django provides a browsable API at http://127.0.0.1:8000/. Use an extension like [Requestly](https://chromewebstore.google.com/detail/requestly-intercept-modif/mdnleldcmiljblolnjhpnblkcekpdkpa) to add the JWT token to the header for protected routes.

### ProConnect

Any existing, active AIGLE account can log in with [ProConnect](https://partenaires.proconnect.gouv.fr/docs/fournisseur-service) (OpenID Connect), matched by its email (case ignored; two accounts differing only by case match none). No account is ever created by a ProConnect login. Who **must** use it, once ProConnect is configured:
- the super admins, always. A super admin is an account with the `SUPER_ADMIN` role **and** an email listed in `PROCONNECT_SUPER_ADMIN_EMAILS`: ProConnect needs both, and either one alone locks the account out. The list lives in the server environment, not in the repository, which is public;
- every user, when a super admin turns it on in **Administration > Utilisateurs > Connexion ProConnect** (a modal on `/admin/users`, `PUT /api/proconnect-settings/ {requiredForAllUsers}`, logged in the user action log). Turning it off gives the password back to everyone but the super admins.

For an account that must use ProConnect:
- the password is refused (`POST /auth/jwt/create/`): with the same `INVALID_CREDENTIALS` as a wrong password while only the super admins are concerned, with `PROCONNECT_REQUIRED` for everyone (without checking the password) when it is required of all;
- tokens not issued by ProConnect are refused (`401 proconnect_required`, access and refresh): the sessions opened with a password end on their next request;
- when it is required of all, the password reset routes answer `400 PROCONNECT_REQUIRED` and send nothing.

A soft-deleted account (`deleted`), or a `DEACTIVATED` one, can neither log in nor refresh, by password or ProConnect, and its tokens are refused (`SIMPLE_JWT["USER_AUTHENTICATION_RULE"]`).

Flow: the login form loads `GET /auth/proconnect/` (`{enabled, requiredForAllUsers}`, nothing about the accounts) and shows the ProConnect button, alone or above the password form. The button calls `GET /auth/proconnect/authorize/` for the ProConnect URL and a signed `flow` (state, nonce and PKCE `code_verifier`, valid 10 minutes) kept in the tab's sessionStorage. ProConnect sends the browser back to the front (`/login/proconnect/callback`), which posts `code`, `state`, `iss` and `flow` to `POST /auth/proconnect/login/`. The API checks the state and the `iss` (RFC 9207), exchanges the code with the PKCE verifier, verifies the ID token (signature from the JWKS, RS256/ES256 only, issuer, audience, `azp`, nonce) and the userinfo (`sub`, and `iss`/`aud` when signed), then returns `access`/`refresh` tokens marked `login_method: proconnect` (kept across refreshes) and a `logoutUrl`. A refused account (`PROCONNECT_NO_ACCOUNT`, `PROCONNECT_NOT_ALLOWED`, `ACCOUNT_INACTIVE`, `ACCOUNT_DEACTIVATED`) also gets a `logoutUrl`, so that the user can switch ProConnect accounts. A logout from the menu goes through that URL to end the ProConnect session too.

Throttling: `THROTTLE_PROCONNECT` (status + authorize, default `120/min`) and `THROTTLE_PROCONNECT_LOGIN` (default `60/min`), per IP, wider than the password's `login` scope since every agent behind one IP goes through them.

Break-glass (no super admin can log in, ProConnect down): `python manage.py proconnect_for_all_users off` on the API server gives the password back to everyone but the super admins (`on`, or no argument for the current state). To give it back to the super admins too, empty `PROCONNECT_CLIENT_ID` in `.env` and restart the API.

| Variable | Value |
|---|---|
| `PROCONNECT_ISSUER` | `https://auth.agentconnect.gouv.fr/api/v2` (production) or `https://fca.integ01.dev-agentconnect.fr/api/v2` (integration) |
| `PROCONNECT_CLIENT_ID`, `PROCONNECT_CLIENT_SECRET` | Credentials of the ProConnect service provider |
| `PROCONNECT_REDIRECT_URI` | `https://<app domain>/login/proconnect/callback` |
| `PROCONNECT_POST_LOGOUT_REDIRECT_URI` | `https://<app domain>/login` |
| `PROCONNECT_SUPER_ADMIN_EMAILS` | The super admins, comma-separated (case is ignored) |
| `PROCONNECT_ALLOW_INTEGRATION` | `false` by default, see below |

Until all six variables above `PROCONNECT_ALLOW_INTEGRATION` are set, ProConnect is off and nothing changes: everyone keeps the password, whatever the admin setting, `/auth/proconnect/authorize/` answers 503 and the setting cannot be turned on. So the code can be deployed before the credentials exist; setting the variables (and restarting the API) is what makes ProConnect mandatory for the super admins, and ends their password sessions at once.

Adding a super admin: give the account the `SUPER_ADMIN` role, add its email to `PROCONNECT_SUPER_ADMIN_EMAILS`, restart the API. Removing one: the reverse; a listed email or a `SUPER_ADMIN` role left behind alone locks the account out.

Declaring the service at ProConnect:
- integration: create the app on the [partner portal](https://partenaires.proconnect.gouv.fr/apps), credentials are immediate. Production: a [DataPass](https://datapass.api.gouv.fr/agent-connect-fs), then the [creation form](https://www.demarches-simplifiees.fr/commencer/demande-creation-fs-fca).
- declare both URLs exactly as set above (the trailing slash matters), for each environment (preprod and production app domains).
- leave the ID token and userinfo signing algorithm on RS256 (ES256 also works; HS256 is refused).
- scopes used: `openid email`. PKCE (S256) is sent whenever the discovery document announces it, which ProConnect does.

The integration platform lets anyone create an account with any email address (ProConnect Identité sandbox): pointed at a database with real super admin accounts, it would let anyone log in as them. The API therefore refuses an integration issuer when `ENVIRONMENT` is `preprod` or `production` (ProConnect then stays off), unless `PROCONNECT_ALLOW_INTEGRATION=true` is set on purpose (a database without real accounts). Preprod with real accounts should use the production platform, with the preprod URLs declared on the production service provider.

### Commands

```bash
# import all collectivites
python manage.py import_georegion
python manage.py import_geodepartment
python manage.py import_geocommune

# import hérault
python manage.py import_georegion --insee-codes 76
python manage.py import_geodepartment --department-code 34
python manage.py import_geocommune

# insert tiles: for montpellier and its surroundings
python manage.py create_tile --x-min 265750 --x-max 268364 --y-min 190647 --y-max 192325

# import parcels
python manage.py import_parcels
```

### Testing

Tests run against a separate PostgreSQL database (`aigle-test`) on the same server as the main app.

**Local setup:**

1. Set `SQL_DATABASE_TEST=aigle-test` in your `.env` file (falls back to main `SQL_*` connection vars)
2. Run tests:

```bash
make test            # run all tests
make test-coverage   # with coverage report
```

**CI:** Tests run automatically on PRs and pushes to `develop`/`main` via GitHub Actions using a PostGIS service container.

### Emails

To send emails locally, you'll need to install local certificates, [here is how to do it in MacOS](https://korben.info/ssl-sslcertverificationerror-ssl-certificate_verify_failed-certificate-verify-failed-unable-to-get-local-issuer-certificate-_ssl-c1129.html)

## Deploy (Docker)

For full Docker deployment (not needed for local dev):

1. Create `.env.compose` from template (used by the `app` container):

```bash
cp .env.compose.template .env.compose
```

2. Build and run:

```bash
docker build -f Dockerfile -t aigle_api_app_container .
docker compose up --force-recreate -d db app
```

## Useful SQL queries

<details>
<summary>Custom zones — link detections to custom zones</summary>

```sql
insert
    into
    core_detectionobject_geo_custom_zones(
        detectionobject_id,
        geocustomzone_id
    )
select
    distinct
    dobj.id as detectionobject_id,
    {custom_zone_id} as geocustomzone_id
from
    core_detectionobject dobj
join core_detection detec on
    detec.detection_object_id = dobj.id
where
    ST_Within(
        detec.geometry,
        (
        select
            geozone.geometry
        from
            core_geozone geozone
        where
            id = {custom_zone_id}
        )
    )
on conflict do nothing;
```

</details>

<details>
<summary>Remove detections from specific batch</summary>

```sql
delete from core_detection where batch_id = 'sia_2021';

delete
from
    core_detectiondata
where id in (
    select
        core_detectiondata.id
    from
        core_detectiondata
    left join core_detection on
        core_detectiondata.id = core_detection.detection_data_id
    where
        core_detection.detection_data_id is null
);

delete from core_detectionobject_geo_custom_zones where detectionobject_id in (
    select
        obj.id
    from
        core_detectionobject as obj
    left join core_detection as det on
        obj.id = det.detection_object_id
    where
        det.detection_object_id is null
);

delete
from
    core_detectionobject
where id in (
    select
        obj.id
    from
        core_detectionobject as obj
    left join core_detection as det on
        obj.id = det.detection_object_id
    where
        det.detection_object_id is null
);
```

</details>

<details>
<summary>Extract x and y from geozone (for create_tile command)</summary>

```sql
WITH bbox AS (
    SELECT
        ST_XMin(ST_Envelope(geometry)) AS min_lon,
        ST_YMin(ST_Envelope(geometry)) AS min_lat,
        ST_XMax(ST_Envelope(geometry)) AS max_lon,
        ST_YMax(ST_Envelope(geometry)) AS max_lat
    FROM core_geozone WHERE uuid = {geozone_uuid}
)
SELECT
    FLOOR((min_lon + 180) / 360 * POW(2, 19)) AS min_x_tile,
    FLOOR((1 - LN(TAN(RADIANS(max_lat)) + 1 / COS(RADIANS(max_lat))) / PI()) / 2 * POW(2, 19)) AS min_y_tile,
    FLOOR((max_lon + 180) / 360 * POW(2, 19)) AS max_x_tile,
    FLOOR((1 - LN(TAN(RADIANS(min_lat)) + 1 / COS(RADIANS(min_lat))) / PI()) / 2 * POW(2, 19)) AS max_y_tile
FROM bbox;
```

</details>
