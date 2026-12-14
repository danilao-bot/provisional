# Opportunity Radar

A personal opportunity radar that runs every day without a server. It **searches the live web**
the way a person would (official sites, government pages, universities, companies, aggregators)
and also reads opportunity feeds. It then uses Claude to screen and evaluate each item against
your profile, and sends you a Telegram digest. Use the bot to track what you apply to, and to keep a growth journal.

```
live web search (6 themes) + feeds ─► dedupe ─► AI triage (title+summary, batched)
                              └─► AI evaluation (full page): eligibility, deadline, value, fit score, reasons
                                   └─► Telegram: urgent alerts · daily digest (top 3, varied) · reminders
watched pages ─► change detected ─► AI: "did a new round open?" ─► Telegram
you ─► Telegram commands ─► tracker (shortlisted → preparing → applied → outcome) + journal
Sunday ─► weekly report + check-in prompt
```

## Setup (about 15 minutes)

1. **Telegram bot.** In Telegram, message **@BotFather**, send `/newbot` and copy the token.
   Then send your new bot any message (e.g. `hi`).
2. **Claude API key.** Create one at https://platform.claude.com (Settings → API keys) and add credit.
3. **Local test** (from this folder):
   ```
   python -m venv .venv
   .venv\Scripts\pip install -r requirements.txt
   copy .env.example .env        # fill in ANTHROPIC_API_KEY and TELEGRAM_BOT_TOKEN
   .venv\Scripts\python -m radar whoami     # prints your chat id → put it in .env as TELEGRAM_CHAT_ID
   .venv\Scripts\python -m radar dry-run    # see what it finds, sends nothing
   .venv\Scripts\python -m radar daily      # full run, sends your first digest
   ```
4. **Run it every day automatically.** Push this folder to a **private** GitHub repo. In the repo,
   go to Settings → Secrets and variables → Actions and add the secrets `ANTHROPIC_API_KEY`,
   `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. The workflow then runs:
   - daily discovery at 06:00 Lagos time
   - Telegram commands every hour
   - the weekly report on Sunday at 18:00
   - "Run workflow" in the Actions tab runs discovery on demand

   The database (`data/radar.db`) is committed back to the repo after each run. Keep the repo private.

## Daily use

Every card has buttons: **⭐ Shortlist · ✖ Skip · 🔗 Open · 👍 · 👎 · 📅 Add to calendar**.
Each card also shows which of your documents that kind of application needs and which you
haven't finished. You can also type commands (items are numbered, e.g. `#12`):

| Command | What it does |
| --- | --- |
| `/short 12` | Pursue it. Turns on reminders at 30/14/7/3/1 days |
| `/prep 12` → `/applied 12` → `/result 12 accepted` | Move it through the pipeline |
| `/skip 12` | Not interested |
| `/good 12` / `/bad 12` | Teach the ranking your taste. Recent ratings go into every evaluation |
| `/search fully funded MSc AI Germany` | Search the web right now and get evaluated results |
| `/top`, `/list`, `/info 12`, `/mine`, `/deadlines` | Browse |
| `/watch URL Name` | Watch a page for a programme's next round (e.g. the S-VCG page) |
| `/docs`, `/ready sop`, `/notready sop` | Track your CV, SOP, references, transcript… (edit the list in `config/documents.yaml`) |
| `/cost` | Estimated API spending today, this week, this month |
| `/log …`, `/win …` | Growth ledger. Any plain message is saved to your journal too |

Commands and button taps are answered within the hour (on the next hourly run), not instantly.
The Sunday report shows a progress bar toward your monthly application goal
(`monthly_application_goal` in `config/profile.yaml`), your check-in streak and what you spent.

## Tuning

- **Your profile**: `config/profile.yaml`. Plain English, and the AI reads all of it.
- **Search themes and sources**: `config/sources.yaml`. Edit the search themes in plain English
  and add any RSS feed without code changes.
- **Search cost**: about $0.01 per web search. 6 themes × 5 searches is roughly $9/month,
  plus model tokens. Lower `max_searches_per_theme` or remove themes to spend less.
- **Model**: set the repo variable `RADAR_MODEL`. The default is `claude-opus-5-5` (best judgement).
  `claude-haiku-5-5` costs roughly 40× less.
- **Cost cap**: `RADAR_MAX_EVALS` (default 40) limits full evaluations per run.
