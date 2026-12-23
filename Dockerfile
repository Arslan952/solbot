FROM python:3.12-slim
WORKDIR /app

# run as a normal user, not root
RUN useradd --create-home --uid 10001 botuser && mkdir -p /data && chown botuser /data

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py smc.py outlook.py ./

# Always-on mode: run for a year, then the container restarts it (state lives in /data)
ENV RUN_SECONDS=31536000 \
    STATE_FILE=/data/btc_market_state.json \
    TRADE_LOG_CSV=/data/btc_trade_log.csv \
    FEATURE_LOG=/data/btc_signal_log.jsonl \
    PYTHONUNBUFFERED=1

USER botuser
VOLUME /data

# The bot saves its state about every minute. If the file is older than 15 minutes the bot is stuck.
HEALTHCHECK --interval=2m --timeout=10s --start-period=4m --retries=3 \
  CMD python -c "import os,sys,time; p=os.environ['STATE_FILE']; sys.exit(0 if time.time()-os.path.getmtime(p) < 900 else 1)"

CMD ["python", "bot.py"]
