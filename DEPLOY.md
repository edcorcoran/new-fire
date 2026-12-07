# Deploying new fire

Written against the DreamHost VPS this runs on (Ubuntu 26.04.1, Python 3.14.4;
it was Ubuntu 22.04 and Python 3.10 until DreamHost upgraded it in November 2026).
Three things about that host shape everything below:

- **No root.** `newfire_admin` has no sudo, and neither does any other account
  on the box -- DreamHost grants it on Dedicated and DreamCompute, not VPS. So
  no `apt`, no systemd unit, and no editing anything under `/etc`. It also
  means the OS, and with it the system Python, is upgraded on DreamHost's
  schedule rather than yours -- see "When DreamHost upgrades the OS".
- **No Passenger.** DreamHost withdrew it. The supported way to run a Python app
  is now their **Proxy Server** -- Apache `mod_proxy` in front of a process you
  keep alive yourself on a high port. Some DreamHost KB pages still describe the
  Passenger checkbox; they are stale, and it is not in the panel.
- **Chef manages the box.** `chef-client.service` runs periodically and owns the
  Apache and nginx configuration, which is templated per-VPS
  (`nginx@apache2-<vps>.service`). Hand-edited system config gets reverted
  eventually, silently, and at a moment unrelated to when you edited it. So
  everything here lives in `$HOME`, and the vhost is configured through the
  DreamHost panel — which feeds Chef rather than fighting it.

## The shape

One long-lived process, and cron to keep it alive.

```
  the internet ──443──> Apache mod_proxy ────> 0.0.0.0:8123
                        (DreamHost panel,      deploy/serve.py
                         terminates TLS)        web + scheduler
                              │                       ^
                     dials the server's       cron + flock ┘
                     public IP, never         restarts it if it dies
                     127.0.0.1
```

**The port is open to the internet, and that is not a choice.** DreamHost's
Proxy Server connects to the server's public address rather than to loopback, so
a backend bound to `127.0.0.1` gets `Connection refused` and the domain answers
503 -- which is the entire failure, and it looks like a misconfigured proxy for
as long as you believe the docs that say to bind loopback. Nor is there a
firewall in front of the port: a connection from outside is refused only while
nothing is listening.

So the request is turned away in the application instead of at the socket.
`mod_proxy_http` stamps `X-Forwarded-For` and its siblings onto everything it
forwards, so anything arriving without them did not come through the proxy, and
`deploy/serve.py` answers it 403 before py4web sees it. That is a weaker
guarantee than a closed port -- the headers can be forged by anyone who knows
the address -- but it covers what actually finds an open port: scanners,
crawlers, and anyone who reads the address off a DNS record. `NEWFIRE_PROXY_IPS`
closes most of the rest by requiring the connection's source address to be the
proxy's as well; it is off by default, and step 6 says how to set it safely.

Because we own this process rather than having it spawned on demand, the
scheduler runs **inside it**, as it does in development -- the arrangement the
app was designed for, and the one a full label sync was tested under.
`RUN_SCHEDULER` and `deploy/worker.sh` still exist if you ever want the queue in
its own process; nothing here needs them.

The web tier is `deploy/serve.py`, which `deploy/serve.sh` execs and cron runs.
It is plain `py4web run` -- what development uses -- plus the guard above and one
more wrapper: behind a TLS-terminating proxy the app sees plain HTTP, which would
cost the session cookie its `Secure` flag, so serve.py sets `X-Forwarded-Proto`
before py4web looks at the scheme. It sets it outright rather than deferring to
an incoming header, because nothing that reaches the app got there in the clear:
the guard ran first, port 80 is redirected to https at the vhost before anything
is proxied, and the proxy that forwarded the request is the one holding the
certificate. Step 6 verifies both wrappers.

## Server layout

```
~/newfire/                       git checkout; nothing here is web-served
  apps/newfire/                    the app
  apps/_default -> newfire         tracked symlink; mounts the app at "/"
  apps/newfire/databases/          storage.db, mbcache.db — NOT in git
  deploy/serve.sh                  what cron runs; sets host/port, execs:
  deploy/serve.py                  the web tier -- proxy guard, then py4web
~/newfire-venv/                  virtualenv on the system Python 3.14
~/newfire-logs/newfire.log       server output; NOT ~/logs, see step 5
```

Apache serves no files from the checkout at all -- every request is proxied to
the process, which serves its own `/static/...`. That is why the usual proxy
warning about static assets failing to load does not apply here: there is no
split between files the web server serves and routes the app serves, because
the web server serves none of them.

## One app, once

`apps/_default` is a symlink to `newfire`, and py4web enumerates its apps folder
with `os.listdir`. Both names look like apps, so an unqualified `py4web run apps`
imports the same code **twice**, as two unrelated modules, each starting its own
scheduler. Both schedulers then share a worker identity — pydal derives it from
the host IP (`socket.gethostbyname(socket.gethostname())`) — and `step()` begins
each pass by re-queueing every "assigned" run bearing its own worker name. Two
loops with one name will therefore re-queue each other's just-claimed runs.

Naming the app explicitly is the fix, and it is why `serve.py` passes
`app_names="_default"` and `worker.sh` calls `_default.worker.run_worker`.
Do the same when running it locally:

```bash
.venv/bin/py4web run apps --app_names _default --port 8123
```

The server does not run this command -- it runs `deploy/serve.py`, which passes
the same `app_names="_default"` to py4web's WSGI entry point. Both listen on
8123 by default; the difference is the interface. Development stays on loopback,
where nothing else can reach it. The VPS binds every interface because the proxy
insists on the public one, and pays for that with the 403 guard described above.

## First deploy

**1. Check out and build the virtualenv.** The system Python is fine — the whole
dependency stack declares `>=3.9` and nothing in this app uses a newer stdlib
API. Do not build a Python from source.

