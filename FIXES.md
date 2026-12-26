# Fixes applied
1. info.py: hard-coded bot token, API hash, MongoDB URIs and shortener key removed — set them as environment variables. Bot now stops with a clear message if required ones are missing. **Rotate the old token / DB password / API key — they were public.**
2. info.py: all `bool(environ.get(...))` flags replaced with `is_enabled(...)` so "False"/"0" really mean off. PUBLIC_FILE_STORE default fixed to False.
3. plugins/index.py: Accept/Reject buttons now check the person pressing (must be in ADMINS); malformed callbacks rejected.
4. plugins/index.py: Cancel no longer gets overwritten by "Successfully saved".
5. plugins/index.py: forwarded message without channel no longer crashes; /setskip handles extra spaces.
6. database/Imdbposter.py: Pillow LANCZOS fix + RGB conversion (transparent posters no longer crash JPEG save).
7. database/ia_filterdb.py: send_msg errors are now logged instead of silently ignored.

Not changed (need your decision): branded-archive pipeline wiring, double plugin loading in bot.py, dependency pinning.

## Round 2
8. Movie delivery (util/cover_send.py): user ko movie bhejte waqt branded TMDB cover lagta hai, aur user ko progress bar dikhta hai: Preparing → Creating branded cover → Sending; bhejne ke baad bar khud delete ho jata hai.
9. bot.py: plugins ab sirf ek baar load hote hain (Pyrogram ka loader); manual double loading hata di.
10. requirements.txt: saare packages fixed versions par pin (cinemagoer ek fixed commit par).

## Round 3
11. Must-join: set FORCE_SUB_CHANNELS="-100111:normal -100222:request". "request" chats: user just sends a join request, bot records it (never approves) and gives the movie. Normal chats still need real membership. Works on /start, Try Again and inline.
12. Force-sub check no longer depends on per-user settings (it was silently skipped before).
13. Search result: single TMDB poster + spoiler + buttons, caption kept under 1024 chars, auto-delete after 7 min (DELETE_TIME=420) in background; user msg deleted only in groups.
14. /start message (PM + group) auto-deletes after 10 min (START_DELETE_TIME=600).
15. TMDB title match more forgiving ("Pushpa 2" -> "Pushpa 2: The Rule").

