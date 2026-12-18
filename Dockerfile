FROM python:3.12.8-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY nimbus ./nimbus
COPY data ./data
COPY conf ./conf
COPY prompts ./prompts

ENV PYTHONUNBUFFERED=1