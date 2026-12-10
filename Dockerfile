# Works on any host that runs Docker: Railway, Koyeb, Fly.io, Hugging Face Spaces, a VPS, Manus...
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd -m mirage && mkdir -p /app/data && chown -R mirage /app
USER mirage
ENV DATA_DIR=/app/data PORT=8080 PYTHONUNBUFFERED=1
EXPOSE 8080
HEALTHCHECK CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8080\")}/health')" || exit 1
CMD ["python", "app.py", "--server"]
