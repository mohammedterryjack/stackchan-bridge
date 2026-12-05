# Stack-chan MCP bridge

A Docker container that gives an M5Stack Stack-chan (running Xiaozhi firmware, connected to the xiaozhi.me cloud) extra tools over MCP: web search, news, time, prayer times, Quran/Hadith, Tanakh, Rumi, Aesop, hadith commentary, dreams of the Prophet, Sufi classics (al-Ghazali, Ibn Arabi, al-Jilani), Hilyat al-Awliya, recipes, Japanese lessons in romaji, maps and more. It runs one local MCP server process exposing 68 tools. Replies are short, speakable plain text, and each tool call has an 8 second deadline. Errors fail loudly with a spoken message rather than silently falling back.

## How it works
`mcp_pipe.py` opens one WebSocket to your xiaozhi.me agent's MCP endpoint per entry in `mcp_config.json` and starts each as a child process (stdio). There is one: `stackchan` (`server.py`, one FastMCP app in `app.py` that every `*_server.py` module registers its tools on). When you talk to Stack-chan, the Xiaozhi cloud can call these tools and read the result aloud. Tools are only used while someone is talking to the robot.

No book text is held in memory: every Hugging Face dataset (Rumi, Aesop, zines, Bahjat, dreams, Sufi classics, Hilya, female awliya, Japanese phrases, gospel, Ethiopian canon) is queried on demand by `hf_data.py`, which points DuckDB views at the remote parquet (pinned to the dataset revision) and reads only the byte ranges a query needs. Only HTTP metadata and parquet footers are cached; file bytes are not (`enable_external_file_cache=false`), DuckDB is capped by `DUCKDB_MEMORY_LIMIT` (default 64MB) and spills to /tmp/duckdb. Each query has a 7 s limit; if Hugging Face is slow or unreachable the tool says so aloud (no fallback). Calls take about 0.6-2 s. (The datasets-server rows/search/filter API was measured too slow for the 8 s deadline: /filter took 15-60 s.)

## Tools (70, grouped by module; all served by `stackchan`)
- calculator: calculator, more_text (pages through long replies), and the bookmark tools bookmark_continue, bookmark_list, bookmark_set, bookmark_clear (served by mcp_pipe.py on the stackchan connection; see Bookmarks below)

Reply cap: mcp_pipe.py caps every tool reply at ~800 chars (max 1000), splitting on sentence/verse boundaries with "Part N of M" notes; Stack-chan calls more_text(part=N) to continue.