```bash
git clone https://github.com/edcorcoran/new-fire.git ~/newfire

python3 -m venv ~/newfire-venv
~/newfire-venv/bin/pip install -U pip
~/newfire-venv/bin/pip install py4web
```

On 26.04 the stdlib's `ensurepip` is present, so the stock command works. It was
not on 22.04, which this host ran until November 2026: Debian and Ubuntu split
`ensurepip` into a separate `python3.X-venv` package, and without root you cannot
install it. If `python3 -m venv` ever fails again with "ensurepip is not
available", build the environment without pip and bootstrap pip into it, which
needs nothing but the network:

```bash
rm -rf ~/newfire-venv          # a failed `python3 -m venv` leaves a stub behind
python3 -m venv --without-pip ~/newfire-venv
curl -fsSL https://bootstrap.pypa.io/get-pip.py -o /tmp/get-pip.py
~/newfire-venv/bin/python /tmp/get-pip.py
~/newfire-venv/bin/pip install setuptools wheel
~/newfire-venv/bin/pip install py4web
```

`setuptools` and `wheel` are named there because `--without-pip` skips them too,
and a dependency that ships no wheel for this platform will want them.

**The virtualenv is tied to one Python minor version.** `~/newfire-venv/bin/python`
is a symlink to `/usr/bin/python3`, and the packages live under
`lib/python3.X/site-packages`. When DreamHost upgrades the OS, that symlink
silently starts pointing at the new Python, which looks in a different
`site-packages` and finds nothing. See "When DreamHost upgrades the OS" below.

`psycopg2-binary` is deliberately absent. It exists only to read a local
MusicBrainz mirror, and this host has neither a mirror nor a route to yours.
`factory.py` does import `PostgresMirrorSource` unconditionally, but that module
reaches Postgres through pydal rather than importing the driver itself, and
`build_mb_runtime` only builds a mirror connection when `MB_SOURCE` is
`postgres` -- so with `webservice` the driver is never loaded. Verified against
an interpreter with no psycopg2 installed: pages render, and the task runtime
builds a `WebServiceSource` with `psycopg2` absent from `sys.modules`.

The consequence is that **seeding cannot be run on this host**, which is fine,
because the mirror it would seed from is not reachable from here either. See
step 3.

A plain `pip install py4web` takes the current release, which is newer than the
one in your development virtualenv. The app runs correctly on both — that is
what the check above was run against — but it does mean the two environments
differ. To make them match, read the version off your Mac:

```bash
.venv/bin/pip show py4web | awk '/^Version:/{print $2}'    # local
```

and pin the server to it:

```bash
~/newfire-venv/bin/pip install "py4web==<that version>"    # on the VPS
```

**2. Write `settings_private.py`.** It is gitignored, so the clone does not
carry it -- and without it the app does not start at all. `MB_SOURCE` defaults
to `webservice`, `MB_USER_AGENT_CONTACT` defaults to `None`, and `common.py`
builds the MusicBrainz runtime at import time, so the missing contact raises
before a single route is registered. What you see is not an error page: py4web
logs the traceback, prints `[FAILED] loading _default`, and then serves 404 for
every path. See step 5.

```bash
cat > ~/newfire/apps/newfire/settings_private.py <<'EOF'
# No mirror on this host; the live web service is the source.
MB_SOURCE = "webservice"
MB_USER_AGENT_CONTACT = "https://newfire.music"

# Mail leaves through a DreamHost mailbox. Port 465 is implicit SSL, which is
# SMTP_SSL rather than SMTP_TLS -- they are alternatives, not layers. The login
# username is the full address, not the part before the @.
SMTP_SERVER = "smtp.dreamhost.com:465"
SMTP_SENDER = "new fire <noreply@newfire.music>"
SMTP_LOGIN = "noreply@newfire.music:PASSWORD-GOES-HERE"
SMTP_SSL = True

# Mail is for password resets only; registration stays instant.
VERIFY_EMAIL = False
LOGIN_AFTER_REGISTRATION = True
EOF
chmod 600 ~/newfire/apps/newfire/settings_private.py
```

Leave `MB_DB_URI` out. The value in the development copy is a LAN address this
host cannot reach, and pointing the app at an unreachable mirror fails at sync
time rather than at startup.

Create the mailbox before the file: DreamHost panel -> **Mail** -> **Manage
Email**, add `noreply@newfire.music` as a full mailbox on this domain. Then put
its password into `SMTP_LOGIN` with `scripts/set_smtp_password.py`, not by
retyping the heredoc above -- a password typed at a shell prompt is a line in
`~/.bash_history` for as long as that file lives, and one passed as an argument
is world-readable in `/proc/<pid>/cmdline` while it runs. The script takes it on
stdin, so it reaches neither, and echoes back only a character count:

```bash
read -rsp 'password: ' PW && echo
printf '%s' "$PW" | ~/newfire-venv/bin/python scripts/set_smtp_password.py
unset PW
```

The `chmod 600` matters for the same reason; the file is otherwise
world-readable on a machine that has other users.

The three SMTP names are all it takes: `common.py` builds the sender at import
and checks it there, so a missing `SMTP_SENDER` or a `SMTP_LOGIN` without its
colon stops the app the same visible way a missing `MB_USER_AGENT_CONTACT` does,
rather than waiting to throw inside somebody's password reset. Leaving
`SMTP_SERVER` unset is still a valid choice -- see "Before you announce it".

**2a. Publish the mail authentication records.** DreamHost does two of the three
by itself: adding the domain gives it an SPF record, and enabling DKIM publishes
a key at `dreamhost._domainkey`. Neither is worth assuming -- check they
resolve:

```bash
dig +short TXT newfire.music | grep spf
dig +short TXT dreamhost._domainkey.newfire.music
```

