FROM python:3.14-slim AS base
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN useradd --create-home --uid 1000 bridge
USER bridge

FROM base AS download-renamer
COPY scripts/flatten_music_rules.py scripts/rename_completed_downloads.py ./scripts/
CMD ["python", "scripts/rename_completed_downloads.py", "/downloads", "/download-events/pending", "--watch"]

FROM base AS bridge
COPY app ./app
EXPOSE 8765
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8765", "--no-access-log"]
