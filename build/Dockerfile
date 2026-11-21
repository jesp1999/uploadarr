FROM python:3.13.7-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

# ffprobe and ffmpeg validate uploads, make thumbnails and write music tags; poppler renders PDF covers.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg poppler-utils \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY wsgi.py .
COPY uploadarr ./uploadarr
# COPY keeps host modes, and a host umask of 007 leaves files unreadable to the app user.
RUN chmod -R a+rX /app

USER 1000:1000
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"]

# One worker so the filing lock exists once. Threads let several large uploads run at once, and
# the long timeout keeps gunicorn from killing a slow multi-GB upload.
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "8", "--timeout", "3600", "--worker-tmp-dir", "/dev/shm", "wsgi:app"]
