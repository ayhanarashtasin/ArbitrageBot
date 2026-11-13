FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv/bot

# Dependencies first (cached layer), at the exact versions production runs (constraints.txt). A failed install now
# fails the build: the old "|| pip install <unpinned list>" fallback hid failures and installed different versions.
COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt

COPY pyproject.toml ./
COPY app ./app
RUN pip install --no-cache-dir --no-deps . \
    && useradd --create-home bot && mkdir -p /srv/bot/data && chown -R bot /srv/bot
USER bot

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 CMD python -m app.tools.health_check
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
