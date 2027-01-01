# xCalBridge

<picture><source media="(prefers-color-scheme: dark)" srcset="static/logo-dark.svg"><img src="static/logo-light.svg" alt="" width="320"></picture>

xCalBridge turns sports schedules (Excel, CSV and PDF) into calendar feeds that Apple Calendar, Google Calendar and other apps can subscribe to.

![The list of calendars](docs/screenshot.png)

## What it does

- Reads a schedule from an uploaded file or a link, and finds the date, time and place columns by itself.
- Shows the events before you save, so you can correct or remove some.
- Gives each calendar a feed address such as `/feeds/billy_football_spring_27.ics`. The address never changes, even if you rename the calendar.
- Reads links again on a schedule. Events you edited from an uploaded file stay as you left them.
- Looks up street addresses with OpenStreetMap, and can ask your own Ollama server which column is which. Both are optional.
- Uses your own list of known places first. An admin enters it under **Settings > Calendars**.

### Schedules it reads

| Source Type    | Input                          | Example                                    |
|---------------|-------------------------------|--------------------------------------------|
| Excel upload  | `.xlsx` file upload           | Schedule downloaded from GotSport          |
| CSV upload    | `.csv` file upload            | Exported schedule from TeamSideline        |
| Excel link    | Direct link to `.xlsx` file   | `https://example.com/schedule.xlsx`        |
| CSV link      | Direct link to `.csv` file    | `https://example.com/schedule.csv`         |
| PDF upload    | `.pdf` file upload            | i9 Sports schedule, also when scanned      |
| PDF link      | Direct link to `.pdf` file    | `https://example.com/schedule.pdf`         |

### Columns

The app auto-detects common column names. You can also manually map columns:

| Calendar Field | Common Column Names Detected              |
|---------------|-------------------------------------------|
| Event Name    | Title, Event, Game, Match, Opponent       |
| Date          | Date, Game Date, Event Date               |
| Start Time    | Start Time, Time, Game Time, Kickoff      |
| End Time      | End Time, Finish                          |
| Location      | Location, Venue, Field, Stadium, Facility |
| Description   | Description, Notes, Details, Comments     |

## Install

Paste this into Portainer, or save it as `docker-compose.yml` and run `docker compose up -d`:

```yaml
services:
  xcalbridge:
    image: ghcr.io/dodgerbluee/xcalbridge:latest
    container_name: xcalbridge
    restart: unless-stopped
    ports:
      - "8080:8080"
    volumes:
      - xcalbridge-data:/data
    environment:
      - TIMEZONE=America/Chicago

volumes:
  xcalbridge-data:
```

