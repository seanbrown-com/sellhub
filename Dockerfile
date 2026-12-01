FROM python:3.13-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt requirements-browser.txt ./
ARG INSTALL_BROWSER_CLIENT=0
RUN pip install --no-cache-dir -r requirements.txt \
    && if [ "$INSTALL_BROWSER_CLIENT" = 1 ]; then \
        apt-get update && apt-get install -y --no-install-recommends libatomic1 \
        && rm -rf /var/lib/apt/lists/* && pip install --no-cache-dir -r requirements-browser.txt; \
    fi \
    && groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --no-create-home app \
    && mkdir -p /srv/media /var/lib/sellhub \
    && chown -R app:app /app /srv/media /var/lib/sellhub
COPY --chown=app:app . ./
USER app
RUN python manage.py collectstatic --noinput
EXPOSE 8000
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "2", "--threads", "4", "--access-logfile", "-", "--access-logformat", "%(m)s %(s)s %(D)s"]
