# Python version of the API servers (Ubuntu 24.04)
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# GeoDjango loads the GDAL and GEOS libraries at runtime
RUN apt-get update \
    && apt-get install -y --no-install-recommends gdal-bin \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /home/app/webapp

# dependencies first: this layer is reused as long as requirements.txt is unchanged
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

CMD python manage.py migrate && python manage.py runserver 0.0.0.0:8000
