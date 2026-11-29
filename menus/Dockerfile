FROM python:3.12-alpine
ENV PYTHONUNBUFFERED=1
WORKDIR /app
COPY app/ /app/
CMD ["python3", "-I", "/app/server.py"]
