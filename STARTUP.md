# Quant Trader startup modes

## 1. Production Docker deployment

Use the existing compose file when deploying on the Linux server with existing MongoDB, MySQL, and TradingAgents-CN:

```bash
docker compose up -d --build
```

This mode expects:

- `.env`
- `/home/wzc/data/TradingAgents-CN`
- Docker networks `mongodb_default` and `mysql_default`
- MongoDB host from `.env`, default `mongodb_container`
- MySQL host from `.env`, default `mysql`

The frontend is exposed on `http://<server-ip>:8090`, and the backend on port `8888`.

## 2. Simple Docker startup

Use this when you only want the app to come up without existing external Docker networks:

```bash
docker compose -f docker-compose.simple.yml up -d --build
```

This starts only the Quant Trader backend and frontend. MongoDB, MySQL, and TradingAgents-CN are not required for basic UI and simulated-account pages. Features that need those services will degrade or return empty data.

## 3. Local development startup

Windows PowerShell:

```powershell
.\scripts\start-dev.ps1
```

Linux/macOS shell:

```bash
sh scripts/start-dev.sh
```

This starts FastAPI on `http://localhost:8888` and Vite on `http://localhost:5173`.

## Runtime dependencies

Required for the basic app:

- Python 3.11
- Node.js 20
- SQLite, stored under `data/quant.db`

Optional but used by specific features:

- MongoDB: saved settings, API keys, screening results
- MySQL: real-account holdings, transactions, account summary, daily PnL
- TradingAgents-CN: AI stock analysis
- External market data services used by AkShare, BaoStock, Tencent/Sina/Eastmoney endpoints

## 4. WSL Docker with local dependencies

Run these commands in the Windows terminal where `wsl --list` shows `Ubuntu`:

```cmd
wsl -d Ubuntu
```

Then inside Ubuntu:

```bash
cd /mnt/d/project/quant-trader
docker compose -f docker-compose.wsl.yml up -d --build
```

If your Docker installation uses the legacy compose binary:

```bash
docker-compose -f docker-compose.wsl.yml up -d --build
```

This mode starts frontend, backend, MySQL, and MongoDB. It is the recommended local Docker mode for testing real-account buy/sell flows.

URLs:

- Frontend: `http://localhost:8090`
- Backend: `http://localhost:8888`
- MySQL: `localhost:3306`, user `root`, password `root`, database `home`
- MongoDB: `localhost:27017`, user `root`, password `example`

Useful checks:

```bash
docker compose -f docker-compose.wsl.yml ps
docker compose -f docker-compose.wsl.yml logs -f quant-backend
curl http://localhost:8888/
curl http://localhost:8888/api/mysql/holdings
```