- web-search: web_search, web_read (DuckDuckGo: 5 min cache, 2 s between searches; on a bot check or dropped connection it stops for 15 min and says 'DuckDuckGo is rate-limiting us, try again in N minutes' instead of retrying; each call has one 6.5 s budget for the gap wait, connect, redirects and body, so it always answers with its own error before the 8 s pipe deadline)
- time: time_now, time_convert (city or timezone required, no default)
- hackernews: hn_top_stories, hn_search, hn_story, hn_user
- youtube-search: youtube_search
- youtube-video: youtube_video (ONE generic tool for ANY YouTube link or video id from any tool: title, channel, length and a short overview of the captions, or the whole transcript in short numbered parts; captions come from YouTube via youtube-transcript-api, no speech recognition, no translation (YouTube 429-blocks translated captions from home IPs); cached on disk in the bookmarks volume (newest 40 videos), 6.5 s budget, fails loudly with a spoken reason, e.g. when YouTube rate-limits caption requests from this network)
- news: news_headlines (topic, or source such as Simon Willison or Schneier)
- zines: zine_search, zine_read
- prayer-times: prayer_times (today's reply also says which prayer is next and how long until it), prayer_alarms (city and country required, no default)
- quran-hadith: quran_read, quran_search, hadith_get (no number = random hadith)
- tanakh: tanakh_read (book, chapter, optional verse or range; no chapter = random verse), tanakh_search (Sefaria, English)
- rumi: rumi_read (no book = random passage), rumi_search (Nicholson's English Mathnawi, Books 1-6, via HF dataset)
- aesop: aesop_read (no fable = random), aesop_search (Townsend's Aesop's Fables, 313 fables, via HF dataset)
- hadith-commentary: bahjat_read (no number = random), bahjat_search (Ibn Abi Jamrah's Bahjat al-Nufus, classical Arabic, via HF dataset; search normalises alif, ya, ta marbuta and diacritics)
- prophet-dreams: dreams_read (no number = random), dreams_search (no query = list sources) (dreams others saw of the Prophet from al-Mara'i al-Hisan (Ibn Abi Jamrah), Sa'adat al-Darayn (al-Nabhani), al-Manamat (Ibn Abi al-Dunya) and al-Mustaghithin billah (Ibn Bashkuwal), classical Arabic, via HF dataset; dream_number is per source, and without `source` the read defaults to al-Mara'i)
- sufi-classics: ghazali_contents/read/search (al-Ghazali, Ihya Ulum al-Din), ibnarabi_contents/read/search (Ibn Arabi, al-Futuhat al-Makkiyya), jilani_contents/read/search (Abd al-Qadir al-Jilani, al-Ghunya li-Talibi Tariq al-Haqq); original Arabic via HF dataset, Stack-chan explains or translates
- hilyat-al-awliya: hilya_people, hilya_read (no person = random), hilya_search (Abu Nu'aym al-Isfahani, Hilyat al-Awliya wa Tabaqat al-Asfiya: 674 entries/biographies of sahaba, tabi'in and early ascetics; original Arabic via HF dataset, Stack-chan explains or translates; famous English names like Hasan al-Basri or Junayd are mapped to Arabic)
- female-awliya: sulami_women_people/read/search (al-Sulami, Dhikr al-Niswa: 82 women including Rabia al-Adawiyya as entry 1) and safwa_women_people/read/search (Ibn al-Jawzi, Sifat al-Safwa women: ~110 biographies); original Arabic via HF dataset MTerryJack/female-awliya (OpenITI, CC BY-NC-SA 4.0); short ~800-char parts for spoken audio
- habib-omar: habib_omar_latest, habib_omar_read (Habib Omar / Habib Umar bin Hafiz live updates from his official login-free sources, newest first and every item dated: Telegram channel t.me/HabibOmar via its public web preview (lessons, live streams, clips, several a day), official YouTube channel HabibOmarCom RSS, Arabic news from alhabibumar.com (Hijri dates converted to Gregorian with hijridate) and English answers by Sayyidi Habib Umar from muwasala.org (an archive, rarely updated); source=all merges them and fails loudly if any source breaks; live fetch only, 5-minute on-disk cache (stackchan_http), an older copy only with an explicit 'unavailable, copy from N ago' line; short parts; Telegram posts that link YouTube videos show `[video ID]` for youtube_video)
- ahmed-saad: ahmed_saad_updates (Shaykh Ahmed Saad al-Azhari's public Telegram channel t.me/ShaykhAhmedSaad via the same shared reader as Habib Omar's, telegram_channel.py: no index = latest posts newest first and dated, index=N reads a post in parts; YouTube links come back as video ids for youtube_video; 2-minute on-disk cache, an older copy only with an explicit note)
- naqshbandi: naqshbandi_updates (Mawlana Sheikh Muhammad Adil ar-Rabbani's sohbets from the public Telegram channel t.me/Sufi_qalam via the same shared reader, telegram_channel.py: no index = latest posts newest first and dated, index=N reads a post in parts; YouTube links come back as video ids for youtube_video; 2-minute on-disk cache, an older copy only with an explicit note). Sufi Qalam posts almost daily and is readable without login; the official t.me/mawlanasultan1 channel has no public preview, and sufiqalam.com's RSS is much less frequent.
- zakat: zakat_calculate (Maliki-school calculator for cash, gold, silver and trade goods; every field is required, and a missing one is a spoken list of what is still needed, never a partial result). Nisab is 20 dinars / 85 g of gold or 200 dirhams / 595 g of silver (the widely used contemporary conversion; some South Asian boards use 87.48 g / 612.36 g, which this tool does not), joined by parts not market value (Mukhtasar Khalil, «أو مجمع منهما بالجزء»; Risala 25.6c; al-Kharashi). The rate is 2.5%. The hawl is a lunar year, counted with hijridate's Umm al-Qura calendar. Profit follows its capital (Khalil, «وضم الربح لأصله»); a new gift, inheritance, salary or sale of personal property starts its own hawl from receipt (Khalil, «واستقبل بفائدة»). If 'ayn (cash, gold, silver) falls below nisab mid-year, the hawl restarts (Hashiyat al-Dusuqi 1/461); a mudir's trade goods are valued at year-end if something was sold that year; a muhtakir pays once on sale for one year (Risala 25.7, Muwatta' 17.9.20). Debts reduce zakatable wealth after first being set against sellable personal property held for a year (Risala 25.8, ja'l al-dayn fi al-'urud). Loans and uncollected muhtakir debts are zakated for one year after receipt (Risala 25.9; al-Kharashi 2/197); a mudir includes hoped-for trade debts in the yearly valuation. Jewellery in regular use is excluded (Risala 25.11a). Lost or seized wealth starts a new hawl when recovered (Khalil, «لا مغصوبة ومدفونة وضائعة»). Paper-money nisab is a required choice (gold or silver) because there is no classical text; live prices come from xaus.com through stackchan_http (6-hour disk cache, an older copy only with an explicit note, otherwise Mo can pass gold_price_per_gram and silver_price_per_gram). This is a guide; check with a scholar for complex cases, pensions and shares. Existing calculators were checked and not copied: ibrahim-lahribli/zakat-calculations (MIT) claims Maliki but defaults the silver nisab, uses silent fallback prices, treats a year's salary minus a Moroccan minimum wage as immediately zakatable, and omits lunar hawls, fa'ida, mudir/muhtakir, combining metals by parts, jewellery and ja'l al-dayn; vzool/zakat (MIT) is a silver-based ledger, not a Maliki rule engine; AGPL apps (naheed/zakah, slimatic/zakapp) were not used.
- recipes: recipe_suggest, recipe_search (dish name or ingredient), recipe_read, recipe_ingredients (live from TheMealDB free public API, test key 1; small in-memory cache; Stack-chan may adapt methods for the Tokit Omni Cook, whose own cookNjoy recipe API requires signed requests and is not used)
- japanese: japanese_word, japanese_phrase (random, by topic/level, or search with query), japanese_to_romaji (learn Japanese by voice: replies are ASCII romaji only, English first then 'In Japanese: ...', so the English TTS voice can read them; words live from the jisho.org API with a small in-memory cache; ~147k Tatoeba eng-jpn phrase pairs (CC BY 2.0 FR) with precomputed romaji via HF dataset MTerryJack/japanese-phrases, built by tools/build_japanese_phrases.py; romaji from fugashi + unidic-lite baked into the image)
- gospel: gospel_read (no chapter = random verse), gospel_search (no query = list books) (Matthew, Mark, Luke, John from the World English Bible and the Gospel of Barnabas, Ragg 1907; one row per verse via HF dataset)
- ethiopian-canon: ethiopian_read (no chapter = random verse), ethiopian_search (no query = list books) (Ethiopian Orthodox canon books not in the Tanakh or gospel tools, in their source language where possible, which the AI translates or explains: Ge'ez 1 Enoch, Jubilees, Sirach, Wisdom, Baruch, 4 Baruch, 1-3 Meqabyan, Canons of Clement and Acts to Revelation; Amharic EOTC Qalementos, Didesqelya, Tobit, Judith, 1-2 Esdras (Ezra Kale/Sutuel), Letter of Jeremiah, Azariah, Susanna and Bel; English only where no Ge'ez/Amharic exists: Sinodos and its Arabic/Sahidic recensions (Horner), Testament of Our Lord (Kidan stand-in), Gessew (Schodde), Apostolic Constitutions and 85 Canons (Abtelis stand-in), Additions to Esther, Prayer of Manasseh, Psalm 151)
- bridge-logs: bridge_logs(minutes=15, tool=None, errors_only=True) (Stack-chan's own recent log, newest first, for 'what went wrong?' or 'why did search fail?': failed or slow tool calls with their error, deadlines, DuckDuckGo cooldowns, tool server restarts and Xiaozhi reconnects; mcp_pipe.py also writes its log and the server's stderr to /tmp/stackchan-bridge.log (tmpfs, rotating, at most 2 x 512 KB); the endpoint, URL queries, tokens, keys and secret-named environment values are redacted)
- maps: map_search, map_nearby, map_distance (OpenStreetMap, keyless)

Bookmarks: every book read tool saves where you stopped, one bookmark per book: quran_read (Quran), hadith_get (hadith collections), tanakh_read (Tanakh), gospel_read, ethiopian_read, rumi_read, aesop_read, bahjat_read, dreams_read, ghazali_read (Ihya), ibnarabi_read (Futuhat), jilani_read (Ghunya), hilya_read, sulami_women_read, safwa_women_read and zine_read. Random/search tools do not move a bookmark. Say "continue reading the Quran" (bookmark_continue reads the next passage through that book's read tool), "what am I reading?" (bookmark_list), "set my Rumi bookmark to 1:100" (bookmark_set) or "forget my Hilya bookmark" (bookmark_clear). They live in /data/bookmarks/bookmarks.json on the named Docker volume `stackchan-bookmarks` (stackchan-bridge only), so they survive rebuilds and restarts; writes are atomic under a file lock (bookmarks.py), and the bridge refuses to start if the volume is not writable. `make test` uses a separate smoke-test.json on the same volume and restarts the container once to prove bookmarks persist.

Tool-list size: Xiaozhi caps the tool list it will accept (undocumented token limit), so descriptions are one or two sentences, random/list variants are folded into read/search (no args = random or list), and mcp_pipe strips titles, null defaults and Optional wrappers from schemas. After this the full list is ~30 KB.

Tool-list logging: mcp_pipe logs each `<< initialize` / `<< tools/list` from Xiaozhi and `>> tools/list reply tools=N bytes=B` per connection, so `docker logs stackchan-bridge | grep 'tools/list'` shows what Xiaozhi was offered (about 22.8 KB for 68 tools on 1 connection). Xiaozhi documents a token cap on the tool list and a per-endpoint connection cap but publishes no numbers; the xiaozhi.me agent console shows them.


No API keys are needed: every tool uses free, keyless sources.

## Outbound HTTP (stackchan_http.py)

Every tool that calls a website or API goes through one helper, `stackchan_http.py` (curl_cffi). It is the only place that decides how a request looks and how often it is sent:

- **Profiles per site.** YouTube and Telegram present a real, matched Chrome (TLS and headers). DuckDuckGo keeps a plain `stackchan-web/1.0` User-Agent (a Chrome UA gets its 202 bot check). Public APIs (Nominatim, aladhan, Sefaria, Jisho, HN, TheMealDB, alquran) keep an honest `stackchan-*` User-Agent; Nominatim's policy requires it.
- **Pacing and cooldowns.** A per-site minimum gap with jitter, and a persisted cooldown after a 429 (Retry-After aware; DuckDuckGo 15 min, YouTube captions 30 min). During a cooldown nothing is sent and the tool answers at once with a spoken reason and when to retry. State lives in `/data/bookmarks/http/state.json` (the bookmarks volume), so restarts and test runs respect it.
- **Cache.** Responses are cached on disk (`/data/bookmarks/http/cache`, per-site TTL, 24 MB cap, oldest evicted), never in RAM.
- **No silent fallbacks.** An expired copy is never served quietly. A failure is a spoken error naming the host and the reason. Only feeds (news, Telegram channels, YouTube RSS, alhabibumar.com) may fall back to an older copy, and then the reply starts with a line such as "Telegram is unavailable (it could not be reached), so this is a copy from 2 hours ago."
- **Cookies.** Anonymous per-domain jars in `/data/bookmarks/http/cookies`, only for YouTube and Telegram, never loaded from a browser; login-type cookies are refused. `STACKCHAN_HTTP_COOKIES=0` turns the jars off.
- **Retries.** Timeouts, connection errors and 502/503/504 are retried with backoff only while the call's time budget allows. 429s are never retried.
- **YouTube captions** are limited by IP (the watch page and track list work, the caption download returns 429), which no header trick changes. So captions, and only captions, go through the `warp` container (`warp/`: Cloudflare WARP via wgcf + wireproxy, userspace WireGuard, no NET_ADMIN, 64 MB cap, not published on the host; the bridge reaches it as `http://warp:8080` through `YT_PROXY_URL` in compose). The WARP account is registered once into the `stackchan-warp` volume (never committed). A dead proxy is a spoken error naming WARP and `stackchan-warp`, never a silent direct request. When YouTube blocks the current WARP address, the bridge writes a trigger file on the shared `stackchan-warp-ctl` volume (status + requests only; no keys, no docker socket) and the warp container registers a fresh account and restarts wireproxy. If the 6.5 s tool budget still has room after the new tunnel is up, the caption download is retried once; otherwise the spoken reply is that it's switching address and to try again in a moment. Guards: at most one rotation in flight, 10 minutes between attempts, 6 successful rotations per Europe/London day. Hitting those limits, or a failed rotation, starts the 30 minute `youtube-captions-warp` cooldown (the home-IP cooldown is separate) and is said out loud. `make warp-rotate` forces a fresh account now and clears that cooldown. Unset `YT_PROXY_URL` to go direct again. The container checks its own tunnel at start and exits (compose restarts it) rather than serve a dead proxy.
- DuckDB `httpfs` (the Hugging Face datasets) is separate and untouched.

## Prerequisites
- Docker with Docker Compose v2 (Docker Desktop on macOS/Windows is fine), plus `git` and `make`. Any always-on computer works; the bridge only makes outgoing connections.
- A Stack-chan (or other device) running Xiaozhi firmware, bound to an agent in your account on xiaozhi.me.

## Quick start

    git clone https://github.com/mohammedterryjack/stackchan-bridge.git
    cd stackchan-bridge
    make setup

The first `make setup` creates `.env` from `.env.example` and stops with a message. Open `.env` and set `MCP_ENDPOINT` to your endpoint: in xiaozhi.me, open the MCP endpoint settings for your agent and copy the `wss://...` address. Treat it like a password; anyone with it can attach tools to your robot. `.env` is gitignored. Then run `make setup` again.

`make setup` checks Docker and Compose are installed and running, checks `.env` has a real `MCP_ENDPOINT` (it fails loudly otherwise; there are no defaults), then builds and starts only the `stackchan-bridge` container. The DuckDB httpfs extension the zines, Rumi, Aesop, hadith-commentary, prophet-dreams, sufi-classics, hilyat-al-awliya and female-awliya servers need is downloaded inside the Docker build for your machine's architecture (arm64 or amd64), so there is no manual download.

| Command | What it does |
|---|---|
| `make setup` / `make run` | check prerequisites and `.env`, build and start the bridge |
| `make test` | first `tools/test_bridge.py` (web tool time budget against stalled, slow-drip and dropping local servers; the mcp_pipe respawn race with a fake Xiaozhi; bridge_logs redaction), then call tools from every module inside the running bridge (list in `tools/smoke.txt`); prints PASS/FAIL, exits non-zero on any failure |
| `make test-web` | opt-in: exactly one DuckDuckGo web search (`tools/smoke-web.txt`); kept out of `make test` so test runs don't trip DuckDuckGo's bot check |
| `make logs` | follow the bridge logs (don't paste them publicly without checking for your endpoint) |
| `make restart` / `make stop` | restart or stop the bridge |

To run a second copy alongside (e.g. a second Stack-chan agent), use another clone with its own `.env` and run `COMPOSE_PROJECT_NAME=bridge2 make setup CONTAINER=bridge2` (pass `CONTAINER=bridge2` to the other targets too).

Then ask Stack-chan something like "what time is it in Tokyo?" or "read Psalm 23".

## Testing a tool
`tools/sc_t.py` starts the `stackchan` server inside the running container and calls a tool the way Stack-chan would, printing the reply, size and time taken:

    docker exec -i stackchan-bridge python - stackchan list < tools/sc_t.py
    docker exec -i stackchan-bridge python - stackchan time_now '{"timezone": "Tokyo"}' < tools/sc_t.py

The first argument is a server name from `mcp_config.json`; the second is `list` or a tool name; the third is JSON arguments (use `list` to see each tool's parameter names). `tools/sc_chain.py` runs a JSON list of `[tool, args]` calls in one session.

## Adding, removing or configuring servers
- Servers are defined in `mcp_config.json` under `mcpServers`: a `command`, `args` and `env` for each (stdio only).
- To add tools, write a module that does `from app import mcp` and decorates functions with `@mcp.tool` (see `tanakh_server.py`), import it in `server.py` and add it to the `COPY` line in the `Dockerfile`. For a Hugging Face dataset, use `hf_data.HFTable` rather than loading it.
- `MCP_TOOL_DEADLINE_S` (default 8) sets the per-call deadline.
- `mcp_config.json` is baked into the image, so rebuild after any change:

      make setup

## Privacy and security
- The container runs as a non-root user with a read-only filesystem, all capabilities dropped and only `/tmp` as scratch space. The only thing written to disk is reading bookmarks, on the named volume `stackchan-bookmarks`; book datasets are read from Hugging Face on demand and not stored.
- Tool queries go to the public services listed below (e.g. search terms to DuckDuckGo, places to OpenStreetMap). Location tools never assume a default location; Stack-chan has to ask where you are.
- Keep `.env` private and never commit it (it's in `.gitignore`).

## Troubleshooting
- **"Please set the MCP_ENDPOINT environment variable"** in the logs: `.env` in the repo folder is missing or the variable is misnamed; `make setup` checks this.
- **Build fails at the DuckDB step:** the build couldn't download the httpfs extension from extensions.duckdb.org; check internet access and retry.
- **Changes don't show up:** rebuild; config is baked into the image.
- **Stack-chan doesn't use a tool:** ask more explicitly (e.g. "use the maps tool to find pharmacies near ..."), and check the tool works with `tools/sc_t.py`.
- **`web_read` says "empty body":** the page is built by JavaScript and has no text in its HTML.
- **A tool times out:** the upstream service was slower than the 8 second deadline; mcp_pipe answers with an error, restarts the tool server and keeps the Xiaozhi connection (calls that arrive during the restart wait for it). Try again, or ask Stack-chan "what went wrong?" (bridge_logs).
- Device features (reminders, head movement, LEDs) come from the robot's firmware, not this bridge.

## Data sources and credits
- Tanakh: [Sefaria](https://www.sefaria.org) API (texts carry their own licences; mostly CC/public domain English translations).
- Quran: [alquran.cloud](https://alquran.cloud) API. Hadith: [fawazahmed0/hadith-api](https://github.com/fawazahmed0/hadith-api) via jsDelivr.
- Rumi: [MTerryJack/rumi-mathnawi](https://huggingface.co/datasets/MTerryJack/rumi-mathnawi), R. A. Nicholson's English translation. Books V-VI (1934) are public domain in the UK/EU but may still be under copyright in the US; see the dataset card.
- Aesop: [MTerryJack/aesop-fables](https://huggingface.co/datasets/MTerryJack/aesop-fables), George Fyler Townsend's translation from Project Gutenberg eBook #21 (public domain).
- Bahjat al-Nufus: [MTerryJack/bahjat-al-nufus](https://huggingface.co/datasets/MTerryJack/bahjat-al-nufus). Arabic only. The commentary is OCR of an old Egyptian print (archive.org BahjatNufus) and the hadith text comes from OpenITI (CC BY-NC-SA 4.0). The author died 695/699 AH (about 1296-1300 CE). The OCR is noisy and some hadith/commentary boundaries are low confidence; see the dataset card. Replies tell the AI to translate or explain the Arabic.
- Dreams of the Prophet: [MTerryJack/prophet-dreams](https://huggingface.co/datasets/MTerryJack/prophet-dreams), with a `source` column and a per-row `licence` column. All four works are public domain. al-Manamat is Shamela typed text (main text only). al-Mara'i al-Hisan is archive.org OCR of poor quality. Sa'adat al-Darayn is typed Shamela text with the copyist's notes removed. al-Mustaghithin is the read.shamela.ws main text without the editor's apparatus. Only accounts of the Prophet being seen in a dream are included.
- Sufi classics: [MTerryJack/sufi-classics](https://huggingface.co/datasets/MTerryJack/sufi-classics), derived from the [OpenITI](https://openiti.org) corpus (CC BY-NC-SA 4.0): Ihya (Shamela0009472), Futuhat (JK009237), Ghunya (Sham19Y0017817). Markup removed, ~2KB chunks; chapter numbers are sequential per book (1 = introduction), so Futuhat chapter N is not always bab N.
- Hilyat al-Awliya: [MTerryJack/hilyat-al-awliya](https://huggingface.co/datasets/MTerryJack/hilyat-al-awliya), derived from the [OpenITI](https://openiti.org) corpus (CC BY-NC-SA 4.0), JK000022 edition: 674 entries in 3,165 ~2KB rows with volume, entry number and person name; entry numbers are sequential (1 = introduction).
- Gospels: [MTerryJack/gospels](https://huggingface.co/datasets/MTerryJack/gospels): Matthew, Mark, Luke and John from the [World English Bible](https://ebible.org/engwebu/) (public domain); Gospel of Barnabas, Lonsdale and Laura Ragg's 1907 translation (public domain) via sacred-texts.com, one paragraph per verse.
- Ethiopian canon: [MTerryJack/ethiopian-canon](https://huggingface.co/datasets/MTerryJack/ethiopian-canon) (public), with per-row `source`, `language` (gez/am/en) and `licence` columns. Ge'ez: NT Acts-Revelation, 1 Enoch, Jubilees, Sirach, Wisdom and Baruch from EOTCOpenSource/bible-dataset (labelled Dillmann edition; no licence stated, included at owner request); 1-3 Meqabyan, 4 Baruch and Canons of Clement from [Beta maṣāḥǝft](https://betamasaheft.eu) (CC BY-SA 4.0). Amharic: Qalementos, Didesqelya, Tobit, Judith, Ezra Kale (1 Esdras), Ezra Sutuel (2 Esdras), Letter of Jeremiah and Daniel 3/13/14 (Azariah, Susanna, Bel) from the EOTCOpenSource 80-weahadu JSON (copy at henaorth16/80-weahadu; no licence stated, included at owner request). English kept only where no Ge'ez/Amharic exists: Sinodos (Horner 1904, plus Arabic and Sahidic Statutes), Testament of Our Lord (Cooper & Maclean 1902), Gessew (Schodde 1885), Apostolic Constitutions and 85 Canons (ANF 7), and WEB Additions to Esther, Prayer of Manasseh and Psalm 151. Removed 2026-11-04 as duplicates of the source-language texts: Charles's English Enoch/Jubilees, WEB English apocrypha and Acts-Revelation, Harden's Didascalia, Grébaut's French Qalementos 1-3, Gibson's Kitab al-Magall and Mingana's Apocalypse of Peter. Not available: Ge'ez/Amharic Sinodos, Kidan, Gessew and Abtelis.
- Zines: [MTerryJack/hacker-zines](https://huggingface.co/datasets/MTerryJack/hacker-zines).
- Prayer times: [AlAdhan](https://aladhan.com) API.
- Maps: [OpenStreetMap](https://www.openstreetmap.org/copyright) data via Nominatim (please respect its usage policy) and routing via the public [OSRM](https://project-osrm.org) demo server. Map data (c) OpenStreetMap contributors, ODbL.
- Web search: DuckDuckGo. News: Al Jazeera, DW, The Real News Network, Reuters (via Google News, reuters.com only), Google News, Simon Willison, Krebs on Security, Schneier on Security, LWN, 2600 RSS feeds.
- `mcp_pipe.py` is adapted from the Xiaozhi mcp-calculator example pipe.

Debugging: the dataset tools log one stderr line per tool call (`tool=… args=… ids=[…] ms=… ok|error=…`); at startup `server.py` opens every dataset once and logs `HF_DATA … ready` with its pinned revision and row checks, or an error line if Hugging Face cannot be reached (the other tools keep working). See `docker logs stackchan-bridge`.
