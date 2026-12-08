FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    RAIL_GRINDER_HOST=0.0.0.0 \
    RAIL_GRINDER_PORT=8000 \
    RAIL_GRINDER_DB_PATH=/app/data/corridor_state.sqlite

WORKDIR /app

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

RUN mkdir -p /app/data

EXPOSE 8000

CMD ["python3", "-m", "rail_grinder_index.server", "--host", "0.0.0.0", "--port", "8000"]
