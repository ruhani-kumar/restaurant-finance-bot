# Ask your restaurant's finances on Telegram

A Telegram bot for the owner or finance head of an 8-outlet restaurant chain. Ask a question by typing or voice note, in English or Hinglish. The answer is calculated from the sheet at that moment and sent back as a reply, with a PDF one tap away.

- **Demo video:** https://drive.google.com/file/d/1fZunVpNHS__m0o6zO8-HXgmR3cW2vF7V/view?usp=sharing
- **Try it:** https://t.me/oota_fin_bot (hosted on Render's free plan; the first reply after a quiet spell can take up to a minute)

## The main idea: the AI never does the maths

```
question or voice note
   → AI picks a calculation and its inputs        app/agent.py
   → tested Python calculates it from the sheet   app/metrics.py
   → AI explains the result in simple words
   → number guard checks every figure             app/guard.py
   → reply + source line + [Show source] [PDF]    app/bot.py
```

If the AI writes a figure that is not in a calculation result, the reply is stopped. The AI gets one chance to fix it. After that, the customer gets the plain calculated result instead.

## How I check the numbers

`python -m pytest` checks the bot against the workbook, reading the expected values directly from Excel rather than through the bot's own code:

- Sales for every outlet and channel, in every month, match the **Summary** tab.
- The balance and overdue amount of each unpaid vendor match the **Vendor payables** tab.
- Purchases, catering dues, short payouts and the closing bank balance match the **Summary** tab.
- Zomato's October payouts match both the payout sheet and the bank statement: **₹23,00,066.65**.
- For Swiggy and Zomato, in every month and at every outlet, sales + timing − fees − missing money equals cash received, with nothing left over.
- Vendor payments marked paid equal vendor payments in the bank: ₹65,81,937.80.
- Adding up the Excel rows cited under an answer gives the number in that answer.

`python -m app.check --ask` runs the questions from the brief through the live AI and checks the key figures in the replies.

**What the guard can't do:** it proves a figure came from a calculation, not that the words next to it are right. In testing, the AI once said September sales beat October's, with no figure to check. I tightened the instructions, but a wrong sentence is still possible. **Show source** lets a person check it in the sheet.

### What live testing caught

Scripted tests all passed before I connected a real AI. Real answers then showed faults I fixed, the first three with a test each:

- Asked "aur Swiggy ka?", a weaker model repeated Zomato's figures as Swiggy's. Figures from earlier replies no longer count, so every question needs its own calculation.
- A list of 41 vendors showed 5 and said "29 more". The bot now checks that the count adds up.
- After a blocked reply, the AI answered the previous question. The retry now repeats the question.
- Timing was listed as a cause of the Zomato gap when it made the gap smaller. The calculation now says which way it went.

## What I found in the data

| Finding | What the bot does |
|---|---|
| Two Zomato payouts due in October never arrived: Whitefield ₹63,764.27 and Malleshwaram ₹55,161.85 | Separates missing money from normal fees and timing |
| 7 payouts arrived short, by ₹15,710 in total | Lists them with the remark from the sheet |
| 40 invoice dates are text, in mixed formats | Reads them as day/month/year; all 40 agree with the due date and credit days |
| 30 bills spell the vendor's name differently, ignoring case and punctuation | Groups by vendor ID |
| Outlets appear as names, codes and misspellings | Maps them to the Outlets tab |
| 10 paid bills (₹4,63,576.80) have no payment reference | Flags them |
| 57 petty cash payments (₹27,780) have no bill | Flags them |

Send `/checks` to the bot to see this list. No row is dropped.

## Assumptions

- **"Today" is 30 November 2026**, the last day in the bank statement. "Last month" is November and "this week" is 1–7 December.
- **"Zomato paid us in October"** means money with a payout date in October, not payouts for October orders.
- **Sales** means net sales: after discounts, before GST. Swiggy and Zomato pay the 5% GST themselves, so it is not part of the payout.
- **Best outlet** means highest net sales. It is not profit, because much of the food is bought centrally.
- **Overdue** starts the day after the due date.
- **Cash after paying vendors** uses the closing bank balance. Upcoming rent and salaries are shown separately as estimates, copied from the same days last month.

## Extras

- Follow-ups remember the earlier question. `/new` starts fresh.
- The bot repeats what it heard in a voice note, so a misheard question is obvious.
- Four free AI models on two services (Gemini and Groq). If one fails or is slow, the next is asked too and the first answer wins. If all fail, common questions still get the plain calculation.
- Open-ended questions can use one read-only SQL query. SQLite blocks everything except reading.
- Each answer is logged with its calculations, time, tokens and guard result. `python -m app.store` prints a summary, and an admin chat can be alerted when an answer needs the fallback.

## Run it

Needs Python 3.11 or newer.

```
pip install -r requirements.txt
copy .env.example .env        # then add your keys
python -m app.check           # checks the keys
python -m app.bot
```

Keys: Gemini (aistudio.google.com), Groq (console.groq.com, also used for voice) and a Telegram token from @BotFather. Free tiers are enough for a demo.

To host it, use the `Dockerfile` on any service that keeps one instance running, and set the same keys there. Only one copy of the bot can run at a time. Mount a disk at `/app/var` to keep conversation memory and logs across restarts.

The live bot runs on Render's free plan from this `Dockerfile`. Render puts free services to sleep after 15 minutes without web traffic, so an UptimeRobot check every 5 minutes keeps it awake. The free plan has no disk, so conversation memory and logs reset when Render restarts the bot.

## Privacy

The data here is dummy data. Free AI tiers may use what they receive to improve their products, so real customer data should go through a paid plan. Set `ALLOWED_CHAT_IDS` to limit who can use the bot. Logs store a short hash instead of the Telegram ID, but they do include the questions.


## How I used AI tools

I refined the plan and built this with Claude Code, an AI coding assistant. It wrote most of the code and tests. I directed the work and checked the results:

- **Approach:** I went through the brief with it, came up with the plan and refined it with Claude Code, and chose Telegram and free AI models so the bot costs nothing to run.
- **Accounts and keys:** I set up the Gemini, Groq and Telegram accounts.
- **Testing:** I tested the bot on my phone with typed questions, follow-ups, the Show source and PDF buttons, and a voice note. My test showed that a Hinglish follow-up got an English reply, which led to a fix.
- **Publishing:** I published the repo, hosted the bot and recorded the demo.

The numbers don't depend on trusting generated code. The tests compare every key figure with the workbook itself.