**DMARC is not one of the two, and nothing anywhere warns you.** A domain with
SPF and DKIM but no DMARC record is not misconfigured, it is unenforced:
receivers report `dmarc=none`, and the two aligned signatures already there buy
nothing, because DMARC is the record that tells a receiver what to do when they
fail. Add it by hand -- panel -> **Domains** -> **Manage Domains** -> **DNS**
for `newfire.music` -- as a TXT record named `_dmarc`:

```text
v=DMARC1; p=none; rua=mailto:admin@newfire.music
```

A role address on the domain rather than a personal one, because `rua` is
published in DNS and stays readable to anyone -- including the scrapers that
harvest report addresses. It also needs no `_report._dmarc` authorization
record, which a destination outside the domain would.

No `fo=` and no `ruf=`: `fo` only governs when *failure* reports are sent, so it
does nothing without a `ruf` address, and failure reports carry message content
that most large receivers decline to send at all. `rua` aggregates are the part
that works. The unset options default sensibly too -- relaxed alignment, every
message sampled, daily reports.

`p=none` asks receivers to enforce nothing and to mail aggregate reports
instead, which is the opening move rather than timidity: it is how you learn
whether anything *other* than this mailbox sends as the domain before a
`quarantine` policy starts silently filing that mail away. Tighten to
`p=quarantine` after a week or two of clean reports. Alignment is already
satisfied -- DKIM signs as `d=newfire.music` and SPF authenticates the same
domain -- so the record passes as soon as it exists.

**Rotating the mailbox password.** The host can force this: DreamHost reset this
mailbox after its October 2026 incident. The app reads `SMTP_LOGIN` once, at
import, so a rotation needs the file rewritten *and* the server restarted; until
both have happened every send fails with `535 ... authentication failed`.

Nothing reports that. The only routes that send are password resets and the
watchdogs, and the watchdogs only mail on a *transition* -- so a stale password
stays invisible until the day something needs to send, and because both alert
paths go through this one mailbox (see "Knowing when it breaks"), that is also
the day you have no alerting. After any rotation, prove it rather than assume
it:

```bash
~/newfire-venv/bin/python scripts/send_test_email.py you@example.com
```

**3. Seed the cache.** From your Mac, against the mirror, and *before* the
app has ever run on the server — a sync prunes releases its source no longer
lists, and the mirror lags the live service, so seeding over a warmed cache
rolls it back.

```bash
# local
export MB_DB_URI="postgres://musicbrainz:musicbrainz@your-mirror:5432/musicbrainz_db"
.venv/bin/python scripts/seed_cache.py --labels scripts/seed_labels.txt --out ./seed
rsync -avz seed/mbcache.db seed/*.table \
    newfire_admin@VPS-HOSTNAME:~/newfire/apps/newfire/databases/
```

`VPS-HOSTNAME` is the server's fully qualified name, the one the DreamHost panel
shows under **Servers & Usage** -- of the form `vpsNNNNN.dreamhostps.com`. It is
*not* the short name in the shell prompt once you are logged in; that resolves
nowhere from outside the box, and `ssh: Could not resolve hostname` is what
using it looks like.

**Copy the `.table` files, not just the database.** `seed_cache.py` leaves pydal
migration metadata beside `mbcache.db` -- one `<hash>_<table>.table` file per
table -- and that metadata is the only way pydal knows these tables already
exist. Ship the database alone and the app opens what it takes to be an empty
database, issues `CREATE TABLE mb_label`, and dies at import with
`sqlite3.OperationalError: table "mb_label" already exists`, which arrives
looking exactly like the 404 in step 2. The hash in those filenames derives from
the database URI rather than the directory holding it, so the files are portable
as they stand.

Do not copy `seed/` wholesale, though: it also holds `mbcache.db-wal` and
`mbcache.db-shm` from the seeding run, and those belong to a database that is no
longer running.

`seed_cache.py` writes to `./seed`, never into `apps/newfire/databases` -- the
cache the app is using is the one thing that must not be seeded over. `seed/` is
gitignored, so the build artifact stays out of the repo and off the server
except by the lines above.

About 108 MB for the 636 labels in `scripts/seed_labels.txt`. Skip it and the
first stranger to search waits on MusicBrainz at one request per second.

**4. Point the domain at the process.** `newfire.music` is its own registered
domain rather than a subdomain of one already here, so DNS comes first: point it
at this VPS, either by moving its nameservers to DreamHost or by setting an A
record at the apex to the VPS's address. Let's Encrypt validates over HTTP, so a
certificate cannot be issued until that resolves -- attempting it early is the
usual reason this step appears to fail.

In the panel: add the domain as fully hosted on this VPS and enable the free
Let's Encrypt certificate. Then **Servers & Usage -> Manage** next to the server,
scroll to **Proxy Server**, pick `newfire.music` from the URL dropdown, enter
`/` as the path so it covers the whole site, enter **8123**, and click
**Add Proxy**. The form rejects an empty path; `/` is how you say "everything".
Do not narrow it to a subdirectory -- py4web serves its own `/static/...` and
every route from the root, so a prefixed proxy would forward the pages and
leave the assets 404ing at Apache.

The port must match `NEWFIRE_PORT` in step 5 and must be in 8000-65535; 80 and
443 are not available to you, and are not needed -- the proxy applies the
certificate to incoming connections and forwards plain HTTP to this port on the
server's own public address.

**5. Start the server.** Cron is the supervisor, and also the guarantee that
only one server exists. Three parts, and the first two are where this goes
wrong.

**Make a log directory you own.** Not `~/logs`: DreamHost keeps that one for
per-domain Apache logs and ships it `dr-xr-x--- newfire_admin dhapache`. You own
it but have no write bit, so creating a file there fails. `chmod u+w` would work
today -- but that directory is Chef's territory, and the mode can come back. Make
your own instead. Get this wrong and cron says nothing: the shell builds the `>>`
redirect *before* running the command, so the line dies every minute without ever
reaching `serve.sh`, and the complaint goes to a mail spool you will never read.

