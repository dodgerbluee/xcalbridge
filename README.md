# xCalBridge

xCalBridge turns sports schedules (Excel, CSV and PDF) into calendar feeds that Apple Calendar, Google Calendar and other apps can subscribe to.

![The list of calendars](docs/screenshot.png)

## What it does

- Reads a schedule from an uploaded file or a link, and finds the date, time and place columns by itself.
- Shows the events before you save, so you can correct or remove some.
- Gives each calendar a feed address such as `/feeds/billy_football_spring_27.ics`. The address never changes, even if you rename the calendar.
- Reads links again on a schedule. Events you edited from an uploaded file stay as you left them.
- Looks up street addresses with OpenStreetMap, and can ask your own Ollama server which column is which. Both are optional.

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

`TIMEZONE` and `SYNC_INTERVAL_HOURS` set the starting values on the first run. After that, change them in **Settings**. `DATA_DIR` moves the data folder.

## First run

Open <http://localhost:8080> and create the admin account. Do this before you let others reach the app, because the first person to open it can claim it. The admin adds more people under **Admin > Users**.

**Calendar feeds never ask for a sign-in**, because calendar apps cannot answer one. Anyone who knows a feed address can read that calendar.

If you use a reverse proxy, let it set `X-Forwarded-Proto`, so the sign-in cookie is only sent over HTTPS.

If an admin forgets their password:

```bash
docker exec -it xcalbridge python manage.py reset-password USERNAME
```

### Links to your own network

A new install only opens schedule links on the internet. To use a file on another device at home, turn on **Settings > Calendars > Links to your own network**.

## Back up and upgrade

Everything is in the `/data` volume: `db.sqlite`, `feeds/`, `uploads/` and `venue_cache.json`. Stop the container before you copy it, or the copy may miss recent changes.

To upgrade, pull the new image and start it with the same volume. An upgrade that changes the database first saves a copy beside it, such as `db.sqlite.before-v1`. To go back, stop the app, delete `db.sqlite`, `db.sqlite-wal` and `db.sqlite-shm`, rename the copy to `db.sqlite` and start the earlier version.

### Upgrading from a version without accounts

- Nothing is locked. The app stays open until you choose **Create admin account**. Feed addresses keep working before and after.
- Once an admin exists, scripts that call `/api` must send that username and password as HTTP Basic sign-in.
- The app no longer runs as root. On start, the container gives user 10001 ownership of everything in `/data`, so use a folder that holds nothing else. If the storage does not allow that, the app keeps running as root and says so in its log.

## API

| Method   | Address                  | What it does       |
|----------|--------------------------|--------------------|
| `GET`    | `/feeds/{name}.ics`      | Calendar feed, open to everyone |
| `GET`    | `/api/sources`           | List calendars     |
| `POST`   | `/api/sources`           | Add a calendar     |
| `PUT`    | `/api/sources/{id}`      | Change a calendar  |
| `DELETE` | `/api/sources/{id}`      | Delete a calendar  |
| `POST`   | `/api/sources/{id}/sync` | Sync a calendar    |
| `GET`    | `/healthz`               | Health and version, open to everyone |

```bash
curl -u USERNAME:PASSWORD http://localhost:8080/api/sources
```

## Development

Needs Python 3.12, and Tesseract to read scanned PDFs.

```bash
pip install -r requirements-dev.txt
uvicorn main:app --port 8080 --reload

ruff check .
mypy main.py manage.py tests
python -m unittest discover -s tests
```

It is a FastAPI app with server-rendered pages, a small script in `static/app.js` and SQLite. Build an image that shows a release number with `docker build --build-arg VERSION=1.2.3 .`; without it, the menu shows `dev`.

GitHub Actions tests every pull request. Each merge to `main` publishes the image as `dev`. The "Promote to latest" workflow turns `dev` into a numbered release and `latest`.

## License

[PolyForm Noncommercial 1.0.0](LICENSE). Free to use, change and share for noncommercial purposes. Bundled files keep their own licences, listed in [NOTICE](NOTICE).
