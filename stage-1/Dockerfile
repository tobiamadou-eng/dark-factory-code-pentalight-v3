FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080 \
    DATA_DIR=/data

WORKDIR /app
COPY app.py /app/app.py
RUN mkdir -p /data

EXPOSE 8080
CMD ["python", "/app/app.py"]