```bash
mkdir -p ~/newfire-logs
touch ~/newfire-logs/newfire.log && echo ok      # must print ok
```

**Install the crontab.** This is the line:

```cron
* * * * * /usr/bin/flock -n /home/newfire_admin/newfire.lock /home/newfire_admin/newfire/deploy/serve.sh >> /home/newfire_admin/newfire-logs/newfire.log 2>&1
```

Two things *not* to do with it:

- **Do not paste it at a shell prompt.** It is a crontab entry, not a command.
  Bash will try to execute it and fail on the redirect, leaving you with no
  crontab and an error that looks like a permissions problem.
- **Do not run `cron`.** That is the system daemon. It is already running, and
  starting one is root's business, not yours -- `cron: can't open or create
  /var/run/crond.pid: Permission denied` is what the attempt looks like.

What to run instead -- appends the line and needs no editor:

```bash
( crontab -l 2>/dev/null; echo '* * * * * /usr/bin/flock -n /home/newfire_admin/newfire.lock /home/newfire_admin/newfire/deploy/serve.sh >> /home/newfire_admin/newfire-logs/newfire.log 2>&1' ) | crontab -
crontab -l                                       # confirm it registered
```

`crontab -e` opens the same list in an editor if you would rather paste it
there. Either way the entry lives in cron's own storage, not in a file you
manage.

While the server holds the lock each minute's attempt exits immediately. The
first minute after it dies -- crash, reboot, or a deliberate restart -- starts a
replacement. No `@reboot` entry is needed; this covers it.

**Confirm it came up**, and that the proxy reaches it. Cron fires at the top of
the minute, so give it up to 60 seconds before believing any of this:

```bash
pgrep -af "deploy/serve.py"
grep -c FAILED ~/newfire-logs/newfire.log     # on the VPS; must print 0
curl -sI http://127.0.0.1:8123/ | head -1     # on the VPS; expect 403
curl -sI -H 'X-Forwarded-For: 127.0.0.1' \
     http://127.0.0.1:8123/ | head -1         # on the VPS; expect 200
