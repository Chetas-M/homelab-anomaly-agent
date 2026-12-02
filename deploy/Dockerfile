FROM python:3.12-slim

WORKDIR /app

RUN addgroup --system app && adduser --system --ingroup app appuser

COPY requirements.txt .

# Install only the lean API + migration dependencies
RUN pip install --no-cache-dir \
    fastapi==0.110.0 \
    uvicorn[standard]==0.29.0 \
    SQLAlchemy==2.0.29 \
    alembic==1.18.4 \
    psycopg2-binary==2.9.9 \
    python-dotenv==1.0.1 \
    pydantic==2.6.4

COPY ./alembic.ini /app/alembic.ini
COPY ./alembic /app/alembic
COPY ./models /app/models
COPY ./api /app/api

RUN chown -R appuser:app /app
USER appuser

EXPOSE 8001

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8001/health').read()" || exit 1

CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8001"]
