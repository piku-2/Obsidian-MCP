FROM python:3.14-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --disable-pip-version-check --no-cache-dir -r requirements.txt
COPY server.py vault.py backup.py ./
COPY tests/test_memory.py tests/
USER 1000:1000
CMD ["python", "server.py"]