curl -sI https://newfire.music/ | head -1     # from anywhere; expect 200
tail -30 ~/newfire-logs/newfire.log           # on the VPS, when any of those fails
```

The two local curls differ only in a header, and that is the point: 403 without
it and 200 with it means the app is up *and* the guard is working. A 200 to the
bare request means the guard is not running -- see step 6, and treat it as
urgent.

A 503 from the proxy with nothing in `pgrep` means Apache is configured
correctly and the process is not running: the log has the reason.

A **404 from the app itself** -- port 8123 answering, but answering 404 --
means the opposite of what it looks like. py4web is healthy; the app failed to
import, so no routes were ever registered, and every path 404s as though the
site were merely empty. py4web says so once, at startup, and then never again:

```
[FAILED] loading _default (table "mb_label" already exists)
```

That is what `grep -c FAILED` is for. The traceback logged above that line names
the real fault, and in a first deploy it is almost always step 2 or step 3.

**6. Check the guard, then the cookie.** Both are `deploy/serve.py`'s doing, and
both are easier to test from your Mac than to reason about. `VPS-IP` is the
address the domain resolves to.

```bash
curl -sI https://newfire.music/ | head -1                 # expect 200
curl -sI --max-time 10 http://VPS-IP:8123/ | head -1      # expect 403
curl -sI https://newfire.music/auth/login | grep -i '^set-cookie.*session'
```

The first two are the guard seen from both sides: the site answers through the
proxy, and the same port answers 403 to anyone dialling the address directly.

**If the bare address returns a page instead of a 403, stop.** The whole site is
being served unencrypted next to the real one, and every session cookie issued
over it is exposed. Either the guard is off (`NEWFIRE_REQUIRE_PROXY`) or this
proxy does not send the headers `PROXY_HEADERS` in serve.py looks for. Read one
of Apache's forwarded requests in `~/newfire-logs/newfire.log` to see which
headers actually arrive, and widen that tuple to match.

The third should show `HttpOnly`, `SameSite=Lax` and `Secure` together, and
`Secure` is the one to actually look for. py4web takes it from the request
scheme, and behind TLS termination the app sees plain HTTP, so without
`trust_proxy` setting `X-Forwarded-Proto` the session cookie would go out
without it -- no error, no log line, just a cookie that will be sent over the
next plaintext request to the domain.

`trust_proxy` **overwrites** that header rather than deferring to an incoming
one, which is worth knowing when reading the output above: a `Secure` in that
line says the wrapper ran, not that anything upstream agreed. Overwriting is
the honest reading here because no plaintext request can reach the app to be
misdescribed -- the vhost answers port 80 with a 301 to https before proxying
anything, and the guard refuses whatever did not come through the proxy at all.
Confirm the first half of that if you have changed the domain's settings:

```bash
curl -sI http://newfire.music/ | head -1        # expect 301, not 200
```

A 200 there means plain HTTP is being served rather than redirected, and the
reasoning above no longer holds: fix the redirect in the panel.

### Pinning the proxy's address

`NEWFIRE_PROXY_IPS` is an optional tightening of the guard, off by default. The
guard as described above is a header check, and headers can be forged by anyone
willing to send an `X-Forwarded-For`. The connection's source address cannot be:
it belongs to a TCP handshake that completed, so a forged one never gets as far
as sending a request. Set the variable and both have to be right.

Find the address the proxy actually dials in from, on the VPS, while a request
is in flight:

```bash
curl -sI https://newfire.music/ >/dev/null &    # or just load the site
ss -tn '( sport = :8123 )'                      # on the VPS
```

The `Peer Address:Port` column is the proxy's source address. Take the address,
drop the port.

**Not from a log.** The app writes no access log -- Rocket3 logs request lines
at `INFO` and py4web leaves the root logger at `WARNING`, so
`~/newfire-logs/newfire.log` holds startup output and tracebacks and nothing per
request. Apache's own `~/logs/newfire.music/http/access.log` does exist, but it
records the *visitor's* address, not the address Apache then connects to the
backend from, so it is the wrong number however convenient it looks.

Then set it in `deploy/serve.sh`, which is where cron will actually see it, and
restart:

```sh
export NEWFIRE_PROXY_IPS="${NEWFIRE_PROXY_IPS:-203.0.113.10}"
```

```bash
pkill -f "deploy/serve.py"; sleep 5; pkill -9 -f "deploy/serve.py"
# wait for cron, then check both halves
grep 'newfire serving' ~/newfire-logs/newfire.log | tail -1   # names the allowlist
curl -sI https://newfire.music/ | head -1                     # expect 200
```

The startup line reads `(proxy required from 203.0.113.10)` when the variable
took effect, which is the only place the value is echoed back.

**A wrong value 403s every request**, including yours, which is why this is
opt-in and why the `curl` above matters. It is also why the address is worth
re-checking after DreamHost moves the site between servers: nothing warns you,
and the symptom is a site that has gone uniformly Forbidden. Backing out is
emptying the variable and restarting -- the guard returns to the header check,
which is where it started.

## Deploying an update

```bash
cd ~/newfire && git pull
~/newfire-venv/bin/pip install -U py4web  # only when it moved
pkill -f "deploy/serve.py"; sleep 5; pkill -9 -f "deploy/serve.py"
pgrep -af "deploy/serve.py" || echo stopped
```

**Send that kill from a shell on the VPS, or by pid.** `pkill -f
"deploy/serve.py"` run as a single `ssh` command matches the command line of
the remote shell running it, so the first `pkill` kills your own session and
the `-9` behind it never happens -- while the server, which ignored that same
SIGTERM, carries on serving the old code. The failure looks like success: ssh
returns quietly, having done nothing. `kill -9 <pid>` cannot shoot itself, and
`pgrep -af "serve[.]py"` is the form that does not match the shell asking.

There is no reload signal and no restart file: the process imported the old
code, so replacing it is the only way to pick up new code. Expect up to a
minute of downtime while cron notices, and note that killing it also kills any
sync that was running: `pkill -f deploy/serve.py` matches the forked children
too, since a fork keeps the parent's command line.

What becomes of a run killed that way depends on how far it got. One that had
not yet recorded a pid is returned to the queue on the next start. One that was
already running is marked `dead` instead -- its pid is gone and there is
nothing to return. A label sync lost that way is re-queued by the next visitor
to the label. A *periodic* run lost that way used to be the end of that task
for good, which made deploying during the nightly sweep a way to switch it off;
`resume_broken_periodic_chains` in `scheduling.py` now queues the successor
pydal does not. See failure mode 5 in that file.

**`SIGTERM` is not enough, and that is why the `-9` is there.** Rocket3 catches
it, stops accepting connections, and logs `Stopping Rocket3` -- then waits for
every non-daemon thread to finish before the process can exit. The scheduler is
one of those threads, running in this process by design, so the shutdown never
completes and the process stays alive holding the flock. Cron then has nothing
to do each minute, and the site keeps serving the code you were replacing.

That failure is silent from every angle: the log's last line is a shutdown that
looks successful, `crontab -l` is correct, and the only symptom is that your
change did not take effect. Hence the `pgrep` after the kill -- confirm it is
gone before waiting for cron, rather than discovering later that it never left.

**Then confirm the new process is new.** Cron fires at the top of the minute, so
give it up to 60 seconds, and check the age rather than the presence:

```bash
ps -o pid,etime,args -p $(pgrep -f "deploy/serve.py" | head -1)
grep -n FAILED ~/newfire-logs/newfire.log
curl -sI http://127.0.0.1:8123/ | head -1               # on the VPS; expect 403
curl -sI -H 'X-Forwarded-For: 127.0.0.1' \
     http://127.0.0.1:8123/ | head -1                   # on the VPS; expect 200
```

`ELAPSED` is the whole point of the first one. A pid proves something is
serving; only its age proves it is serving *this* code, because the process read
its modules at startup and `git pull` cannot reach into one already running. An
elapsed time older than the pull means the kill did not take: go back to the
`-9`, and this time wait for `stopped` to print before waiting on cron. That is
the one thing `pgrep` alone cannot show you, because the two outcomes look
identical -- a process is listed either way, whether the old one never left or a
new one replaced it.

**Count nothing in that log; compare line numbers.** `grep -c FAILED` belongs to
step 5 of the first deploy, where the log is empty and any hit is this deploy's.
Nothing rotates the file -- the crontab appends to it forever -- so on a server
with history the count carries every past failure along with it, the `table
"mb_label" already exists` residue a first deploy leaves included. So read the
line number instead: note where the last known `FAILED` sits, and a clean start
is one that adds nothing below it.

**When the change touched mail or TLS**, send yourself a message too, because
nothing above opens an SMTP socket and nothing above would notice if it failed:

```bash
~/newfire-venv/bin/python ~/newfire/scripts/send_test_email.py you@example.com
```

Put a real address in it. A domain with no MX record is accepted for relay and
bounced afterwards, so a placeholder proves the handshake, the login and the
relay, and then quietly never arrives.

### Shipping a re-seeded cache

`git pull` does not carry the cache. It is a gitignored build artifact, so when
`scripts/seed_labels.txt` grows the server keeps serving the old one until the
file itself is copied up. Rebuild it locally, ship it beside the live file, and
swap it in:

```bash
# local, against the mirror
export MB_DB_URI="postgres://musicbrainz:musicbrainz@your-mirror:5432/musicbrainz_db"
.venv/bin/python scripts/seed_cache.py --labels scripts/seed_labels.txt --out ./seed
rsync -avz seed/mbcache.db \
    newfire_admin@VPS-HOSTNAME:~/newfire/apps/newfire/databases/mbcache.db.new
