# Fareflare operations

This runbook covers self-hosted deployments and release maintenance. Keep actual
account IDs, backend settings, secrets, tested image digests, and rollback records
in private operator storage. Published verification records describe checks that
were performed; they are not a substitute for testing your deployment.

## Configure your installation

Use Python 3.12, Node.js 24, Docker with ARM64 build support, AWS CLI v2, and
Terraform 1.10 or newer. Authenticate to the intended AWS account and provision a
private, encrypted, versioned S3 bucket for Terraform state.

```bash
umask 077
mkdir -p .fareflare
cp infra/backend.hcl.example .fareflare/backend.hcl
cp infra/terraform.tfvars.example infra/production.auto.tfvars
```

Edit the copied files. Set your state bucket, a unique state key, region,
`expected_account_id`, and a resource name such as `fareflare-production`.
The AWS provider rejects a different authenticated account. Never share state
between installations. Backend files and variable files stay out of Git.

```bash
terraform -chdir=infra init -backend-config=../.fareflare/backend.hcl
terraform -chdir=infra plan -out=../.fareflare/fareflare.tfplan
terraform -chdir=infra apply ../.fareflare/fareflare.tfplan
```

Review the saved plan before applying. On the **first** deployment, empty image
URIs create storage and ECR repositories without running application code.
Afterward, always preserve both deployed image URIs in your recorded inputs.
Empty image values on an existing deployment request removal, which lifecycle
protection rejects. Keep scheduling and delivery disabled until validation passes.

## Release API and worker images

Run backend and browser checks, then build both images. The API image packages
`web/dist`, so build the dashboard first. Build `Dockerfile.browser` once as the
Chromium base; reuse a verified immutable base digest for subsequent worker releases.

```bash
make check
npm --prefix web ci
npm --prefix web run format:check
npm --prefix web run test:types
(umask 022 && npm --prefix web run build)
npm --prefix web test

docker buildx build --platform linux/arm64 --provenance=false --sbom=false --load \
  -f Dockerfile.browser -t fareflare-browser-base .
docker buildx build --platform linux/arm64 --provenance=false --sbom=false --load \
  -f Dockerfile.api -t "$FAREFLARE_API_REPOSITORY:$FAREFLARE_RELEASE" .
docker buildx build --platform linux/arm64 --provenance=false --sbom=false --load \
  --build-arg BROWSER_BASE=fareflare-browser-base \
  -f Dockerfile.worker -t "$FAREFLARE_WORKER_REPOSITORY:$FAREFLARE_RELEASE" .
.venv/bin/python scripts/release/verify_api.py "$FAREFLARE_API_REPOSITORY:$FAREFLARE_RELEASE"
```

Docker preserves the modes of the files in `web/dist`. The build sets the file
creation mask for the public site alone so Lambda can read it. The API check
starts the image as an unprivileged user and must end with `FAILURES: none`.

Set `FAREFLARE_API_REPOSITORY`, `FAREFLARE_WORKER_REPOSITORY`, and
`FAREFLARE_RELEASE` to your ECR repository URLs and a new release tag. Authenticate
Docker to that registry, push both images, and retrieve their ECR image digests.
Set `api_image_uri` and `image_uri` to `REPOSITORY@sha256:DIGEST`. Record the source
revision, browser base, new digests, and previous digests privately. The hosted service
runs these steps with the scripts in `scripts/release/` (each says at its top what it
does), in the order of `.claude/skills/release/SKILL.md`.

Each repository keeps its newest 10 images (`images_kept`) and deletes older ones
within a day, so a rollback can return to any of the last ten releases. Images
share almost all their layers: what a repository stores is far less than the sum of
its image sizes. Lambda needs the image it runs to stay in the repository, and it
does, because a release deploys the image it has just pushed. If you push images
without deploying them, do not push more than `images_kept` in a row.

