# Operating the Social OSINT Query Console

## Select the installation type

Set `OSINT_ACCESS_MODE` explicitly. The application refuses any value except
`standalone` and `usermgr`. The desktop launcher can read the setting from a
private project `.env`. When supplying the mode through a service environment,
supply the remaining configuration there too. Keep server deployments free of
desktop dotenv files. Never expose the Flask development server.

* **standalone** gives anyone at the local console all research and maintenance
  functions. It requires a loopback connection and a local Host, rejects proxy
  identity headers, and uses the existing data tree. No manager or client is
  needed. Do not put a proxy, tunnel or port forward in front of this mode.
* **usermgr** requires the session-aware Python client and an authorizing proxy.
  Only the protected Linux deployment uses the separate archive worker.
  There is no local password, account store, emergency login or automatic fallback.

## Permissions

| Capability | OSINT User | OSINT Admin | Host operator |
|---|---|---|---|
| Directory, resources, checklist, signed-in account and sign-out links | Yes | Yes | Requires an app grant |
| Bluesky, X and YouTube APIs, public archive lookups, Google Ads link builder, webpage inspector | Yes | Yes | Requires an app grant |
| Social Media Archive planning and capture with an individually authorized profile | Own workspace | Own workspace | Provisions profiles offline |
| Job history, evidence, uploads, WACZ downloads, CSV, JSONL, raw data and URL worklists | Own workspace | Own workspace | Handles offline recovery |
| Meta, TikTok, BigQuery, LinkedIn, third-party enrichment and optional Instaloader | No | Subject to existing controls | Supplies authorized service settings |
| Module reload and authenticated health report | No | Yes | Deploys reviewed code |
| Other users' work or profiles through the application | No | No | No web override |
| Provider secrets, image selection, integration enablement, account linking, backups and system maintenance | No | No | Local operational access only |
| Launch the desktop file manager or use the Bearer API through protected ingress | No | No | No protected exception |

Manager status, another application's grants and network membership give no
OSINT permissions. An operator with host privileges is necessarily trusted with
data on disk. The application does not isolate malicious plugins from the host.
Only install reviewed plugins. New modules require an explicit ordinary-user
allowlist decision in `access.py`. Keep the `META`, `render_fields(form)`,
`run(form)` and `export_rows(form)` contract and source classification.
Route persistent reads and writes through `workspaces.private_path` at use time.
Do not retain per-user values in module globals, log requests or cache results in
the browser. Apply `workspaces.checkpoint()` before side effects and at bounded
intervals during extended work. Existing provider approval, quota, browser
login and disabled-integration restrictions still apply. Keep private third-party
services that expose account-wide data restricted to their authorized operators.

## Install and register