```

```bash
# on the VPS
pkill -f "deploy/serve.py"; sleep 5; pkill -9 -f "deploy/serve.py"
pgrep -af "deploy/serve.py" && echo "STILL RUNNING -- stop here"
cd ~/newfire/apps/newfire/databases
rm -f mbcache.db-wal mbcache.db-shm
mv mbcache.db.new mbcache.db
```

The order is the whole procedure. **Copy alongside, then rename**, so the swap
is one atomic `mv` rather than a minute of rsync writing into a database the app
has open. **Kill first, and confirm it died** -- see the restart note above,
because a `pkill` that only logs `Stopping Rocket3` leaves the process holding
this database open, and the next three lines then edit files underneath it.
`-wal` and `-shm` belong to the file they were written against: applying the old
WAL to the new database is corruption rather than a stale read, and they can
only be removed once nothing holds the database open. Then leave it alone -- cron restarts the server within a minute, and that
minute is the entire downtime.

The `.table` files stay put, unlike the first deploy: the schema has not moved,
so the metadata already on the server still describes it. The exception is a
re-seed that follows a schema change, where the new database has columns the
server's metadata does not know about -- ship `seed/*.table` alongside
`mbcache.db.new` in that case, and move them into place in the same step.

A replaced cache is the mirror's view, so every label in it rolls back to
whatever the mirror last replicated, which for a typical mirror is months. That
is a regression, not a loss: `tracked_label` lives in `storage.db`, which none
of this touches, and the nightly sweep re-reads any followed label whose remote
count no longer matches its local one -- so followed labels are current again
within a day, and a seeded label nobody follows refreshes the first time someone
opens it.

### Importing found streaming links

`scripts/discovered_links.csv` is a reviewed set of Apple Music links for
releases MusicBrainz has no link for. Unlike the cache, `git pull` *does* carry
it -- it is committed for exactly this reason -- so a deploy brings the data up
with the code and the only remaining step is to load it:

```bash
# on the VPS, after the pull and restart above
cd ~/newfire
~/newfire-venv/bin/python scripts/import_discovered_links.py scripts/discovered_links.csv
```

The `discovered_link` table it writes into does not need creating by hand. The
restart runs `models.py`, which defines it through pydal's migrations, and the
script opens `storage.db` at the same URI and folder the app uses, so both write
the same `.table` metadata rather than each creating a table the other does not
know about.

**This one does not need the server stopped**, which is the opposite of the
re-seed above and worth being clear about why. A re-seed replaces the database
*file*, so anything holding it open is reading a file that no longer exists. This
writes *through* SQLite, a few hundred `INSERT OR IGNORE`s, which is the same
thing the scheduler does from inside the running process all day; WAL mode and
the busy timeout in `cache.apply_sqlite_pragmas` are there precisely so a writer
and the readers coexist.

Links whose release is not in the server's cache are skipped rather than
inserted, and the count printed at the end says how many. That is not a failure
and needs no action: the links are still recorded in `storage.db`, and every
later sync re-applies the whole set, so they appear on their own once the label
that carries them is synced.

**Re-run it after shipping a re-seeded cache.** A replaced `mbcache.db` is the
mirror's view and has none of the projection in it. `storage.db` still holds
every link, so the import is the cheap way to put them back -- or simply wait,
since the next sync of each label does the same thing.

## When DreamHost upgrades the OS

DreamHost upgrades the VPS's Ubuntu release on its own schedule, and nothing
warns you. In November 2026 it moved this host from 22.04 to 26.04, which
replaced Python 3.10 with 3.14 and removed 3.10 entirely. The site was down for
about seven and a half days before anyone noticed.

**What it looks like:**

- The domain answers **503**, and `pgrep -af "deploy/serve.py"` lists nothing.
- The log grows by one traceback a minute, every one of them this:

  ```
  ModuleNotFoundError: No module named 'py4web'
  ```

- `~/newfire-venv/bin/python -V` prints a version different from the `version`
  line in `~/newfire-venv/pyvenv.cfg`.

Cron is doing its job: it restarts the process every minute, and every start
fails at the first import. The packages are all still there, under
`lib/python3.<old>/site-packages`. The new interpreter just doesn't look there.

**Recovery.** You can't run the old environment's pip, because its interpreter
is gone. Read the installed versions off the `.dist-info` folder names instead,
then build a new environment beside the old one:

```bash
cd ~/newfire-venv/lib/python3.*/site-packages && for d in *.dist-info; do
  n=${d%.dist-info}; echo "${n%-*}==${n##*-}"
done | grep -viE '^(pip|setuptools|wheel)==' > ~/newfire-pins.txt; cd ~

mv ~/newfire-venv ~/newfire-venv.old      # keep it until the new one is proved
python3 -m venv ~/newfire-venv            # see step 1 if ensurepip is missing
~/newfire-venv/bin/pip install -U pip
~/newfire-venv/bin/pip install -r ~/newfire-pins.txt
```

Nothing needs killing first, because nothing is running. Cron picks up the new
environment within a minute. Then run the checks under "Deploying an update",
and send a test email, since `mailer.py`'s compatibility shim depends on the
Python version.

If a pinned package has no wheel for the new Python, bump just that package and
write down which one you changed. In the 3.10 → 3.14 move, all 31 installed at
their old versions.

**One error on the first start is expected:**

```
ERROR - scheduling.py:70 - scheduler step failed; retrying
...
ProcessLookupError: [Errno 3] No such process
```

pydal's scheduler tries to `SIGKILL` the pid of a run the dead process had
claimed. That pid no longer exists. The retry loop in `scheduling.py` absorbs
the error, and the next pass carries on normally. A second one isn't expected.

Delete `~/newfire-venv.old` once the site has been up for a day. It's useless
without its interpreter.

## Knowing when it breaks

The outage above lasted seven and a half days and ended because a friend
mentioned the site was down. Nothing on the box was broken in a way anything
would notice: cron restarted the server every minute exactly as instructed, the
server died at its first import every time, and cron has no opinion about
whether its child stays up. A supervisor that cannot tell success from failure
is a supervisor that will let this happen again.

`deploy/watchdog.py` closes that gap. It asks the site the same question a
visitor asks -- `GET https://newfire.music/`, expecting a 200 with the site's
title in it -- and mails a human when the answer changes.