`TIMEZONE` and `SYNC_INTERVAL_HOURS` set the starting values on the first run. After that, an admin changes them under **Settings > Calendars**. `DATA_DIR` moves the data folder. `TRUSTED_PROXIES` is explained under [Reverse proxy](#reverse-proxy).

## First run

Open <http://localhost:8080> and create the admin account. This needs the **setup code** from the app's log, so nobody else can claim the app first:

```bash
docker logs xcalbridge 2>&1 | grep "setup code"
```

Each start prints a new code until there is an admin. The admin adds more people under **Admin > Users**, or sends them an invite link that works once, for 7 days. Making someone an admin and setting someone's password ask for the admin's own password.

### Private calendars and sharing

Each calendar belongs to the account that added it. Nobody else sees it here, not even an admin. To share one, press **Share** and enter the username of someone who has an account:

- **Can view**: they see the events and the feed address.
- **Can edit**: they can also change and sync it. Only the owner can share or delete it.

An account that still has calendars is never deleted with them. The admin chooses who gets them.

**Calendar feeds never ask for a sign-in**, because calendar apps cannot answer one. Anyone who knows or guesses a feed address can read that calendar. The address is made from the name, sport, season and year, so it is not a secret.

### If nobody can sign in

```bash
docker exec xcalbridge python manage.py list-users
docker exec -it xcalbridge python manage.py reset-password USERNAME
```

The first command shows who has an account and who is an admin. The second sets a new password and lets that person in again, even if the account was disabled.

### Logs

**Admin > Logs** shows sign-ins, changes, refused requests and errors since the app started, with who caused them. What is in a schedule stays out of it. The container writes the same and more to its own log, as one line of JSON each.

### Reverse proxy

Let the proxy set `X-Forwarded-Proto`, so the sign-in cookie is only sent over HTTPS. Let it also pass on the `Host` header, or set `X-Forwarded-Host`: the app compares it with the address in the browser, and refuses changes from any other.

The app slows down password guessing: 10 wrong passwords for one account from one address, or 100 from one address for any accounts, block that address for 15 minutes. Three passwords are checked at a time and 20 more wait; beyond that the answer is `429`. A browser that signed in to an account in the last 90 days, with its current password, has its own limit, so a stranger cannot keep its owner out. Such browsers share 30 wrong passwords per account. Behind a proxy, everyone seems to come from the proxy's address. Set `TRUSTED_PROXIES` to that address, so the app uses the visitor's own address from `X-Forwarded-For`:

```yaml
    environment:
      - TRUSTED_PROXIES=172.18.0.2
```

It takes addresses and ranges such as `172.18.0.0/16`, separated by commas. It is empty by default, because anyone can send that header. List only proxies, and only if people cannot reach the app around them. The app logs a warning when a proxy it does not know passes requests on.

### Single sign-on

An admin can add any number of OpenID Connect providers, such as Authentik, under **Admin > Sign-in**. Copy the callback address from there to each provider; it is the same for all of them. In Authentik, also choose a signing key.

- Passwords keep working beside it.
- When someone's username at the provider already has an account here, the app asks for that account's password once and connects the two. It never adds a second account beside it. People can also connect one or more providers under **Settings > Account**.
- People have to open the app at the address under **Admin > Sign-in > Address of this app**. If you move the app to another address, change it there and enter the new callback address at every provider.
- Removing a provider deletes everyone's connection to it. Their accounts and passwords stay. Adding it again connects nobody. To pause a provider, turn it off.
- Someone who got a second account from an earlier version: delete that one under **Admin > Users**, then sign in with the provider again and enter the password of the first.
- The provider's address must start with `https://`. If its certificate comes from your own authority, mount that certificate and set `SSL_CERT_FILE` to a file that holds it.

### Move to another server

**Settings > Your data** exports your own calendars with their events to one file, and imports such a file. Whoever imports it owns the calendars, and has to share them again. Feed addresses stay the same. Uploaded schedule files are not in it.

### Links to your own network

A new install only opens schedule links on the internet. To use a file on another device at home, turn on **Settings > Calendars > Links to your own network**.

## Back up and upgrade

Everything is in the `/data` volume: `db.sqlite`, `feeds/`, `uploads/`, `venue_cache.json` and, with single sign-on, `secret.key`, which encrypts the client secret. Stop the container before you copy it, or the copy may miss recent changes.

To upgrade, pull the new image and start it with the same volume. An upgrade that changes the database first saves a copy beside it, such as `db.sqlite.before-v4`. To go back, stop the app, delete `db.sqlite`, `db.sqlite-wal` and `db.sqlite-shm`, rename the copy to `db.sqlite` and start the earlier version.

### Upgrading from a version where everyone saw every calendar

All calendars go to the admin who was added first and is not disabled. Others see them once that admin shares them. Feed addresses keep working.

### Upgrading from a version without accounts

- Nothing is locked. The app stays open until you choose **Create admin account**. The calendars then belong to that admin. Feed addresses keep working before and after.
- To create the admin, enter the setup code from the log: `docker logs xcalbridge 2>&1 | grep "setup code"`. Someone who can only open the page cannot take over the app and lock you out.
- If you ever cannot sign in, `docker exec xcalbridge python manage.py list-users` shows the accounts, and `docker exec -it xcalbridge python manage.py reset-password USERNAME` sets a new password.
- Once an admin exists, scripts that call `/api` must send that username and password as HTTP Basic sign-in.
- The app no longer runs as root. On start, the container gives user 10001 the app's own files in `/data` that belong to root, and leaves everything else in that folder as it is. `/data`, `/data/feeds` and `/data/uploads` may be links to other mounted folders. No other link is followed. If user 10001 still cannot use one of those files, for example because it belongs to someone else, the app keeps running as root and says so in its log.
- A container with `cap_drop: ALL` cannot change owners. It works with a new folder and with one from an earlier version. If the folder was already handed over, the app does not start and its log says why. Add `user: "10001:10001"` to the service. Do not add it before the first start with a new folder, unless user 10001 may write there.
- Schedule links no longer go through a proxy set with `HTTPS_PROXY` or `HTTP_PROXY`, because the app checks each address itself before it connects.

## API

| Method   | Address                  | What it does       |
|----------|--------------------------|--------------------|
| `GET`    | `/feeds/{name}.ics`      | Calendar feed, open to everyone |
| `GET`    | `/api/sources`           | List your calendars and those shared with you |
| `POST`   | `/api/sources`           | Add a calendar     |
| `PUT`    | `/api/sources/{id}`      | Change a calendar  |
| `DELETE` | `/api/sources/{id}`      | Delete a calendar  |
| `POST`   | `/api/sources/{id}/sync` | Sync a calendar    |
| `GET`    | `/healthz`               | Health and version, open to everyone |

The app's own page at `/docs` lists every address with its fields.

```bash
curl -u USERNAME:PASSWORD http://localhost:8080/api/sources
```

## Development

Needs Python 3.12 or newer, and Tesseract to read scanned PDFs.

```bash
pip install -r requirements-dev.txt
uvicorn main:app --port 8080 --reload

ruff check .
mypy main.py manage.py tests
python -m unittest discover -s tests

# The pages in a real browser
pip install -r requirements-browser.txt
playwright install chromium
python -m unittest discover -s browser_tests -t .
```

It is a FastAPI app with server-rendered pages, a small script in `static/app.js` and SQLite. Build an image that shows a release number with `docker build --build-arg VERSION=1.2.3 .`; without it, the menu shows `dev`.

GitHub Actions tests every pull request. Each merge to `main` publishes the image as `dev`. The "Promote to latest" workflow turns `dev` into a numbered release and `latest`.

## License

[PolyForm Noncommercial 1.0.0](LICENSE). Free to use, change and share for noncommercial purposes. Bundled files keep their own licences, listed in [NOTICE](NOTICE).
