# Mercury bots

Bots are Hermes profiles that work on their own, on a schedule, on Mercury's Railway
server. Admins manage them at `/bots` (the **Bots** link in the `/ask` top bar).

- **AI task bots** run tasks you describe ("every weekday at 8am, count yesterday's
  signups by county") with the same Databricks access as staff chat, and nothing else:
  no web, terminal, files, memory or scheduling of their own. Each run's final answer
  is saved and shown on the bot's page.
- **Basecamp bots** are the `basecamp-bot` project (`bots/bcbot`, MIT, vendored with
  the Surus changes): a check every minute reads what's new for the bot's Basecamp
  user, drafts replies with the model in its `config.toml`, posts each draft as a card
  in its approval chat, and posts a reply only after an approver answers `send N`.

## How it works

- A bot is a Hermes profile (`HERMES_HOME/profiles/<id>`) plus Mercury's folder for it
  (`MERCURY_DIR/bots/<id>`: `bot.json`, and for Basecamp bots `config.toml`,
  `credentials.json`, bcbot's `state.db` and `activity.jsonl`).
- Its work is ordinary Hermes cron jobs named `[bot:<id>] <task>`, the convention of
  Hermes' desktop app. The gateway Mercury runs ticks every profile's jobs, so the
  bots run inside Mercury's one container; they also appear on the Hermes dashboard's
  Cron page. Mercury changes jobs through the dashboard's cron API and reads their
  state and results from the volume.
- A Basecamp bot's job is a no-agent script, `bots/basecamp_tick.py`, which Mercury
  copies into the profile's `scripts/` with the bot's paths filled in.
- Mercury re-applies every bot's profile settings on each start and after each Setup
  save: the model, the toolsets, `SOUL.md`, the OpenRouter key copied from Setup, the
  time zone (`BOTS_TIMEZONE`, default `America/Chicago`), a 30-minute limit per
  scripted run, and the last 200 results kept per job.
- AI task bots' model calls are logged to `universal.logging.chatbot_*` like chat
  turns, with the bot's id as the prompt name and `bot:<id>` as the email.

## Moving a Basecamp bot from a computer to Mercury

1. Pause or delete its old schedule first (a Hermes cron job, Task Scheduler entry or
   crontab), so the two copies never answer the same message.
2. On `/bots`: **New bot**, then **Basecamp bot**, with the same name.
3. Upload its `credentials.json` and load its `config.toml`, both from
   `~/.config/basecamp-bot/` (or `~/.config/basecamp-bot/<bot>/`) on the old computer.
   Mercury points the file paths at the bot's own folder. Then use **Check sign-in**.
4. The check starts within a minute. It starts with a fresh queue: the first check
   only records what's already there, so nothing old is drafted, and its draft
   numbers start again at 1.
