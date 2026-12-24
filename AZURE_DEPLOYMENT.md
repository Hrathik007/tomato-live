# Azure evaluator deployment

The evaluator stack runs on one Azure for Students Ubuntu VM in Korea Central. Docker Compose runs FastAPI, the Celery dispatch worker, maintenance, PostgreSQL and Redis. Tailscale Funnel provides public HTTPS at [the API](https://tomato-live-kr.tailf48153.ts.net/). The API binds to host loopback, and PostgreSQL and Redis have no host-published ports. The network security group permits SSH from the operator's current IPv4 /32 only.

## Configuration

The approved VM is Standard_B2ls_v2 with 2 vCPUs, 4 GiB RAM, Ubuntu 24.04 x64, a 64 GiB Standard SSD LRS OS disk and one Standard static public IPv4 address. The VM uses burstable CPU credits. The Azure for Students spending limit remains on. Never upgrade the subscription or enable paid Gemini billing. Use the free Tailscale Personal plan.

The application uses `docker-compose.yml` and `docker-compose.azure.yml`. The override limits database pools and worker concurrency for the VM, binds the API to loopback and leaves migrations to an explicit release step. Containers restart automatically and the named volumes retain PostgreSQL and Redis AOF data across container restarts. A VM or disk loss still requires a separate backup and recovery plan.

## Release procedure

1. Install Docker Engine, Docker Compose v2 and Tailscale from their official sources on Ubuntu.
2. Transfer the audited project and privately provision a `.env` with a strong JWT secret, PostgreSQL password, the assessment's required webhook signing value, `APP_ENV=production`, `ENABLE_EVAL_HOOKS=true`, and the free-tier Gemini key and model. Keep the file mode at 600. Never commit or paste these values.
3. From the project directory run the following commands. The migration must succeed before starting the application.

```sh
sudo docker compose -f docker-compose.yml -f docker-compose.azure.yml config --quiet
sudo docker compose -f docker-compose.yml -f docker-compose.azure.yml build
sudo docker compose -f docker-compose.yml -f docker-compose.azure.yml up -d --wait postgres redis
sudo docker compose -f docker-compose.yml -f docker-compose.azure.yml run --rm --no-deps api migrate
sudo docker compose -f docker-compose.yml -f docker-compose.azure.yml up -d --no-build --wait
sudo tailscale funnel --bg 8000
```

4. Check `/live`, `/ready`, `/docs` and `/tracking-demo` over HTTPS. Funnel requires a personal tailnet with MagicDNS, HTTPS and Funnel enabled. DNS propagation can take several minutes.
5. Run the evaluator checks with the matching webhook secret in the local private environment. Do not print the environment.

```sh
python scripts/verify_deployment.py --base-url https://tomato-live-kr.tailf48153.ts.net
python scripts/simulator.py --base-url https://tomato-live-kr.tailf48153.ts.net --http-only --orders 200 --riders 100 --customers 200 --duration-seconds 60 --concurrency 40 --center-lat 37.7749 --center-lng -122.4194
python scripts/simulator.py --base-url https://tomato-live-kr.tailf48153.ts.net --http-only --orders 300 --riders 100 --customers 300 --duration-seconds 120 --concurrency 40
```

The evaluator hook can mint role tokens and is intentionally enabled for this isolated assessment. Public access exposes it to abuse. Disable the hook when evaluation is complete, and monitor request rates, resource usage and credit consumption during evaluation. HTTP-only simulator runs cannot inspect database invariants. Check the private database separately.

## Cost controls

The published Korea Central rates used for the December 24 estimate were USD 0.052/hour for compute, USD 4.80/month for E6 LRS storage and USD 0.005/hour for the static IPv4. Continuous service through January 31, 2027 is approximately USD 58.4 at those rates, plus the brief East Asia test deployment, disk transactions and any chargeable egress. A USD 15 variable-usage allowance gives a planning estimate of about USD 73.4. These are estimates and can change with traffic and pricing.

The subscription budget is USD 80 with actual-cost notifications at USD 50, 65, 75 and 80. Azure calendar-year budgets reset on January 1. Add December and January consumption when checking the cumulative target. Budget notifications can be delayed and do not stop the VM. The spending limit protects the student-credit ceiling, which is separate from the USD 80 target. Check the [Azure Sponsorships balance](https://www.microsoftazuresponsorships.com/Balance) and Cost Management regularly. The old East Asia test VM and its disk, IP and networking resources were removed after Korea verification.

## Operational checks

Use Azure Monitor for CPU and CPU-credit metrics, and inspect available RAM and disk space on the VM with `free -m` and `df -h /`. Inspect container health with the Compose `ps` command. Public Funnel traffic is bandwidth-limited, so measured public latencies include the relay and client network. Keep backups private and never expose database ports.