With the CDN on, upload the website's files to S3 before the new API image goes live,
so every script a new page names is already there (see [CDN](#cdn-cloudfront)):

```bash
docker push "$FAREFLARE_API_REPOSITORY:$FAREFLARE_RELEASE"
docker push "$FAREFLARE_WORKER_REPOSITORY:$FAREFLARE_RELEASE"
python -m fareflare.publish_web --bucket "$(terraform -chdir=infra output -raw web_bucket)" \
  --distribution "$(terraform -chdir=infra output -raw cdn_distribution_id)"
terraform -chdir=infra plan -out=../.fareflare/fareflare.tfplan
terraform -chdir=infra apply ../.fareflare/fareflare.tfplan
```

Validate health, account registration, tenant isolation, API key revocation, and
OAuth/MCP before announcing the release. `product_delivery_enabled=true` activates the
customer inbox, Telegram, and verified webhook delivery paths. Measure collection
time and resource use before choosing `worker_max_targets`,
`worker_schedule_minutes`, and `schedule_enabled=true`. The default batch is one
target and the default dispatch interval is one minute, which the shortest check
interval needs. Dispatch frequency is not a guarantee of price freshness.

### A release that changes how links are read

When a release changes how a link is read into a flight's identity (the CHANGELOG
says so), stored flights have to move to their new identity at the moment the new
code starts. Until they do, every check of a moved flight fails as a changed
itinerary. `python -m fareflare.reidentify` does the move; it only plans unless
asked to write.

```bash
TABLE=gfpt-next-production
ADMIN=admin@fareflare.dev
SHA=$(git rev-parse --short HEAD)
# 1. A backup to fall back on.
aws dynamodb create-backup --table-name "$TABLE" --backup-name "$TABLE-before-reidentify"
# 2. Stop price checks, recording who and why.
python -m fareflare.admin_cli --table "$TABLE" pause-checks --as "$ADMIN" --reason "Release: reidentify"
# 3. Deploy as above, then see the plan: every move, merge and stopped flight, nothing written.
python -m fareflare.reidentify --table "$TABLE"
# 4. Write it. What each write replaces is saved first (see below for where).
python -m fareflare.reidentify --table "$TABLE" --apply "$SHA"
# 5. Repeat the plan until the migration is done.
python -m fareflare.reidentify --table "$TABLE"
# 6. Start price checks again.
python -m fareflare.admin_cli --table "$TABLE" resume-checks --as "$ADMIN" --reason "Release: reidentify done"
```

#### When the migration is done

The migration is **done** when the plan (`python -m fareflare.reidentify --table
"$TABLE"`, which writes nothing) exits with status 0: nothing is left to write. Its
status otherwise:

| Status | Meaning |
|---|---|
| 0 | Done. Every flight is unchanged, or finished as stopped or left in place (below). |
| 3 | Writes are pending: run step 4 (again). |
| 1 | A problem needs a look: a flight is busy (a check holds it, or a watcher still has an alert to receive), too large for one transaction, changed underneath the run, failed, or has a watcher that cannot be read. A later run moves a busy flight. |
| 2 | It could not start: checks are not paused, or the saved file is not usable. |

A stored link the new rules refuse cannot be checked, and retrying cannot change
that. A collected one is stopped as `unsupported_itinerary`, exactly as the collector
stops a flight it cannot read, and its watchers who asked for notices are told. An
idle or departed one is left where it is and reported. All of these are finished
states. A flight stopped because its stored link was refused, by this command or by
the collector, is checked again once a later release reads that link; one stopped
for another reason (more results than the browser reads, say) is left for Retry
collection.

#### The saved file

`--apply SHA` saves every document it will change, before writing any, to
`.fareflare/release-SHA/reidentify/apply-<UTC time>.jsonl`: a file only you can read
(mode 0600) in a directory only you can open (0700), both created by the tool and
never overwritten. To undo the run, keep checks paused and pass that file to
`--restore`. It undoes each flight whose documents still hold what the run wrote,
removes what the run created and moves collection reservations back on the record
as it is now. A document someone changed since (a new watcher, an edited alert rule)
is never reverted: its flight is listed with the document and left alone, with
status 1. A restore can be run again at any time; what is already back is done.

A request to create a flight retried with its old idempotency key after the move is
recognized only when the flight's alert rule has not changed since; the run lists
the records it could not rebuild.

## CDN (CloudFront)

With `cdn_enabled=true` and an `edge_secret` of at least 32 random characters in the
tfvars, the domain points at a CloudFront distribution (`infra/cdn.tf`) with two
origins:

- **Website files** (scripts, styles, fonts, icons, everything under `/assets/` and
  `/media/`) come from a private S3 bucket that only this distribution can read
  (`web_bucket` output). They are cached at the edge by path alone: cookies, headers
  and query strings never make a new cache entry, so the cache cannot be bypassed. The
  edge adds `nosniff`, HSTS, `X-Frame-Options` and a script-free CSP to them.
- **Pages and everything dynamic** (`/v1`, `/auth`, `/oauth`, `/mcp`, `/telegram`) go
  to the application through the API Gateway custom domain with the viewer's `Host`
  header, uncached. Pages carry a fresh CSP nonce each time, so they cannot be cached.

Throttled or failed answers are never cached.

Files used to come from the application too. A cache miss is common on a quiet site
(each edge location misses once per file and drops files nobody asks for), and a miss
then meant a Lambda invocation that might start cold: a second or more for a font or
script. From S3 a miss costs tens of milliseconds.

`python -m fareflare.publish_web` uploads `web/dist` with the same allowlist, content
types and `Cache-Control` the application uses (`fareflare/static_files.py`). It skips
unchanged files, never deletes (a visitor with the previous release open keeps loading
its scripts), and invalidates changed `/assets/` files in CloudFront when given
`--distribution`. `--dry-run` lists what it would upload.

**Cold starts.** The API keeps one instance ready: EventBridge invokes it every five
minutes with `{"fareflare": "warm-up"}`, which the handler answers without touching
the application (about $0 a month). The application is built during Lambda's init
phase, so an instance AWS starts ahead of demand is ready before its first visitor,
and the function has 2048 MB (twice the CPU of 1024 MB) because starting is CPU-bound.

**`www`.** `www.<domain>` answers with a 301 to the domain, path and query kept, from
a CloudFront Function on its own small distribution and certificate (`infra/www.tf`,
`redirect_www`).

Without it, every file is a Lambda invocation under API Gateway's account-wide throttle:
one landing-page visit made about 190 requests and drew 429 and 503 answers.

CloudFront adds `X-Fareflare-Edge: <edge_secret>` to every request it forwards. Only a
request with that header may name the visitor (`CloudFront-Viewer-Address`) for the
per-address sign-in and sign-up limits; anything else is limited by API Gateway's own
source address.

Fingerprinted files change name with each build. Files under `/assets/` keep their
names and are cached for an hour; `publish_web --distribution` invalidates the ones that
changed. To do it by hand:

```bash
aws cloudfront create-invalidation --distribution-id "$(terraform -chdir=infra output -raw cdn_distribution_id)" --paths '/assets/*'
```

## Account email (Amazon SES)

Password resets and address confirmation are sent through Amazon SES from the
public domain. Set `email_enabled=true` with `domain_name` and `hosted_zone_id`;
Terraform then creates the SES domain identity, its three DKIM records, a
`mail.<domain>` MAIL FROM subdomain (MX and SPF records), the API's `ses:SendEmail`
permission, and `FAREFLARE_EMAIL=ses` with `FAREFLARE_EMAIL_FROM`. `email_from`
overrides the default `"<product_name> <no-reply@<domain>>"`.

A new SES account starts in the sandbox, where it can send only to verified
addresses. Request production access in the SES console (Account dashboard >
Request production access) before relying on resets. Until then, and whenever SES
rejects a message, the failure is logged and the person sees the same answer as
for any address, so nothing about accounts is revealed. A DMARC record for the
domain is not created; add one if the domain has none.

SES reputation belongs to the whole AWS account, including other domains that send
from it, so the application keeps its own email within budgets: 60 an hour and 300 a
day for each kind (confirmations, resets, security notices), and five address
changes or confirmation resends per account per day. When a budget runs out the
message is skipped and `Account email budget reached` is logged; the
`<name>-email-budget-reached` alarm counts those lines. The `<name>-ses-bounce-rate`
(above 3%) and `<name>-ses-complaint-rate` (above 0.05%) alarms watch the account's
SES reputation; AWS reviews an account at 5% and 0.1%. The gateway also gives every
email-sending and credential-checking route its own slower limit (`sensitive_routes`
in `infra/api.tf`).

### Alarm notifications

Every alarm publishes to the `<name>-alarms` SNS topic. Set `alarm_email` in the
production tfvars to receive them by email; AWS sends one confirmation message that
must be accepted before notifications arrive. Without it, alarms still change state
in CloudWatch but nobody is told. `<name>-stopped` goes off when the scheduled worker
has not run at all for 15 of its runs, 15 minutes by default. The collection-failure alarm is not routed there:
Google's own error pages make some failures routine.

## Admin access

The admin role can only be granted or removed from the command line, with access to the
database: AWS credentials for the DynamoDB table of a deployed service, or the SQLite
file of a local one. Nothing in the panel can make an admin.

```bash
# First admin. Prints when the temporary password stops working (30 minutes by default).
PYTHONPATH=src .venv/bin/python -m fareflare.admin_cli --table <name> \
  bootstrap admin@<domain> --temporary-password '<temporary>'
PYTHONPATH=src .venv/bin/python -m fareflare.admin_cli --table <name> grant person@example.com
PYTHONPATH=src .venv/bin/python -m fareflare.admin_cli --table <name> revoke person@example.com
PYTHONPATH=src .venv/bin/python -m fareflare.admin_cli --table <name> list
# Locked out: a new temporary password; every browser is signed out.
PYTHONPATH=src .venv/bin/python -m fareflare.admin_cli --table <name> reset-password admin@<domain>
```

Omit `--temporary-password` to have a random one printed. Run `bootstrap` just before
signing in: until the temporary password is replaced, anyone who has it can choose the
account's real password. `bootstrap` refuses an address another account already uses;
`--reclaim` takes it over and removes that account's sessions, API keys, passkeys and
two-step sign-in. Public sign-up refuses addresses at the service's own domain, so an
`admin@<domain>` account can only come from here.

After the first sign-in the admin must choose a password, then turn on two-step sign-in
or add a passkey: the panel opens only in a session that began with one of them, and for
twelve hours from that sign-in. Every admin action is written to an audit log
(`admin_audit` partition, kept 400 days) that the panel can read and not change.

The **Controls** tab holds two switches stored in `configuration:admin`: pausing new
sign-ups (existing accounts keep working) and pausing every price check (the worker skips
collection; due flights are checked once it is turned off). Both are recorded in the
activity log.

## Accounts and capacity

The hosted release uses `registration_mode="open"` and `billing_enabled=false`.
`closed` stops new sign-ups while existing accounts keep working.
Enabling billing fails startup until a payment integration exists. Free access
does not eliminate AWS charges. Default limits are 100 monitors per account,
a 360-second minimum requested interval, and 100 distinct shared targets
(`monitor_limit` and `global_target_limit` in the Terraform variables).
Equivalent targets share collection; account preferences remain private.

The shared limit is what keeps checks on time, not what bounds cost: the worker
runs once a minute with one copy at most, so the schedule caps the browser work and the
requests to either source whatever the limits say. Past what one run can do, each flight
is checked less often than asked:

- **At Skiplagged, 12 to 18 searches stay on a 6-minute interval.** One search prices
  every watched flight with the same route, day and number of travelers. A run makes 6 at
  most (`FARE_SEARCHES`) and starts them only in its first 15 seconds
  (`FARE_SECONDS`). Each takes about seven seconds, so two or three fit. Skiplagged's own
  [limit](#price-sources) can allow fewer.
- **At Google, 10 to 40 stay on a 10-minute interval.** A run opens pages until 30 seconds
  after its start, about nine seconds each: four when there was little to search first, and
  one or two after new searches.

Admin → Overview shows how much of the shared limit is used.

A flight keeps its interval to the run. Every time a run sets (a flight's next
check, the retry of a failed check, the retry of a check whose worker stopped) is
counted from the start of that run, and a scheduled run takes every flight due
within half the time until the next run, so each check goes to the run nearest its
time. On the one-minute schedule a 6-minute flight is checked by every sixth run,
and a failed check on Google is due again on the fifteenth run after it. A pause that
a source asks for can delay a due flight. The schedule
tells the worker its period in the event it sends (`period_seconds`, from
`worker_schedule_minutes`); a run started by hand has none and takes only what is
already due. A flight cannot be checked more often than the worker runs. Skiplagged is
never asked more than 30 seconds early (`FARE_EARLY_SECONDS`), so on a five-minute
schedule its flights are checked by every second run.

Accounts sign up with an email address and a password, and can add passkeys and
two-step sign-in. A taken address is reported at sign-up, so anyone can learn
whether an address has an account. A password reset goes only to a confirmed
address, works once for 30 minutes, needs an authenticator code when two-step
sign-in is on, and signs out other browsers. **Sign out everywhere** invalidates
sessions, API keys, OAuth grants and Telegram bindings. Confirming actions count
against the sign-in rate limit; a wrong confirming password is answered with 403,
so the browser does not mistake it for an expired session.
`/.well-known/change-password` redirects password managers to that page. Account deletion requires
the password and stops future work for that account. Shared observations may remain
available to other subscribers.

OAuth dynamic registration admits public PKCE clients, applies per-IP limits, and
has a permanent cap of 1,000 clients. Review retention before raising that cap.

## Price sources

`src/fareflare/sources.py` decides where a flight is checked:

| Source | Flights | At most every | A failed check is due again |
| --- | --- | --- | --- |
| Skiplagged's search (`skiplagged.py`) | Nonstop one-way flights in US dollars, for one or two adults in economy | 6 minutes | 6 minutes later |
| Google Flights in a browser (`public_browser.py`) | Round trips, route searches, links with bags, prices in yen, and flights Skiplagged does not list, such as Southwest's | 10 minutes | 15 minutes later |

Skiplagged offers its search to programs as an [MCP server](https://skiplagged.github.io/mcp/),
free, without an account or a key. The worker sends it the airports, the day, the number of
travelers and the currency, and the client name `flight-price-monitor`. The answer lists
every airline's nonstop flights that day, a hundred at most. The flights that one search
answers for are checked together.

Skiplagged's general [website terms](https://skiplagged.com/terms) are stricter about
automated and commercial use and do not mention the search it offers to programs. Whoever
runs an installation is the one using that search and should read both pages.

What its prices are:

- **The flight's cheapest economy ticket.** That is a Basic fare when one is on sale, and
  the answer does not say which it is. When the link leaves Basic fares out, the price
  carries the note `may be Basic`. A flight can move between the two sources, so each
  monitor keeps one low for prices with the note and one for prices without it. A new-low
  alert announces the first price of either kind as `Now tracking`, never as a drop. Each
  kind reaches a target price on its own, and one with the note is announced as `Target
  may be reached`.
- **As a rule, read for the check.** Skiplagged keeps one answer for a route, a day and a
  number of travelers, whatever the airline. It gives that answer again to everyone who
  asks, until nobody has asked for five minutes. Measured on December 24, 2026: a search
  made every 4 minutes got one answer for as long as that went on, and one made every 5
  minutes and 10 seconds or every 6 minutes got new prices each time. On the hosted
  service two flights with one search, each checked every 5 minutes but a minute apart,
  kept the same prices for more than an hour. That is why the interval is 6 minutes, and
  why what comes of a search, a price or a failure, goes for every flight that has it and
  is due before the next one.
- **Sometimes older.** A flight added within five minutes of its search gets the prices of
  that search first. Another program that keeps asking for the same route and day keeps
  the old answer alive for everyone. `priced_at` holds the time a price was read, when the
  answer tells it; people see it once it is ten minutes or more before the check.

A flight that Skiplagged has no usable price for goes to Google's part of the same run and
is Google's from then on. Every hour Skiplagged is asked about it again
(`ask_skiplagged_at` on its `target:` record) and has it back once it answers with a price.
A flight that has a price already moves only when three checks in a row have failed,
because one answer can miss a flight; a new one moves at once. Only `not_listed` moves a
flight. Each failure is logged with fixed labels:

```text
Skiplagged search failed code=source_unavailable reason=status_503
```

| Code | Meaning |
| --- | --- |
| `not_listed` | The flight is not in the answer (`flight_missing`), is there twice or without a price that can be used (`unusable_entry`), or Skiplagged refused the search (`search_refused`) |
| `source_limit` | The limit on searches a minute or an hour was reached |
| `source_unavailable` | No connection, an HTTP error, or an error in place of an answer |
| `source_unreadable` | An answer in a shape the worker does not know, or with several flights and not one price that can be used (`no_usable_entry`) |
| `timeout` | No complete answer in time |

Skiplagged limits searches by the minute and by the hour and does not publish the
numbers. On December 23, 2026 it turned away the eleventh request of about ten seconds,
for a minute, and the third run within a minute and a half, for five seconds. The day
after it asked a computer to wait that had made 12 searches in 16 minutes, three requests
each. The hosted worker had made 27 searches in 49 minutes by then, in 63 requests, and
was never asked to. `source_limit` holds every flight checked there for as long as it
asks, five minutes if it does not say and an hour at most. The `due` time on
`collection:skiplagged` in the `provider_limits` partition is when they go on, and a
waiting run reports `limit_wait_seconds`. The flight whose search met the limit keeps its
place and is checked first after that. When it meets the limit twice in a row, chance
decides whether the others go first, so that no flight can hold up the rest or be left
out for good. Each of these failures but `not_listed` ends Skiplagged's part of the run.
Many `source_unreadable` failures mean that the service has changed. To ask one source
about a link, use `python -m fareflare.cli quote <link> --source skiplagged` or
`--source google`.

Flights keep the interval they were added with. To change it for every flight checked every
600 seconds, whoever watches it:

```bash
PYTHONPATH=src .venv/bin/python -m fareflare.admin_cli --table <name> \
  change-interval 600 360 --as admin@<domain> --reason "Skiplagged prices these"
```

It prints how many monitors changed and is recorded in the admin activity log. If it stops
before the end, run it again for the rest. An installation with a `FAREFLARE_MIN_INTERVAL`
of its own needs that set here too. Flights stored with less than the shortest interval, from
when it was 5 minutes, are checked every 6 like the others; run it with `300 360` once, so
that a later change finds them all. Before rolling back to a release that knows only Google,
run it with `360 600`: that release would open Google Flights every six minutes for each of
them.

The rest of this guide's notes on refusals, pauses and the browser are about Google.

## Telegram configuration

The expanded bot controls are deployed on the hosted service; see the
[verification record](TELEGRAM_VERIFICATION.md) for checked behavior and limits.
When self-hosting, deploy a verified API image supporting callbacks before enabling
them. [The Telegram guide](TELEGRAM.md) documents commands and user workflows.

Create a Telegram bot and store the following JSON in AWS Secrets Manager:

```json
{
  "bot_token": "YOUR_BOT_TOKEN",
  "bot_username": "YOUR_BOT_USERNAME",
  "webhook_secret": "YOUR_RANDOM_WEBHOOK_SECRET"
}
```

Use a strong random webhook secret and set `customer_telegram_secret_arn` in private
Terraform inputs. The API and worker read only that configured secret. Connect an
account from **Account settings** using its one-use link; links expire in ten
minutes and require a private chat whose sender matches the chat owner.
After connecting, users can manage flights and alert rules through the private
chat. `/help` shows guidance; `/stop` disconnects Telegram without cancelling
monitors or removing history. No browser runs in the command handler. Collection
continues through the scheduled worker, using the existing HTTP adapter without
new paid APIs or bot-framework dependencies.

Register the webhook after the API is reachable:

```bash
PYTHONPATH=src .venv/bin/python scripts/route_telegram.py \
  --secret-arn "$FAREFLARE_TELEGRAM_SECRET_ARN" \
  --aws-account YOUR_ACCOUNT_ID --region YOUR_REGION \
  --url https://YOUR-API.execute-api.REGION.amazonaws.com/telegram/webhook \
  --snapshot .fareflare/telegram-before-UNIQUE.json --enable-callbacks
```

The script verifies AWS identity, saves a new private snapshot before changing
routing, preserves pending updates, and reads the route back. It refuses custom
certificate routes that cannot be restored from Telegram's API. It does not print
bot credentials. `--enable-callbacks` adds `callback_query` to a nonempty update
filter, preserving existing update types and `max_connections`. An empty filter
already includes callbacks and stays empty. Use the existing URL to enable
callbacks without moving the route. An already-matching configuration is a
read-only no-op and creates no snapshot.

Configure the public Fareflare name, descriptions, private-chat command menu and
default menu button separately. Preview reads the current settings without
changing them:

```bash
PYTHONPATH=src .venv/bin/python scripts/configure_telegram.py \
  --secret-arn "$FAREFLARE_TELEGRAM_SECRET_ARN" \
  --aws-account YOUR_ACCOUNT_ID --region YOUR_REGION
```

Apply the displayed profile after deploying the matching commands:

```bash
PYTHONPATH=src .venv/bin/python scripts/configure_telegram.py \
  --secret-arn "$FAREFLARE_TELEGRAM_SECRET_ARN" \
  --aws-account YOUR_ACCOUNT_ID --region YOUR_REGION \
  --apply --snapshot .fareflare/telegram-profile-before-UNIQUE.json
```

The profile tool verifies AWS and bot identity, exclusively creates a mode-0600
snapshot before mutation, and reads back each change. It updates default-language
metadata and the `all_private_chats` command scope, preserving other languages,
command scopes and per-chat menu overrides. It does not change the avatar,
username or webhook. To restore, replace `--apply --snapshot FILE` with
`--restore FILE`; restore refuses unrelated intervening edits and supports a
partially applied configuration. Keep these snapshots private and use new names.

Check initial connection, command menus, paginated views, link and rule
confirmations, `/cancel`, expired controls, disconnect/reconnect, and an actual
price notification. Confirm time-zone and sound settings with a disposable
account before announcing the change.

Restore the saved route when rolling back:

```bash
PYTHONPATH=src .venv/bin/python scripts/route_telegram.py \
  --secret-arn "$FAREFLARE_TELEGRAM_SECRET_ARN" \
  --aws-account YOUR_ACCOUNT_ID --region YOUR_REGION \
  --restore .fareflare/telegram-before-UNIQUE.json
```

The restore checks the bot identity, secret, snapshot permissions, and current
route. New snapshots also guard update filters and connection limits so rollback
cannot silently replace a newer configuration. Webhook routing controls incoming
commands; outbound worker delivery is separate. See the
[Telegram Bot API](https://core.telegram.org/bots/api#setwebhook) for webhook behavior.

### Callback security and retry behavior

The webhook secret authenticates ingress. Commands require the private-chat
sender to match the chat owner; callbacks additionally require a message authored
by the configured bot. Opaque controls expire after 15 minutes and are bound to
the account, chat, authentication epoch and current connection. Mutations check
current revisions and consume their action transactionally. Forwarded, expired,
replayed or stale confirmation controls cannot authorize a new change.

Update IDs deduplicate requests. Pending command replies can be cached for retry
with a two-day expiry; they may contain account views and button data. DynamoDB
TTL deletion is asynchronous, so expiry is not an immediate physical-deletion
guarantee. Cached account views are rechecked against the current connection
before delivery. Successful replies discard the cached content.

Delivery remains at least once. Telegram can accept a message before an HTTP
response is lost, so a retried send can produce a duplicate menu. The handler
edits the existing menu when possible, honours Telegram retry delays and limits
interactive commands. Account mutations are guarded separately from reply
delivery. Do not interpret a duplicate message as permission to repeat a change.

## Monitoring and incidents

`/status` (and `GET /v1/status`, no sign-in) is the public summary: it reports
price checks as stalled when no worker run has been recorded for 20 minutes. Otherwise
each price source is judged by its own checks of the last three hours: it has trouble when
40% of them failed and is not working at 90%. Fewer than four are never called trouble.
A source that made its flights wait most of that time has trouble in any case, and is judged
by the few checks it allowed, until enough new checks show that the wait is over. A source
with no checks in that time says so. Price checks as a whole are as well as the worse of the
two sources, and the page names the one that fails. It is built from hourly totals (`runs`,
`collected`, `failed`, `alerts_sent`, and for each of the `sources` its `collected`, `failed`
and `held`, the runs in which its flights had to wait) that the worker folds into
`health:worker` under `hours`, kept for 48 hours. If two worker runs write at once, one
hour's totals can miss a run; the page is a summary, not an audit. The thresholds are
constants at the top of `src/fareflare/health.py`.

HTTP 200 from `/health` does not prove that collection is fresh. Inspect
`last_worker_at`, the DynamoDB `health:worker` record, monitor freshness and
`last_error`, and the API/worker CloudWatch logs. `Fareflare` metrics include browser
starts/reuses, collection failures, skipped targets, delivery counts, and runtime.
Monitor Lambda throttles and dead-letter deliveries as well as exceptions.

Each worker log line and the `health:worker` record carry `failure_codes`, a count
per failure code for that run, for example `{"layout_changed": 2}`. An error the
collector did not expect is logged once as its exception type and the code location
that raised it, such as `KeyError at public_quotes.py:98 verified_reading`. Exception
messages are never logged or stored, because a provider error can quote a URL or a
cookie.

A `timeout` is the commonest code. When the page loaded but its price summary
never appeared, the log says what the page held, using fixed labels and a rounded
length instead of its text:

```text
Public browser timeout phase=summary page=selected_flights,booking_options chars=1200
```

`selected_flights` without `lowest_total` means the trip rendered without a
usable summary. `none` with a small length can mean an empty shell. `left_out`
without `cheapest_match` means the search leaves a fare out, such as Basic, and
Google never marked which offer matches instead. The worker keeps the previous
observation. The flight is due again in 15 minutes, subject to the shared pause
below.

When the page shows a total and booking options but they do not settle the price
in time, the log names what was still missing:

```text
Public browser timeout phase=evidence waiting=price_disagreement
```

| `waiting` | The page |
| --- | --- |
| `price_disagreement` | shows two prices that should be equal: the total and its offer; on a route search, also a result's shown price and the one in its label, or the result and its booking page |
| `ambiguous_fare` | has no labelled total or no offer with a price, does not single out the offer that matches, or counts a Basic fare that the link leaves out |
| `incomplete_trip_context` | does not state the link's trip, travelers, taxes or currency, or shows the other choice about Basic fares; on a route search, also results that are not all listed, not sorted by price or not limited to nonstop |
| `flight_identity_mismatch`, `unrecognized_price` | lists a result that does not read as this route, day and currency (route searches) |
| `flight_numbers` | never opened the flight's details |
| `page` | never showed what this phase waits for |

Google marks the cheapest match only beside offers the search leaves out. It marks
none when the link includes Basic, or when no Basic fare is on sale for the flight.
Every offer matches then, and the lowest total has to equal the cheapest offer listed.
Fareflare used to wait for the mark on every page. From December 8 to 22, 2026 nearly
300 checks loaded a complete page and timed out, almost all of them for one flight. It
had no Basic fare on sale when its page was opened on December 22.

A route search writes the same as `Public search timeout`, with
`phase=search_navigation` while its results page opens. That page still has to say
"Economy (exclude Basic)". For some routes, such as Guangzhou to Tokyo, Google writes
only "Economy". Such a search never gets a price and logs
`phase=search_results waiting=incomplete_trip_context`. A chosen flight on the same
route is priced.

Google can render its generic Flights home page at the full booking or search
address. This used to look like a summary timeout with `page=price_insights`.
That phrase also appears on valid booking pages. The worker looks for two
home page headings, one of which can name a place ("Find cheap flights from United
States to anywhere"), waits three seconds and checks again. If both remain,
it reloads the original validated link once within the same deadline. If Google
also refused the previous check for that flight, the worker skips this extra
request. A persistent home page is reported as `flights_home` with `signal=home_page`.
After selecting a result from a route search it never replays the search or
uses the result row alone as a quote.

From December 16 to 23, 2026, about 90 checks timed out on a page as long as the version
that names a place (`page=price_insights chars=2400`). The log could not confirm that it
was that page, so a timeout while the link opens now also shows `home_title` and
`to_anywhere` for the two headings and `results_returned` for a list of results. A
timeout with either heading usually means a home page that the worker does not recognize
yet. It can also be a known one whose reload never finished.

Google Flights often answers a valid link with its own error page: "Oops,
something went wrong." above a Reload button. Before it was handled it ended
about one check in four as a `timeout`. The page appears within a second and
stays, so the collector does not wait it out. It loads the same validated link
again, at most twice with a one-second pause, and presses nothing on the page.
`page_reloads` in the worker log line and the `health:worker` record counts
reloads for both the home page and the error page. The two share a ceiling of
two reloads per check. A persistent error page is recorded as `provider_error` and
logged as:

```text
Public browser provider error page reloads=2
```

The error page is a refusal, not an outage, as measured on 2026-11-17. The page
itself loads normally; then its one request for the booking options,
`FlightsFrontendService/GetBookingResults`, comes back as HTTP 200 holding no
fares, only RPC status 13 (`INTERNAL`, detail `travel.frontend.flights.ErrorResponse`,
no reason), produced in about 50 ms. The collector's browser got that on every load
of two different flights, from a Lambda environment and from a home connection
alike, while an ordinary Chrome on the same computer and connection loaded the
same flight with all its fares in the same minutes. What differs is the visitor:
an automated, headless browser with no cookies. In fresh Lambda environments the
same visitor also met the robot check below on its first request.

Over Nov 10 to 17 the page showed on 38% of page loads. Reloading rescued 73% of
the checks that met it, and 8.6% of all checks ended as `provider_error`. It is
sticky: after one error page the next load showed it 47% of the time, after two
57%, so a flight can fail many checks in a row. It varies by hour, from about 19%
of loads in the early afternoon (Central time) to 46-55% from 9 PM to midnight,
and by worker environment, from 14% to 65%. So `page_reloads` rising with an
occasional `provider_error` is the normal picture. A local
`python -m fareflare.cli quote <link> --source google` uses the same kind of browser and
can fail the same way; to tell a refusal from an outage, open the link in a normal browser.

Since 2026-12-16 Google has turned nearly every check away. From December 13 to 15
(UTC) 750 of 1,113 checks returned a price; from December 17 to 21 it was 23 of
1,051. No release caused it: the worker had been the same since November 26, and from
14:00 UTC on December 16 to 11:00 UTC on December 17, before the next release, 7 of
255 checks returned a price. On December 22 an everyday, signed-in Chrome opened a
stored link with all its fares on the first load, in an hour when every scheduled
check met the home page or the robot check. A current headless Chrome on a home
connection had met the home page too, so neither the browser's age nor the worker's
network explains it. An unrelated open-source Google Flights client has
[failed its daily live test](https://github.com/punitarani/fli/issues/291) since the
same day. Sharing one check every 15 minutes across the service, from December 19, did
not bring prices back. Some refusals, also since that day, arrive as a blank page and are
logged as a `timeout` with `page=none chars=0`. Google's
[robots.txt](https://www.google.com/robots.txt) also asks automated clients not to load
`/travel/flights/booking` or `/travel/flights/search`. Fareflare does not answer human checks or disguise its
browser, so no setting here ends such a refusal. That is why most one-way flights are
priced by [Skiplagged's search](#price-sources) instead. The others depend on Google
accepting these checks again.

When Google turns the browser away, the check fails as `challenge` (its robot
check: the `/sorry` page, which arrives as HTTP 429 with a reCAPTCHA, or "unusual
traffic" on a flights page), `provider_error` or `flights_home` (see above),
`consent_required` or `login_required`. Nobody can clear these for the worker's
browser. An isolated one passes by itself: on 2026-11-16 two flights met a challenge,
and the same worker environments checked other flights normally a few minutes
before and after. A refusal ends collection for that run. Each failed or
interrupted check becomes due again after 15 minutes (`RETRY_SECONDS`).
The flight stays active. A service-wide pause can extend the actual gap.

A `challenge` also pauses collection across workers for five minutes
(`CHALLENGE_PAUSE_SECONDS`). The `due` time on `collection:google-challenge`
in the `provider_limits` partition survives a cold start. A worker that waits
reports the remaining `challenge_wait_seconds`. Other flights keep their due
times and failure counts. The oldest due flight goes first when the pause
ends. Delivery, event processing and the worker heartbeat continue.

Five explicit refusals (`CollectionFailure.REFUSED`) across at least two
different flights in a rolling hour without a verified price start a shared
15-minute pause. Timeouts and local browser errors do not count toward those
five. Watchers of the same flight share one attempt. The same limit record
holds at most the last five refusal times and opaque flight IDs, replaced by
an outage flag when the pause starts. No migration is needed.

During the outage the worker takes one due flight every 15 minutes.
Accounts take turns. Each round selects the oldest due flight of every
account with flights waiting. Accounts whose most recent due time is
furthest in the past go first. A shared flight chosen by several accounts
uses one slot. New flights enter the queue at their creation time. For
older entries with a zero due time, the worker uses the monitor's creation
time when planning a round.

With four accounts constantly waiting, each gets about one turn an hour.
An account with several different flights splits its turns among them.
Scheduler delay and changes to the queue can extend those gaps. The worker
looks across up to 1,000 due flights when planning a round, independently
of the normal batch size. Only the remaining flight keys are stored with
the outage flag. The worker rechecks each flight and its watchers before
using a slot, skipping cancelled, inactive or rescheduled flights.

The worker reserves the next slot and saves the remaining turns atomically
with the flight lease before opening the browser. A failed or interrupted attempt
uses its slot. These checks skip the home and error page reloads described
above. A verified price restores normal scheduling and goes directly to
event processing and alert delivery. After an hour without another attempt,
the worker disregards stale outage state even before database cleanup.

Worker logs distinguish `outage_probe` from `outage_wait_seconds`. Waiting
runs launch no browser and count as neither successes nor failures. Compare
attempts, `page_reloads`, verified prices per hour and each flight's price
history before and after a change. Fewer attempts alone cannot establish
that prices are more reliable. The dashboard and API show the earliest
due time after the shared pause. Other flights may be ahead in the queue.

Accounts with diagnostics on get one warning after five consecutive failures
and a recovery notice after two consecutive verified prices. An isolated
success still enters history and triggers any price alerts. The target's
`failure_noticed` field tracks the monitors warned during an incident.
Older boolean values are accepted without a migration. Only
`unsupported_itinerary` stops a flight until someone chooses **Retry collection**,
because checking again cannot change that answer.

`provider_error` keeps its own log line above. Every other refusal is logged with
fixed labels, never the address or the page:

```text
Public browser refused code=challenge signal=sorry_page phase=summary elapsed_ms=1840
```

`signal` is `sorry_page`, `unusual_traffic`, `home_page`, `consent_page` or `sign_in_page`, and
`phase` is the collector step that saw it. `elapsed_ms` counts from the start of the
check, browser start included, so a second or two means Google refused before the
flight page loaded. Route searches log the same line as `Public search refused`.
Many refusals across different flights in a day can indicate trouble reaching
Google. Look for `challenge`, `flights_home` and `provider_error` in the run's
`failure_codes`.

In Lambda, Chromium runs with `--no-sandbox` and `--no-zygote` and keeps its
renderers in their own processes. It used to run with `--single-process`, and the
first Chromium started in an environment crashed two to three seconds after it
started about one time in three: over five days that was 26 of 69 environments,
and none of the 1,014 browsers started later in the same environments.

The crash was a segmentation fault in the browser process as chromedriver sent
its first page commands, and it only happened when Chromium had been slow to
start. Slow file reads are what make it slow. An environment that has been frozen
between invocations reads Chromium's 300 MB of files in about 2.7 seconds, against
0.6 in a new environment and 0.04 once they are cached, so the first launch after
a freeze can take over 2.5 seconds instead of 1.3. In trials on environments
frozen for five minutes, the first launch crashed 44 times in 559 with
`--single-process`, every time after a slow start, and 0 times in 357 without it,
28 slow starts included. A new environment can be slow in the same way: 4 of 19
crashed in one trial.

Do not bring `--single-process` back to save memory. A check peaks near 460 MB of
the worker's 2,048 MB, about 40 MB more than before, and takes the same time.
`--no-zygote` has to stay: with a zygote, all 12 of 12 launches in Lambda failed.

The collector still handles a browser that dies at either moment. Before a
session exists it starts Chromium again and logs the first line below; while the
link is loading it does the same and logs the second, where `launch` counts
browsers started in that environment:

```text
Public browser startup retry attempt=2 reason=browser_start_failed elapsed_ms=2485
Public browser restart attempt=2 reason=session_lost launch=1
```

`browser_restarts` in the worker log line counts the second kind. Neither line
appeared in the trials without `--single-process`, so several a day with
`launch=1` would mean the first launch is crashing again for another reason. A
restart with a high `launch` number means a browser died in an environment that
had already run one, and a `Public browser failure` line straight after a restart
means the replacement died as well; neither has been seen, and both point to
something else.

Terraform provisions Lambda and collection-failure alarms. Attach an operator
notification destination before relying on unattended alerts. Handled provider
failures require their collection metric; they do not always become Lambda errors.

To halt new scheduled work:

```bash
aws events disable-rule --name "$FAREFLARE_SCHEDULE_NAME" --region "$FAREFLARE_REGION"
```

A running invocation may finish. Also record `schedule_enabled=false` in Terraform
inputs and apply a reviewed plan. Roll back application code by restoring the prior
API/worker digest pair. Retain current data unless a reviewed migration requires a
change; an older image may not understand a newer data format.

## Data recovery

DynamoDB uses encryption, deletion protection, point-in-time recovery, and TTL.
For data loss, stop scheduling and prevent account writes, restore to a **new**
table, and validate it before cutover. The module does not automate a restored-table
swap: review the configuration so API and worker use the same recovered data.
Keep the original table and versioned state for diagnosis.

Restoring account data can resurrect revoked credentials. Review authentication
epochs and sessions before reopening access, then validate tenant isolation,
collection freshness, and delivery. Rehearse restoration for your own installation;
a successful image rollback does not prove database recovery.

## API request concurrency

The API Lambda reserves eight concurrent executions so a browser can load its
assets in parallel. API Gateway still limits requests to 10 per second with a
burst of 20; authentication routes use stricter limits. The worker remains at one
concurrent execution. Watch Lambda `Throttles` alongside API Gateway 5xx metrics: a
rejected asset request can leave an otherwise successful page missing an image.