**It runs on the system interpreter, out of the standard library, and imports
nothing of this app's.** That is the whole design, not an aesthetic: the failure
it exists to catch broke every import in the virtualenv, so a watchdog living in
that virtualenv would have been as dead as the app it was watching. It reads
`settings_private.py` as data rather than importing the app, which also keeps
the recipient address out of this public repository.

**1. Name a recipient.** In `apps/newfire/settings_private.py`:

```python
WATCHDOG_RECIPIENT = "you@example.com"
```

Three optional settings sit beside it: `WATCHDOG_URL` and `WATCHDOG_MARKER` if
the address or the title ever change, and `WATCHDOG_REMINDER_HOURS` (default
24) for how often a site that is *still* down says so again. Mail goes out
through the same mailbox as password resets, so there is no second credential
to keep working -- and `SMTP_SERVER`, `SMTP_SENDER` and `SMTP_LOGIN` must
already be set, or the watchdog exits 2 and tells you so.

**2. Prove the mail path before trusting it.** A watchdog that cannot send is
indistinguishable from one with nothing to report:

```bash
/usr/bin/python3 ~/newfire/deploy/watchdog.py --test-mail    # sends one message
/usr/bin/python3 ~/newfire/deploy/watchdog.py --once --verbose  # checks, prints, mails nothing new
```

`--test-mail` sends a message that contains the same diagnosis block a real
alert would, so you can see what one looks like while nothing is wrong.

**3. Install the crontab line.** Alongside the server's, not replacing it:

```bash
( crontab -l 2>/dev/null; echo '*/5 * * * * /usr/bin/python3 /home/newfire_admin/newfire/deploy/watchdog.py' ) | crontab -
crontab -l                                       # expect two lines now
```

Every five minutes, and `/usr/bin/python3` is deliberate -- do not "tidy" it
into `~/newfire-venv/bin/python`, which would reintroduce the dependency the
design is built to avoid. No `flock` and no redirect: a check finishes in
seconds, and the script keeps its own log at `~/newfire-logs/watchdog.log`.
A confirmed outage exits 1 but prints nothing, because cron mails you the
output of a failing command and a daily cron mail about a daily outage is how
alerts get filtered.

**What arrives.** One mail when it goes down, one a day while it stays down,
one when it comes back -- never one per check. The down mail carries the
diagnosis that took a week to find by hand:

- the Python-version mismatch above, named outright when the virtualenv's
  interpreter can no longer see its own `site-packages`
- whether anything accepts a connection on port 8123, which separates the app
  being dead from DreamHost's proxy being dead
- `pgrep -af deploy/serve.py`, and the tail of `~/newfire-logs/newfire.log`

What it thinks right now is one command, and the answer is a file you can
delete to reset it:

```bash
/usr/bin/python3 ~/newfire/deploy/watchdog.py --status
```

**What it does not cover.** The mail leaves *from the machine being watched*.
A dead app, a dead proxy, an expired certificate, a DNS failure -- all caught.
The VPS itself going away, losing its network, or DreamHost suspending the
account -- not caught, because nothing is left running to tell you.

So there is a second check, off this box: a cron job on a machine at home runs
the same five-minute check from outside and mails the same address. It lives in
a private infrastructure repo rather than this one, since it is about that
machine rather than about this app, and it holds its alert when it cannot reach
anything at all -- so a domestic internet outage does not read as a site
outage. **The useful consequence: an alert from the off-box check with no
matching alert from this one means the VPS itself is gone** -- dead host, lost
network, or a suspended account -- rather than the app being down. Check the
DreamHost panel before reaching for ssh.

`tests/test_watchdog.py` covers the part worth testing -- the alert policy,
driven through eight days of five-minute checks to prove an outage produces
nine mails rather than two thousand.

## Operating notes

- **Session secret.** `apps/.service/session.secret` is generated on first boot
  and is gitignored. It signs session cookies, so treat it as a credential: do
  not copy the development one up, and do not let it back into git. Replacing it
  logs everyone out and breaks nothing else.
- **The link sweep is capped per run.** `mb_find_links` makes at most
  `APPLE_MATCH_MAX_LOOKUPS` searches a week, three seconds apart, so a cold
  backlog is spread over several weeks rather than spent in one go against a
  free API. Releases it has already searched are remembered in `link_lookup` and
  skipped for `APPLE_MATCH_RECHECK_DAYS`, so a steady-state run costs about as
  many requests as there were new albums that week. `APPLE_MATCH_ENABLED = False`
  in `settings_private.py` turns it off entirely.
- **To see what the sweep has been adding**, dump the table rather than trusting
  it: `python scripts/import_discovered_links.py --export /tmp/links.csv` prints
  a count per `source`, and each weekly run stamps its own -- so a batch that
  looks wrong can be found and deleted by source in one statement.
- **Sync pickup takes up to ten seconds.** pydal's scheduler polls on a ten
  second `sleep_time`, so a label queued by a page view waits that long before
  its sync begins. Pages never block on it, so this is latency on a background
  job rather than on a request.
