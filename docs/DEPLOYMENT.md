# Deploying WarmRoute

WarmRoute is one Python process that serves the website, the API and the live event stream, and stores everything in one folder (`DATA_DIR`: a SQLite database plus photos). That makes it simple for a department to run and audit.

## What a production deployment needs

1. **HTTPS.** Phones only share GPS and the camera with secure pages, and the session cookie must be `Secure`. Put WarmRoute behind a reverse proxy or load balancer that terminates TLS, set `PUBLIC_URL=https://your-domain`, and set `TRUST_PROXY=true` so client IPs (for login rate limiting) and the scheme are read from `X-Forwarded-*`.
2. **A road routing provider**: AWS credentials with Amazon Location Service (`AWS_ENABLED=true`), or a Google Maps Platform key with only the Routes API enabled, restricted to the server's outbound IP, in `GOOGLE_MAPS_API_KEY`, or both.
3. **A map tile service.** OpenStreetMap's public tiles are for light use only. Point `TILE_URL` at your own tile server or a commercial provider, and update `TILE_ATTRIBUTION`.
4. **Backups of `DATA_DIR`.** Use SQLite's online backup, which is safe while the server runs: `sqlite3 data/warmroute.db ".backup backup.db"`, or `scripts/backup.sh` to copy a compressed backup to S3. Copy `data/photos/` too (not needed with `PHOTO_STORE=s3`). Photos are deleted 7 days after a rescue closes.
5. **Long-lived connections.** The live stream (`/api/stream`) is a long HTTP response. Set proxy read timeouts above 60 s and disable response buffering for that path (nginx: `proxy_buffering off;`). The server sends a keep-alive every 20 s.

## Single server (any Linux VM)

```bash
git clone https://github.com/Tanishgehlot05/warm-route.git && cd warm-route
cp .env.example .env    # set GOOGLE_MAPS_API_KEY, PUBLIC_URL, TRUST_PROXY=true
python3 run.py --host 127.0.0.1 --port 8080
```

Run it under systemd (`Restart=always`) and put nginx or Caddy in front for HTTPS. The first start prints the one-time administrator setup link to the log. If it is lost, restart: a new link is printed whenever no administrator exists yet.

Example nginx location for the stream:

```nginx
location /api/stream {
    proxy_pass http://127.0.0.1:8080;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_buffering off;
    proxy_read_timeout 3600s;
}
location / {
    proxy_pass http://127.0.0.1:8080;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

## Container

```bash
docker build -t warmroute .
docker run -d --name warmroute -p 8080:8080 -v warmroute-data:/data --env-file .env warmroute
docker logs warmroute   # shows the first-run setup link
```

The real site and the demo side by side (8080 and 8081, separate data folders; settings in `.env.real` and `.env.demo`):

```bash
docker compose up -d --build
```

## AWS

The AWS deployment keeps the single-process design: one EC2 instance runs the real site and the demo as two containers, SQLite lives on its own EBS volume, and CloudFront provides HTTPS. Everything is in one CloudFormation template, [`infra/template.yaml`](../infra/template.yaml), and [AWS_SETUP.md](AWS_SETUP.md) walks through it from an empty account.

The AWS features inside the app (Amazon Location routing, S3 photos and archive, SNS alerts and texts, Polly spoken alerts, Rekognition photo checks, CloudWatch metrics, Parameter Store settings) work on any host with AWS credentials and `pip install -r requirements.txt`; see the AWS section of the README.

## Operating notes

- **Administrators:** invite one operator per participating shelter (Operators screen), and set missing shelter locations (Shelters screen) before the night shift.
- **Operators** should keep the dashboard open and allow notifications. Unanswered requests move on after 5 minutes.
- **The DUSIB data screen** shows whether bed counts are current. When it is stale, shelters are still asked in order of distance, and no free-bed numbers are shown.
- **Audit log:** every account change, decision and rescue event is recorded with time and actor.
