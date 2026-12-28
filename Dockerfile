FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /srv
COPY requirements.txt requirements-dev.txt ./
ARG DEV=0
RUN pip install -r $( [ "$DEV" = "1" ] && echo requirements-dev.txt || echo requirements.txt )
COPY alembic.ini pytest.ini ./
COPY migrations ./migrations
COPY app ./app
COPY tests ./tests
RUN useradd --system --uid 10001 app && install -d -o app -m 700 /srv/tdlib-data
USER app
CMD ["uvicorn", "app.api:app", "--host", "0.0.0.0", "--port", "8000"]
