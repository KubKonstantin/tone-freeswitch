FROM python:3.11-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --system --uid 10001 --no-create-home asr
COPY tone_gateway.py .
USER 10001
EXPOSE 9000
ENTRYPOINT ["python", "/app/tone_gateway.py"]
