FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
ARG QUARTER_HOUR_INSTALL_ARCHIVE=0
COPY requirements-archive.txt /app/requirements-archive.txt
RUN if [ "$QUARTER_HOUR_INSTALL_ARCHIVE" = 1 ]; then python -m pip install --no-cache-dir -r requirements-archive.txt; fi
COPY quarter_hour /app/quarter_hour
RUN python -m compileall -q quarter_hour
STOPSIGNAL SIGINT
CMD ["python", "-m", "quarter_hour.cloud"]