- **Task output goes to `/tmp/scheduler`** (pydal's default). Fine, but it is
  `/tmp` — do not expect yesterday's output to still be there.
- **Each periodic task must have exactly one standing run**, and the app now
  enforces that at every start rather than hoping for it -- see
  `ensure_one_standing_run` in `scheduling.py`, and failure mode 4 in that
  file's docstring for why. A surplus copy used to be permanent: pydal gives
  every completed periodic run a successor, so each extra renewed itself
  forever. From 2026-09-03 to 2026-11-15 the daily label check ran about 490
  times a day for that reason, each copy making its own rate-limited
  MusicBrainz requests, and nothing failed or logged a word about it. To check:

  ```bash
  sqlite3 ~/newfire/apps/newfire/databases/storage.db \
    "select name, status, count(*) from task_run
      where status in ('queued','assigned','running')
      group by name, status;"
  ```

  One `queued` row per periodic task (`mb_refresh_tracked`,
  `mb_cleanup_cache`, `mb_find_links`) is right; a count in the hundreds is
  the bug above, and restarting the server collapses it. `mb_sync_label` rows
  are label syncs rather than periodic work, so a few are normal and they
  clear themselves.
- **`task_run` is a log as well as a queue, and nothing prunes it.** A
  behaving deployment adds a handful of rows a day, so this is slow -- but the
  table reached 23,000 rows during the duplication above, and it lives in
  `storage.db`, the one file on the box that matters. Completed history is
  safe to drop; anything outstanding is not:

  ```bash
  sqlite3 ~/newfire/apps/newfire/databases/storage.db \
    "delete from task_run
      where status in ('completed','failed','dead','timeout','unknown')
        and completed_on < date('now', '-30 days');
     vacuum;"
  ```

  `vacuum` wants the write lock and rewrites the file, so run it when nothing
  is syncing rather than mid-crawl.

  **Those single quotes are load-bearing.** SQLite reads a double-quoted word
  as an identifier where a column of that name exists, and only falls back to
  treating it as a string when none does -- and `timeout` is a column on
  `task_run` as well as a status. So `status in ("timeout")` compares each
  row's status against its own timeout value, matches nothing, and says
  nothing: the rows you meant to delete simply stay, and the count that comes
  back looks like a successful prune. None of the other four words is a column
  name, so the one entry in that list that misbehaves is the one you would
  never think to check. The usual way to get there is rewriting the inner
  quotes to send the command through `ssh host "..."`; send it as `ssh host
  'bash -s' <<'EOF'` instead and the quoting arrives as written.
- **A periodic run that ends `dead` or `timeout` is renewed by this app, not
  by pydal.** pydal queues a periodic run's successor at the end of the child
  process, so a child that never gets there -- killed by a deploy, by the OOM
  killer, or by its own timeout -- queues nothing, and that task stops for
  good without logging a word. `resume_broken_periodic_chains` in
  `scheduling.py` notices and queues it, keeping the original hour rather than
  restarting the clock. To see whether it has had to:

  ```bash
  grep "never renewed" ~/newfire-logs/newfire.log
  ```

  A line there is the repair working, not a fault in itself. A run of them
  means something is killing children, and the first suspect is a restart
  during the nightly sweep. The eleven runs that ended this way between
  September and November 2026 cost nothing only because failure mode 4 had
  left hundreds of copies standing; with the one copy there should be, any of
  them would have been the end of the daily check.
- **The cache is disposable, `storage.db` is not.** `tracked_label` and
  `discovered_link` are the irreplaceable data on the box. Back that one file
  up; `mbcache.db` rebuilds from either source, and its found links rebuild from
  `storage.db`.
- **A mail failure is a 500, not a shrug.** py4web's Mailer re-raises whatever
  the SMTP conversation threw and auth does not catch it, so a wrong mailbox
  password turns the password reset form into an error page, with the reason in
  the web log. That is the configured case. With `SMTP_SERVER` unset there is no
  sender at all and auth prints the message it *would* have sent -- reset link
  included -- so a reset can still be rescued by hand out of the log.

## Before you announce it

- **Prove SMTP works before anyone needs it.** Mail is the one path nothing
  exercises until a stranger has locked themselves out, and every way it breaks
  is a setting: wrong port for the TLS mode, username shortened to the part
  before the @, a mailbox that was never created. Send yourself one message
  instead of finding out then.

  ```bash
  ~/newfire-venv/bin/python ~/newfire/scripts/send_test_email.py you@example.com
  ```

  It builds the sender exactly as the app does, prints the configuration with
  the password masked, and on failure names the likely cause rather than leaving
  you with an SMTP error code. One failure it will *not* report as a setting is
  `NameError: add_charset`: that is py4web 1.20260805.0, whose mailer dropped
  the `pydal._compat` star-import that supplied four names its `send()` still
  uses. Every send on that release fails before opening a socket, so it looks
  like a mailbox problem and is not one. The app repairs the module at import --
  see `restore_compat_names` in `apps/newfire/mailer.py` -- so a checkout newer
  than that is enough; there is nothing to pin and nothing to downgrade. The
  other failure that is not a mailbox setting is `SSLCertVerificationError`: the
  SMTP connection checks the server's certificate (see
  `install_certificate_verification` in `apps/newfire/mailer.py`), so the box
  needs a CA store. Any machine where the install steps above worked has one --
  `pip install` used it -- but a stripped image missing
  `ca-certificates` would send no mail, and the script names that rather than
  leaving you with an SSL error code. Accepted is not delivered, though: check the
  inbox, and its spam folder — mail from a domain that has never sent any is
  treated with suspicion for a while. If it lands in spam and stays there, that
  is an SPF/DKIM question for the DreamHost panel, not an app setting.

  Skipping SMTP entirely is still a defensible choice for a site this size — see
  the operating note on what unconfigured mail does — but then a forgotten
  password is a manual fix, so decide it rather than discover it.
- **Set the watchdog up, or decide not to.** Cron keeps the server running and
  tells nobody when it can't -- see "Knowing when it breaks". Installing it is a
  setting and a crontab line, and the alternative is finding out the way it was
  found out last time.
- **Registration is open** to anyone with the URL, with no email verification.
  That is the right default for this app, but it is a decision rather than an
  accident.
