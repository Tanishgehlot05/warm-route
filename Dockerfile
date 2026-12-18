# WarmRoute: one small container, standard library only.
FROM python:3.12-slim
WORKDIR /app
COPY warmroute ./warmroute
COPY web ./web
COPY run.py ./
ENV DATA_DIR=/data PORT=8080 PYTHONUNBUFFERED=1
VOLUME ["/data"]
EXPOSE 8080
RUN useradd --system --uid 10001 warmroute && mkdir -p /data && chown warmroute /data
USER warmroute
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/api/health').status==200 else 1)"
CMD ["python", "run.py"]
