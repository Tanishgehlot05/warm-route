# WarmRoute: one small container. The core app is standard library only;
# boto3 is installed for the optional AWS features (off unless AWS_ENABLED=true).
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY warmroute ./warmroute
COPY web ./web
COPY scripts ./scripts
COPY run.py ./
ENV DATA_DIR=/data PORT=8080 PYTHONUNBUFFERED=1
VOLUME ["/data"]
EXPOSE 8080
RUN useradd --system --uid 10001 warmroute && mkdir -p /data && chown warmroute /data
USER warmroute
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import os,urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:%s/api/health' % os.environ.get('PORT','8080')).status==200 else 1)"
CMD ["python", "run.py"]