Use the [reviewed UserMgr revision](https://github.com/SaveOregonSchools/UserMgr/tree/cbc8611bf9e0911981c79c6ad03a67b6a79b6af2).
Follow its [integration guide](https://github.com/SaveOregonSchools/UserMgr/blob/cbc8611bf9e0911981c79c6ad03a67b6a79b6af2/docs/integration.md)
and [security guidance](https://github.com/SaveOregonSchools/UserMgr/blob/cbc8611bf9e0911981c79c6ad03a67b6a79b6af2/docs/security.md).
Build a wheel from a disposable clean checkout of that SHA. Install the client
in the protected app environment. The manager server dependencies belong to
the separate manager installation and integration tests.

```sh
python -m pip install -r requirements.txt gunicorn==27.0.1
python -m pip install /private/wheels/usermgr_client-1.0.0-py3-none-any.whl
python -c "from usermgr_client import Revalidator, trusted_session"
```

1. Configure a dedicated HTTPS origin and path on the same hostname as UserMgr.
   Append the path and port to the manager's existing port map. Limit network
   access separately to the manager and OSINT endpoints. Protect the entire
   path, including assets and all downloads. Never forward the SSO cookie or
   Authorization to Gunicorn. For navigation without a session, redirect to
   the manager's `/usermgr/launch/osint`. Return denials directly for writes,
   API calls and downloads. Never retry a denied POST.
2. In UserMgr, generate an independent recheck key with `python -m usermgr
   recheck-key osint /private/keys/osint-recheck`. Merge only the digest entry
   into `USERMGR_RECHECK_HASHES`. Preserve all other entries. Supply the key
   privately to both OSINT services. Generate two additional, independent
   random keys with `secrets.token_urlsafe(32)` for the proxy hop and UI signing.
   Use owner-only files, absolute paths and separate copies for the services.
   Keep the proxy header include readable only by the proxy configuration owner.
3. Set the following service variables. Use a private Unix socket with a restricted
   proxy group. Run Gunicorn without a TCP listener or control socket. Start
   exactly one `python -m osint_worker` service with access to the reviewed
   Browsertrix image. Restrict Docker access to the worker. Install the browser
   runtime separately from private research. Keep service code read-only.
4. In the registry, invite app ID `osint` with path `/osint/`. From a private
   terminal run `python -m register_osint --origin https://manager.example.test`
   using the real manager origin and enter the one-time token at the hidden
   prompt. Check the pending name, path and proxy, then approve. Assign only
   verified grants. My Apps uses this registration. UserMgr performs sign-in,
   the separate authenticator challenge when required, and sign-out.

| Setting | Required value |
|---|---|
| OSINT_ACCESS_MODE | usermgr |
| USERMGR_ORIGIN | Canonical manager HTTPS origin |
| OSINT_ORIGIN | Canonical browser origin for this app, including its nondefault port |
| OSINT_WORKSPACE_ROOT | Absolute private store outside the standalone tree |
| OSINT_RECHECK_KEY_FILE | App recheck credential |
| OSINT_PROXY_KEY_FILE | Web service only, fixed secret also set by the proxy |
| OSINT_SIGNING_KEY_FILE | Web service only, independent Flask signing key |

The proxy strips `/osint`, forwards the original URI and browser cookie only
to UserMgr's internal `/internal/check/osint`, then builds a new request.
Supply the exact Host, X-Forwarded-Host, X-Forwarded-Proto (https),
X-Forwarded-Prefix (/osint), X-OSINT-Proxy and the four verified X-UserMgr
headers Id, App, Role and Session. Preserve the actual Origin on writes.
Allowlist only `osint_session` in both directions. The UI cookie is signed,
Secure, HttpOnly, host-only, SameSite=Lax and scoped to `/osint/`. Forms
require a CSRF value bound to the current login and role. A protected origin
mismatch, invalid hop, direct TCP request or failed UserMgr check is denied.

## Storage, provisioning and operations

For a **new empty store**, prepare a private service-owned directory under
an operator-owned state directory, then as the service account run the
following once. An existing installation needs an offline ownership review
before users can enter. Never initialize over existing research.

```sh
umask 077
python -m workspaces initialize "$OSINT_WORKSPACE_ROOT"
python -m workspaces audit "$OSINT_WORKSPACE_ROOT"
```

Keep the state parent root-owned and traversable by the app group. Precreate
a permanent regular `maintenance.lock` readable by that group and an
owner-only service-writable `worker.heartbeat` beside the workspace root.
The absence of the lock prevents work. An operator can place a `paused`
marker in that parent to block new requests and claims, then take an exclusive
flock on the permanent lock. Wait for all shared holders, browsers, crawlers
and writes to finish. Stop the worker and web service with its activation socket.
Never force a live capture to stop for a backup. Restore only previously active
units and remove only the operator's own pause. Include any manual profile
maintenance in the same locking protocol.

The first authorized workspace page serializes enrollment using SQLite
BEGIN IMMEDIATE. The UUID directory, random marker, registry and enrollment
history must agree. A conflicting directory, missing marker or lost mapping
stops access. Do not delete or regenerate those files to repair a failure.
Reconcile from an offline, consistent copy. Losing every copy of both data
and registry cannot be distinguished from a new installation. Back them up
as one set. Regranting the same UUID restores its data. A reused name with a
new UUID starts empty. No global or Admin workspace switch exists.

Application assets, browser binaries, provider configuration and plugin
definitions are installation-wide. All protected query databases, browser
state, queue files, captures, extracted content and exports belong to the
verified UUID. Uploads use request-local spooled files. LinkedIn runs headless
in protected mode with an individually prepared profile. Browsertrix accepts
only the configured release and a simple name within the owner's profiles
directory. Never install a shared authenticated profile in a user's workspace.
WACZs can themselves contain credentials or personal information.

The worker records the original non-secret UserMgr session reference and role
separately from payloads. It revalidates before executing a claim, at progress
and retry boundaries, while Docker runs and before publishing results. It never
borrows a later login. Logout, idle expiry, grant changes and failed rechecks
stop delivery and fail affected jobs for manual review. Already completed
actions cannot be undone. In-flight external requests can finish before a
checkpoint. Partial files stay private. Never treat a truncated download as
complete. A stale running job is marked failed rather than replayed. Queued
jobs survive restarts with their existing binding and retry timing.

## Legacy API and data

The optional local Bearer API accepts non-browser calls only in standalone
mode and limits reads to automation submissions. An empty token disables it.
Treat this credential as sensitive access to the standalone operator's
authorized profile. Keep it off shared hosts. Protected mode denies the entire
API even when a legacy token is present. No independent machine-account
protocol is provided. Inventory existing external integrations before cutover.

Before a migration, freeze writers and keep a verified cold copy including
SQLite sidecars, profiles, evidence, manifests, raw files, config, keys and
the old release. Reconcile database references and hashes. Link only separately
verified UUIDs with explicit approval. Keep unknown or mixed ownership offline.
Validate the new copy before any grants. Preserve post-cutover changes and
restore the matching app, service, proxy and backup configuration together
during rollback. Keep historical profiles and legacy ingress sealed.

## Verification

Run `python -m pytest` for the independent suite. With Python 3.14 and a
clean UserMgr checkout at the SHA above, use a disposable environment:

```sh
python -m pip install -r requirements-dev.txt -r "$USERMGR_SOURCE/requirements.txt"
PYTHONPATH="$USERMGR_SOURCE" python -m pytest -v tests/usermgr_integration.py
```

The separate CI job explicitly collects this file on every push and pull
request and fails on missing or skipped cases. It uses real temporary
SQLCipher stores, scoped cookies, password and authenticator flows and the
client's registration and revalidation code. The transport and proxy peer
are simulated. Independently validate the installed proxy and socket,
anonymous and unassigned denials, active grant revocation, disabled accounts,
isolation, backups and recovery before enabling production access.
