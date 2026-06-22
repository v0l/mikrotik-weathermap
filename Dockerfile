FROM python:3.12-slim

WORKDIR /app

# Install dependencies first for better layer caching
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Application code
COPY weathermap.py index.html ./

EXPOSE 8088

# Bind to all interfaces inside the container; override args via `command:`
ENTRYPOINT ["python3", "weathermap.py", "--host", "0.0.0.0", "--port", "8088"]
CMD ["--config", "/config/routers.yaml"]
