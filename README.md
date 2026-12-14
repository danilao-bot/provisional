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
4. **Run it on a server (always on, instant replies).** It runs on the EC2 instance as the
   `radar` systemd service (`python -m radar serve`). That service answers Telegram instantly,
   runs discovery at 06:00 Lagos time and sends the weekly report on Sunday at 18:00.
   - First install on the server: copy `.env` to `~/provisional/.env`, then run `bash deploy/setup.sh`.
   - Updates: every push to `main` runs `.github/workflows/deploy.yml`, which tests the code, then
     SSHes in and runs `deploy/setup.sh`. That needs the repo secrets `VM_HOST`, `VM_USER`, `VM_SSH_KEY`
     and `VM_KNOWN_HOSTS`.
   - Logs: `sudo journalctl -u radar -f` on the server.
   - Backup without a server: run the "radar (backup runner)" workflow manually from the Actions
     tab (it needs the `ANTHROPIC_API_KEY`, `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` secrets).
     Don't run it while the server is up: Telegram allows one bot connection at a time.

## Talking to it

No commands needed. Talk normally, or use the menu under the message box
(🎯 Today · ⏰ Deadlines · 📋 My applications · 🔎 Search · 📄 Docs · 📊 Progress):

```
"good morning"                      → greeting, what's closing soon, how many open
"what's due this week?"             → deadlines with the documents you're still missing
"show me scholarships"              → browse by type (internships, grants, hackathons, research…)
"find fully funded MSc in Germany"  → live web search, results come back in a minute or two
"shortlist the first one"           → remembers what it just showed you
"working on the DAAD one"           → fuzzy matching: names, acronyms, #numbers, "it"
"I applied to DAAD"                 → counts toward your monthly goal, offers a 3-week follow-up
"I got accepted into MLH" / "I was rejected from X" → logs wins, asks what you'd do differently
"my SOP is done" / "is my CV ready?" → document tracker
"I shipped the Alcademia beta"      → saved to your growth ledger
"how am I doing?" · "how much have I spent?" · "help"
```

It's all rules (regex intents, fuzzy name matching and short-term memory) in `radar/converse.py`.
No AI is used for chatting; only web search and evaluation use Claude.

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
