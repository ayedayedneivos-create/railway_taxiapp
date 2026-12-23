FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dépendances Python du backend Django / DRF / PyMongo / Gunicorn / WhiteNoise
COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --upgrade pip && pip install -r /app/backend/requirements.txt

# Code applicatif : backend Django + interface statique/templates Admin Web + bootstrap staging
COPY admin-web /app/admin-web
COPY backend /app/backend
COPY staging_bootstrap.py /app/staging_bootstrap.py

# Collecte des fichiers statiques Admin Web (servis par WhiteNoise en production/staging)
RUN DEBUG=True SECRET_KEY=build-only-collectstatic-key python backend/manage.py collectstatic --noinput

EXPOSE 8000

CMD ["sh", "-c", "gunicorn --chdir backend config.wsgi:application --bind 0.0.0.0:${PORT:-8000} --workers 2 --timeout 120 --access-logfile - --error-logfile -"]
