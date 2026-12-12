FROM tinkoffcreditsystems/t-one:0.1.0
WORKDIR /app
COPY greedy_app.py /app/greedy_app.py
ENV PYTHONUNBUFFERED=1
EXPOSE 8080
ENTRYPOINT ["/venv/bin/python", "-m", "uvicorn"]
CMD ["greedy_app:app", "--app-dir", "/app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--no-access-log"]
