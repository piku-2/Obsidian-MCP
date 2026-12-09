FROM python:3.14-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --disable-pip-version-check --no-cache-dir -r requirements.txt
COPY server.py vault.py backup.py recall.py recall_store.py recall_schema.sql index.py ./
COPY tests/test_memory.py tests/test_recall.py tests/test_index.py tests/
USER 1000:1000
CMD ["python", "server.py"]
