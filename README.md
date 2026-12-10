# Retrack

Retrack checks a music catalog against **The MLC** (the US body that pays streaming mechanical royalties) and finds the songs that aren't properly registered, so the money stops sitting unclaimed. It tells you what's wrong with each song and gives you the files to fix it yourself.

## Who it's for

Small indie labels, artist managers, producers and publishers who have a catalog spreadsheet and no time to check every song in The MLC Portal by hand.

## How it works

1. **Upload** your spreadsheet as it is: a `.csv` or `.xlsx` from DistroKid, TuneCore or your own sheet. Retrack shows which column it read as the title, artist, ISRC and writers, and you correct it if needed.
2. **Free check.** Every song is looked up at The MLC by its ISRC (no AI is used) and comes back as:

   | | Meaning |
   |---|---|
   | 🔴 Red | The MLC has no record of the recording, or it isn't linked to a song. Money is probably stuck. |
   | 🟡 Yellow | The song is there, but shares don't add up to 100%, nobody's collecting, or writers are missing. |
   | 🟢 Green | Registered, fully claimed, writers match. |

3. **Pay for fixes.** Tick the songs you want fixed, and add either optional extra check if it helps (see pricing below). You confirm that you reviewed the data and control the shares, then pay once on Stripe's checkout page.
4. **Fix page.** Each paid song is grouped by what to do (Register, Link or Claim), with what Retrack filled in, the fields you must fill in yourself, short steps, and a spreadsheet to download. Where it applies, you also get the file in The MLC's own format. Retrack never submits anything for you.

## Pricing

- **The check is free.** Every song is checked at The MLC, with no AI and no charge.
- **$5 per song you want fixed**, the same price whatever the colour.
- **Two optional add-ons, $2 each per order** (not per song), off unless you tick them:
  - *AI search* works out whether each red song needs registering or only linking. It's offered when a song you ticked is red.
  - *Smart names* checks writer names that don't match exactly. It's offered when a song you ticked has a writer missing at The MLC.

You see the whole price before paying, one part per line (4 songs × $5.00 = $20.00, AI search $2.00, Total $22.00), and pay once for the order. An add-on covers the songs in its order: if you order more songs later, tick it again for those (another $2). If you skipped AI search, you can still add it on the fix page for $2. Nothing in an order is charged twice.

## Privacy and your data

- **Your file stays on the computer running Retrack** (for the hosted test version, Retrack's server, not your computer). It's deleted after 60 minutes, when you press *Delete my files now*, or when Retrack stops.
- **Only what's needed goes to The MLC:** the ISRCs and MLC song codes, never the whole file.
- **The AI is opt-in and runs only after checkout.** The free check never uses it. If you buy Smart names or AI search, only the titles and writer names of the songs you pay for are sent. ISRCs, audio and money figures never are.
- **Retrack never sees your card.** Stripe's own page takes it.
- **No audio, no training.** Retrack never touches your recordings and never learns from your catalog.
- Retrack never logs into your MLC Portal and never asks for your Portal password.

## Not affiliated with The MLC

Retrack is not affiliated with or endorsed by The MLC. Data comes from The MLC’s Public Search API and may not reflect actual copyright ownership. You are responsible for reviewing all data before uploading.

## Status

**In testing.** Retrack runs locally, payments use Stripe test mode, and the price is a placeholder. An invite-only test version can run on Render for outside testers (files on Retrack's server, deleted within 60 minutes); it isn't a public service yet.

## For developers

- [docs/SETUP.md](docs/SETUP.md): install, `.env`, Stripe test keys, webhooks, MLC API access, hosting on Render
- [docs/CLI.md](docs/CLI.md): the command line: `import`, `--ai-search`, `--fix`, the HTML report, the CSV format
- [docs/HOW_IT_WORKS.md](docs/HOW_IT_WORKS.md): the web app step by step, architecture, AI costs, known limits, roadmap

Quick start with sample data (nothing leaves your computer):

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m retrack.web --mock
```

Run the tests with `pytest`. They never read your `.env` and never call Stripe or the AI service.
