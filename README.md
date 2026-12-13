# BABulletinBot v2

A Telegram bot for Bukit Arang Church. It reads the church Linktree and Google Drive folder, hands out the week's Sunday bulletin, the songbook and the sermon outline on request, and converts any of them into EPUB or KEPUB for e-readers.

## What it does

- Builds one command per Google Drive file on the Linktree (`/baptism_testimonies` on a baptism week, for example), so every command points at the current week's file. Bulletins all go through `/bulletin`: one bulletin is sent straight away, and when the church splits them by gathering the bot asks which one, with an "All of them" button.
- Refreshes those commands every Saturday night at 00:00 Singapore time (i.e. as Sunday begins). Nobody has to run `/refresh` on Sunday morning.
- Serves the songbook from Linktree and the sermon outline (PDF or Word) from the Drive folder. When the folder has a subfolder per gathering (`830/1045am`, `2pm`), `/outline` and `/outline_doc` ask which gathering, the same way `/bulletin` does.
- Converts PDFs and Word files to EPUB or KEPUB sized for a chosen Kobo, Kindle-class reader or phone. See [E-reader downloads](#e-reader-downloads).
- Answers fast. See [Speed](#speed).
- Forwards `/report` messages, error alerts and refresh summaries to the maintainer's chat. Replying to a forwarded report there sends the reply back to the person who reported it.
- Keeps a small database (`bulletin_cache/users.db`) of users, requests and files sent, for the maintainer's report (`/stats`, and automatically every Sunday at 21:00) and for messaging everyone (`/announce`).

## Commands

| Command | What you get |
| --- | --- |
| `/bulletin` | This week's bulletin PDF. If Linktree lists one per gathering, the bot asks which. |
| `/<linktree_item>` | Any other Google Drive file on Linktree, such as `/baptism_testimonies`. These come and go with Linktree. |
| `/songbook` | The Open Worship songbook PDF. |
| `/outline` | This week's sermon outline as PDF. If each gathering has its own, the bot asks which. |
| `/outline_doc` | The same, as Word. |
| `/ebook` | Pick a file, a device and a format; receive an EPUB or KEPUB. |
| `/report <note>` | Send a bug report to the maintainer. Without a note, the bot asks for one. The maintainer answers by replying to the report in the admin chat. |
| `/help` | What the bot does and how to use it. |
| `/refresh` | Maintainer only. Re-read Linktree now and rebuild the file commands. |
| `/stats` | Maintainer only. The report described under [Maintainer report](#maintainer-report). |
| `/announce <message>` | Maintainer only. Three confirmations before anything is sent: a button under the preview, then typing a sentence that names the number of recipients, then a final "Send" button. A wrong sentence cancels, and an unfinished draft expires after 10 minutes. Users who blocked the bot are skipped from then on. |

## Speed

- Many people are served at once; nobody waits behind someone else's slow file.
- Every file is resent by its Telegram file id after the first send, which takes well under a second. The ids are saved in `bulletin_cache/file_ids.json`, so they survive restarts. The first send goes by direct Drive link (Telegram fetches it) and falls back to download-and-upload if Telegram can't fetch the link.
- When several people ask for a file that isn't cached yet, it is fetched once and the rest get the cached copy.
- After each refresh, at startup, and on Sunday at 6, 7, 8, 9, 10 and 11am and 1pm, files that aren't cached yet are sent silently to the admin chat and deleted at once. That gives Telegram the file before anyone asks for it.
- The connection to Telegram is kept open, saving a TLS handshake (about 0.5 s from the Pi) on most replies.
- The outline folder listing is reused for a minute, and refreshed in the background for up to 15 minutes after that.
- Every command and button tap is logged with its duration, for example `/bulletin for user 123 took 412 ms`.

### Optional: local Bot API server

`api.telegram.org` is in Amsterdam, about 180 ms from the Pi, while this bot's home data centre is in Singapore, about 9 ms away. Running Telegram's Bot API server on the Pi (the `telegram-bot-api` service in `docker-compose.yml`) cuts out the trip to Europe on every call.

1. Get an API id and hash at https://my.telegram.org under "API development tools".
2. Add to `.env`: `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `COMPOSE_PROFILES=local-api` and `TELEGRAM_BOT_API_URL=http://telegram-bot-api:8081`.
3. Stop the bot, log it out of the cloud server once (`https://api.telegram.org/bot<token>/logOut`), then `docker compose up -d`.

To go back: remove `COMPOSE_PROFILES` and `TELEGRAM_BOT_API_URL` from `.env`, run `docker compose up -d --remove-orphans`, and stop `babulletinbot-api`. Telegram refuses the cloud server for 10 minutes after a logOut.

## Maintainer report

`/stats` (and an automatic message every Sunday at 21:00) shows:

1. Anything that needs attention: Sunday reach more than 30% below the usual, errors in more than 5% of requests, or slow replies.
2. The latest Sunday: how many people got a file, compared with the four Sundays before; how many got each file, split by gathering; and the busiest 20 minutes. Sundays before December 2026 only have command counts, so those show request totals instead.
3. People: how many of the previous Sunday's users came back, new users this week, active users, regulars who haven't been back for 3+ weeks, and how many can receive `/announce`.
4. Bot health over the last 7 days: requests and failures, median and 95th-percentile reply time, the slowest command, and the share of files resent from cache.

## E-reader downloads

Every PDF or Word file the bot sends has an "E-reader version" button under it. That button, or `/ebook`, runs three steps, each an inline keyboard that edits the same message:

1. File: any bulletin on Linktree, the songbook, or each gathering's sermon outline. The outline is converted from the Word file, which keeps headings, lists and verse numbers; the PDF is used only when the folder has no Word file.
2. Device: Kobo Clara BW, Clara Colour, Libra Colour, Sage, Elipsa 2E, a Kindle-class reader, or a phone. Images are resampled to that screen width and turned greyscale for black-and-white readers. The bot remembers the choice and offers it first next time.
3. Format, Kobo only: KEPUB for Kobo's own reader, or standard EPUB. Other devices skip this step and get EPUB.

Results are cached in `bulletin_cache/ebooks/` by source content, device and format, so each file is converted once per device per week. The warm-up (see [Speed](#speed)) converts this week's files ahead of time for every device and format someone has used in the last eight weeks, so a request is usually a resend in a fraction of a second. The last four readings of a file are kept in memory, so its EPUB and KEPUB, and devices with the same screen (Kindle and Kobo Clara BW), share one: reading a PDF and rendering its photos is most of a conversion. When a change to the converter should replace books already made, bump `CONVERTER_VERSION` in `app/services/ebook/convert.py`.

How the PDF reader works: PyMuPDF gives every text line with its font, size, weight and position. Lines are merged into paragraphs by proximity, headings are picked by size and weight relative to the body text, and the bulletin's label-and-body column layout is recognised and read in order. Hyperlinks and embedded images are kept; photos are stored as JPEG and logos, QR codes and text panels as PNG. Vertical gaps that outlines leave for handwritten notes become blank space of matching height. List numbers set in a hanging column ("1." left of a discussion question) are joined to their text, and verse numbers set in the margin become superscripts in their verse. A page with no extractable text (a scan, a flattened design) is rendered as an image so it is not lost. Word files go through mammoth, and runs of empty paragraphs are kept as note space. List numbers are written out as Word shows them ("2.", "b)", "iii."), read from the file's numbering definitions; left to mammoth, every note space would restart a list at 1 and sub-points would lose their letters. Legacy `.doc` files cannot be converted.

The device table, EPUB package layout and stylesheet are adapted from [KoboForge](https://github.com/AlphaeusNg/KoboForge) by Alphaeus Ng. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Setup

You need a bot token from [@BotFather](https://t.me/BotFather), Docker for deployment, and Python 3.10 with [uv](https://docs.astral.sh/uv/) for local runs.

```bash
git clone https://github.com/markusyeo/BABulletinBotV2
cd BABulletinBotV2
cp .env.example .env
```

Fill in `.env`:

| Variable | Required | Meaning |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | yes | Token from BotFather. |
| `LINKTREE_URL` | yes | The church Linktree, for example `https://linktr.ee/bukitarangchurch`. |
| `OUTLINE_FOLDER_URL` | yes | Google Drive folder that holds the sermon outlines, either directly or in one subfolder per gathering. |
| `ADMIN_CHAT_ID` | no | Your own chat with the bot. Receives `/report` messages, error alerts and weekly refresh summaries, and is the only chat allowed to run `/refresh`. Send the bot any message, then read the id from `getUpdates`, or set it after the first `/ebook` use from `bulletin_cache/bot_state.pickle`. |
| `TIMEZONE` | no | Zone for the weekly refresh. Default `Asia/Singapore`. |
| `AUTO_REFRESH_TIME` | no | Weekly refresh time as `HH:MM`, applied on Sunday. Default `00:00`. A failed run retries three times, ten minutes apart. |
| `EBOOK_AUTHOR` | no | Author written into generated EPUBs. Default `Bukit Arang Church`. |

## Run

Locally:

```bash
uv sync
uv run -m app.main
```

With Docker Compose:

```bash
docker compose up -d --build
docker compose logs -f
```

Docker restarts the containers after a crash or a reboot, and each has a health check: the bot is unhealthy once its 4-minute keep-alive call to Telegram has failed for 10 minutes, the Bot API server once its statistics page stops answering. Docker does not restart a container that is running but unhealthy, so a small watchdog (`babulletinbot-autoheal`) does that every 30 seconds. It acts only on containers labelled `babulletinbot.autoheal=true`, so the Pi's other containers are left alone, and it needs the Docker socket to do it. `docker logs babulletinbot-autoheal` lists every restart.

`bulletin_cache/` is mounted into the container and holds downloads, generated ebooks, saved Telegram file ids (`file_ids.json`), the per-user settings file and the database `users.db`. On first start the user table is seeded from the settings file, so people who used the bot before tracking existed can still be reached by `/announce`; they count as active once they use the bot again.

## Tests

```bash
uv run pytest
```

The tests build small PDFs on the fly, so they need no files from the church.
