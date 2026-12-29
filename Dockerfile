FROM python:3.15-slim
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir ".[api]" && useradd --create-home app && install -d -o app /data
USER app
VOLUME /data
EXPOSE 8000
CMD ["agent-diag", "--db", "/data/agent-diag.db", "serve", "--host", "0.0.0.0"]