## Round 4 – API key shop
16. "Earn Money" button/pages/commands removed; "🔑 Buy API Key" added (start menu + /buyapi + deep link `?start=buyapi`).
17. New: database/api_db.py (api_movies / api_keys / api_orders), plugins/api_plans.py (shop, owner commands, watchers),
    plugins/api_routes.py (/api/v1/*, /site), util/payment_gateway.py, template/api_site.html. See SETUP_API.md.

## Round 5 – API key upgrade (security + speed)
18. Key format ab `SHIV` + 32 random + `MOVIE` (41 chars). Purani `...beta` keys optional chalti hain (`API_ACCEPT_LEGACY_KEYS`).
19. Security: brute-force IP block, per-key burst limit, `?api_key=` default OFF, CORS allow-list, security headers, strict input validation, one-key-per-user unique index.
20. Speed: valid-key RAM cache, daily counter 1 atomic call, indexed prefix search (`tokens`), search RAM cache, gzip.
21. Naye tests: key format, cache invalidation, daily reset, prefix search, HTTP tests (`test_api_http.py`).

## Round 6
22. Key format badla: `SHIV` + 15 random (digits, `-`, `_`) + `MOVIE` (24 chars). Purani lambi keys optional chalti hain.
23. IP brute-force block hata diya (`API_BAD_KEY_LIMIT/WINDOW/API_TRUST_PROXY` hataye). Burst limit aur daily limit rahe.
24. Sales post screenshot style: 'New API Purchase!' (ID hidden) + footer links + `• Buy Now •` button -> t.me/Movie_box_xbot. Owner ko detailed PM alag.

## Round 7 – bug fixes
25. database/api_db.py `sync_movies`: re-sync no longer overwrites TMDB-corrected name/year/poster; same-movie duplicates (same dkey) are skipped instead of inserted twice; a duplicate-key error no longer aborts the whole sync; counters now show real numbers (new / existing / duplicates) instead of "attempted writes"; orphan removal never runs on an empty scan and never deletes admin-uploaded movies.
26. plugins/api_plans.py `/syncapi`: only one sync can run at a time; result message shows scanned / new / existing / duplicates / removed.
27. info.py: `HAS_SSL` used `bool(getenv(...))` so "False" meant True -> now `is_enabled`; duplicate ON_HEROKU block removed (it set APP_NAME to the string "None").
28. plugins/pmfilter.py: `get_shortlink_sync` used undefined `STREAM_SITE` / `STREAM_API` (always fell into except) -> now uses SHORTLINK_URL / SHORTLINK_API.

## Round 8 – auto index + auto sync
29. /indexall: source -> destination route is now saved automatically and auto-index is switched ON, so new videos in the source keep flowing to the destination (no separate /addindex needed).
30. After an index job finishes (done/stopped) all Mongo DBs are synced into the API DB automatically (60 s delay) and the report is sent to the admin.
31. New env API_AUTO_SYNC_HOURS (default 6, 0 = off): periodic sync of all Mongo DBs -> API DB. /syncapi, the post-index sync and the periodic sync share one lock (api_db.sync_all), so two syncs never overlap.

## Round 9 – Watch Now / Download Now via the API
32. New util/stream_buttons.py: every delivered file (deep-link, batch, /start file_ and files_ paths in plugins/commands.py) now gets "🎬 Watch Now" + "📥 Download Now" URL buttons (before: only with STREAM_MODE, as callback buttons that spammed LOG_CHANNEL on every tap; batch send also had a duplicated button row).
33. New public API gateway (plugins/api_routes.py): `/w/<movie_id>` -> web player, `/d/<movie_id>` -> direct download. The stream link is created lazily on first tap, cached in api_movies, and then re-used; rate-limited per IP (40/min); removed files return a clean 410 page.
34. The API JSON (`/api/v1/movies`, `/movies/{id}`) now also returns `watch_now` and `download_now` links.
35. New env API_STREAM_BUTTONS (default True). Buttons need a public https FQDN; otherwise the bot falls back to the old STREAM_MODE callback buttons (or only the join button) instead of failing to send.

## Round 10 – watch page sound problem (DDP5.1 / EAC3 / AC3 / DTS)
36. Cause: browsers cannot decode E-AC-3 (DDP), AC-3, DTS, TrueHD. Files like `...NF.WEB-DL.DDP5.1...mkv` therefore play with video but NO sound in the web player.
37. New `/aac/<id>/<name>?hash=..&a=<audio track>&t=<start sec>` (plugins/route.py): ffmpeg keeps the video untouched (copy) and converts only the audio to stereo AAC, streamed as fragmented MP4. Hash is checked like the normal stream; max `AAC_MAX_JOBS` parallel conversions (503 when busy); ffmpeg is killed when the viewer leaves; clear errors for missing ffmpeg / missing audio track.
38. template/req.html: "🔊 Fix sound (AAC)" panel. Shown at once for DDP/AC3/DTS/Atmos file names, and shown automatically when the browser reports no decoded audio 2.5 s after play starts. Has an audio-track selector (1-4, for Hindi/English dual audio), own seek slider (a converted stream cannot use the native bar) and "↩ Original" button. VLC / MX Player buttons stay as fallback.
39. plugins/route.py: Content-Type bug - `mimetypes.guess_type()` returns a tuple, so files without a stored mime type were served with a header like "('video/x-matroska', None)". Fixed.
40. New env: AAC_MODE (True), AAC_MAX_JOBS (3), AAC_BITRATE (192k). Needs ffmpeg (already in the Dockerfile).

## Season / Episode fix (API)
- API ab har file ka season/episode padhta hai (S01E01, S1 E1, S01 EP01, Season 1 Episode 1, 1x01, EP07, S04E01-E03).
- Naam aise save + deliver hota hai: `Mirzapur S01E01`. JSON me extra fields: `title`, `season`, `episode`, `episode_end`, `episode_tag`, `episode_label`, `type_label`.
- File name aur caption dono se cross-verify hota hai; mismatch ho to file name maana jata hai (`ep_verified=false`).
- TMDB match ab series ke title se hota hai, season/episode kabhi nahi hat-ta.
- Alag episodes ab duplicate maan ke delete nahi hote (dkey me season/episode).
- Purani entries (legacy) background worker se apne aap theek hoti hain, /syncapi aur /apienrich ke baad "Legacy left: 0".
- /syncapi aur /apienrich background me chalte hain — bot nahi rukta.
- Combined files: `S01E01-E03` / `E01 to E03` / `S02E01E02E03` / `EP01-03` = ek video me episode 1 se 3 (`combined: true`, `episodes: [1,2,3]`).
  `S02 Complete` / `Season 2 Combined` = poora season ek video me (`all_episodes: true`, naam `Panchayat S02 Combined`).
  Ye nayi parsing purani entries par bhi background me lag jati hai (legacy -> 0).

## Round 11 – watch page sound + slow loading, API stability, anime / cartoon / kdrama
Sound (watch page)
41. Cause 1: the sound fix only started when the viewer found and pressed the "Fix sound" button. Now the server checks every file itself (`/probe/<id>/<name>?hash=..`, cached) and the page switches to the AAC stream by itself when the viewer presses play. Real audio track names are shown (e.g. `1. Hindi (DDP 5.1)`, `2. English (AAC)`).
42. Cause 2: the player had NO mute / volume buttons (they were switched off in the script that was loaded from another website), so a muted player could never be un-muted. Both are back.
43. Cause 3: file names with spaces broke the link ffmpeg reads from on newer aiohttp versions (404), so the fix failed for names like `Naruto Shippuden - 045.mkv`. Fixed (`{path:.+}` routes).
44. Cause 4: no ffmpeg on the host = no sound fix at all. `imageio-ffmpeg` (in requirements.txt) now ships one as a fallback.
45. A viewer who only opened the page (or paused for long) no longer blocks one of the `AAC_MAX_JOBS` slots: the stream starts on play, an idle one is closed after `AAC_IDLE_TIMEOUT`, and the page carries on from the same second by itself. A busy server waits `AAC_WAIT_SLOT` seconds for a free slot before saying "busy".
46. HEVC video gets the `hvc1` tag (needed by Safari / iPhone); ffmpeg's error output is read continuously (a full pipe could freeze it); 10 s back / forward buttons next to the seek slider; a browser that cannot open the file at all (MKV in Firefox / Safari) is switched to the converted stream once.

Loading speed
47. util/custom_dl.py `yield_range`: the first piece asked from Telegram is 128 KB instead of 1 MB (first bytes arrive much sooner), the next pieces are fetched ahead in parallel (`STREAM_PREFETCH`, default 3). Piece sizes follow Telegram's rules (util/stream_plan.py).
48. A timeout, a short flood wait or an expired file reference is retried instead of cutting the video in the middle (`STREAM_RETRIES`, `STREAM_MAX_FLOOD_WAIT`); one media session per data centre is created even when many viewers arrive together.
49. Range bugs: a range ending exactly on a 1 MB border returned too little data, `bytes=-500` (last bytes) crashed with a 500, a start past the end was not answered with 416. Fixed + tested byte-exact.
50. Watch page: one Telegram lookup instead of two (and cached for 20 min), the template is compiled once, TMDB artwork may take at most 2.5 s, the download page no longer calls its own server for the file size.
51. template/req.html: three.js, controlKit and two scripts that do not exist (`js/wow.min.js`, `script.js`) are gone, the page script is inside the page, the mouse effects load last and only on computers.
52. Stream links are answered with `Cache-Control` (browser keeps what it already loaded) and a header-safe file name (non-English names).

API stability
53. Any unexpected error inside `/api/*` now answers `503 temporarily_unavailable` JSON with `Retry-After` instead of a broken page; the next request works normally.
54. `/favicon.ico`, `/robots.txt` and bot scans are a plain 404 (they used to be logged as 500 "critical" errors).
55. A stream copy that was deleted from LOG_CHANNEL is forgotten automatically (`api_db.clear_stream`), so the next `/api/v1/stream`, `/w/<id>` or `/d/<id>` makes a fresh link instead of failing forever.
56. `/api/v1/stream/{id}` also returns `media_info_url` and `sound_fix_url`, so API users can play DDP / AC3 / DTS files with sound in their own player; the demo player on `/site` does this already.
57. The per-movie lock table no longer grows forever.

Anime / cartoon / kdrama
58. New field `category` (movie | series | anime | cartoon | kdrama) on every item + filter `GET /api/v1/movies?category=anime`. TMDB decides when the title is matched (Animation + Japan = anime, other animation = cartoon, Korean TV = kdrama); otherwise the file name / caption / audio language is used. Old TMDB-matched entries are filed in the background (one TMDB call per title).
59. Anime numbering is read: `[SubsPlease] One Piece - 1071 (1080p)` -> `One Piece S01E1071`, `Jujutsu Kaisen 2nd Season - 05` -> `S02E05`, `Naruto Shippuden - 045`, `EP1071` (episodes up to 1899). `John Wick - 4 (2023)` stays a movie.
60. Series titles are cut at the episode marker, so release words no longer end up in the name (`Squid Game KOREAN DDP5 1 S01E01` -> `Squid Game S01E01`, `Demon Slayer Dual Audio Japanese S03E07` -> `Demon Slayer S03E07`).
61. `PARSE_VER` = 4: existing entries are re-read in the background with the new rules (same mechanism as before).

Tests: `python3 test_stream.py` (fake Telegram + real ffmpeg: byte-exact streaming, retries, media check, sound fix), `test_episode_parse.py`, `test_api_system.py`, `test_api_http.py` (the last one could not even be imported before).
