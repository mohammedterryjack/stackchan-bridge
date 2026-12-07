FROM python:3.12-slim
RUN useradd -m -u 1000 bridge
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Japanese romaji (japanese tools): MeCab tokenizer + bundled unidic-lite dictionary, baked in at build time
RUN pip install --no-cache-dir "fugashi==1.5.2" "unidic-lite==1.0.8"
# Hijri -> Gregorian dates for alhabibumar.com news (habib-omar tools), Umm al-Qura calendar, pure Python
RUN pip install --no-cache-dir "hijridate==2.6.0"
# YouTube captions for the generic youtube_video tool (pure Python; pulls requests + defusedxml)
RUN pip install --no-cache-dir "youtube-transcript-api==1.2.5"
# DuckDB httpfs fetched at build time for the build arch, under /opt (compose tmpfs wipes /home/bridge); pinned duckdb==1.3.2
COPY duckdb_bake_httpfs.py /tmp/duckdb_bake_httpfs.py
RUN python /tmp/duckdb_bake_httpfs.py && rm -f /tmp/duckdb_bake_httpfs.py
# Snowden documents (snowden_search / snowden_read): on-disk SQLite FTS5 index of Snowchive's metadata + extracted text
# of every published Snowden document, pinned to one snowchive-meta revision and content-checked; built here, the
# download is not kept. No network and no texts in RAM at run time.
COPY tools/build_snowden_index.py /tmp/build_snowden_index.py
RUN python /tmp/build_snowden_index.py /opt/snowden/snowden.sqlite && rm -f /tmp/build_snowden_index.py \
    && chmod -R a+rX /opt/snowden
# duckdb must stay 1.3.2: 2.0.0 dies with Illegal instruction on CPUs without AVX2 (oldmac); fail the build if anything moved it
RUN python -c "import duckdb, sys; sys.exit(0 if duckdb.__version__ == '1.3.2' else 'duckdb is ' + duckdb.__version__ + ', must be 1.3.2')"
# One process (server.py) serves every tool module below.
COPY mcp_pipe.py server.py app.py hf_data.py mcp_tool_log.py bookmarks.py verse_corpus.py japanese_romaji.py mcp_config.json \
     calculator.py web_search_server.py time_server.py hn_server.py news_server.py zine_server.py prayer_times_server.py youtube_search_server.py \
     quran_hadith_server.py maps_server.py tanakh_server.py rumi_server.py aesop_server.py hadith_commentary_server.py prophet_dreams_server.py \
     sufi_classics_server.py gospel_server.py ethiopian_server.py hilya_server.py female_awliya_server.py habib_omar_server.py recipes_server.py \
     japanese_server.py bridge_logs_server.py youtube_video_server.py telegram_channel.py ahmed_saad_server.py naqshbandi_server.py zakat_server.py snowden_server.py stackchan_http.py warp_ctl.py ./
# Reading bookmarks (small user state) live on the named volume mounted here by compose.yaml; the image dir is
# owned by bridge so a fresh volume inherits that ownership.
RUN mkdir -p /data/bookmarks /data/warp-ctl && chown -R bridge:bridge /data
ENV BOOKMARKS_FILE=/data/bookmarks/bookmarks.json
USER bridge
CMD ["python","mcp_pipe.py"]
