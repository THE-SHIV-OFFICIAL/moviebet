# AMAMAA9 Combined Bot (Main Bot + Bot 2 Indexer)

Is **1 hi zip** mein dono bots ka feature hai:
- **Main Bot (`bot.py`):** Saare commands receive karta hai — Movie provide & search (TMDB autocorrect), Broadcast (auto-resume), API Plan Buy / Keys (`plugins/api_plans.py`), aur Index commands (`/setskip`, forward link, `/index_status`, `/autoindex`).
- **Bot 2 Indexer (`indexer_worker.py`):** Isi zip mein included hai. Agar chaho to same Railway project mein dusra process `python3 indexer_worker.py` (with `INDEXER_BOT_TOKEN`) chala sakte ho (`REMOTE_INDEXER=True` set karke), ya default `REMOTE_INDEXER=False` rakho to `bot.py` akela sab handle karega.

**API delivery (`amamaa9-api.zip`)** alag service par host hoti hai, isliye Bot off hone par bhi API 24/7 ON rahegi.

## Important Env Vars
- `RUN_API_SERVER=False` *(default)* — API delivery separate `amamaa9-api` server par chalegi.
- `API_PUBLIC_URL=https://YOUR-API.up.railway.app`
- `REMOTE_INDEXER=False` *(default — single bot runs everything; `True` karoge to `indexer_worker.py` queue se run karega)*
- `INDEXER_BOT_TOKEN` *(optional — Bot 2 alag process mein chalane ke liye)*
- Same across Bot & API: `DATABASE_URI`, `DATABASE_URI2`, `DATABASE_NAME`, `LOG_CHANNEL`, `API_ID`, `API_HASH`, `TMDB_API_KEY`.
