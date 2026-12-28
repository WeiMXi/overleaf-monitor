FROM python:3.13-slim
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/browsers
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir playwright==1.66.0 && playwright install --with-deps chromium
RUN apt-get update && apt-get install -y --no-install-recommends xvfb x11vnc novnc fonts-noto-cjk && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --chmod=644 dashboard.py dashboard.html git_contributions.py overleaf_presence_monitor.py collector.py history_sync.py setup.html browser_login.py login_bridge.py notifier.py notifications.html auth.py users.html ./
COPY --chmod=755 assets/ ./assets/
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
USER 1000:1000
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8765/healthz', timeout=4).close()"]
CMD ["python", "dashboard.py", "--managed", "--host", "0.0.0.0", "--db", "/data/overleaf_presence.db"]
