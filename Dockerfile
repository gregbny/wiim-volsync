FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py index.html ./
COPY static ./static

ENV PORT=8089 DATA_DIR=/data PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8089
CMD ["python", "/app/app.py"]
