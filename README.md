# Deeply free AI API

A local OpenAI-compatible server for DeepAI Code. Put your own DeepAI API keys in the
dashboard and point any OpenAI-compatible client at your machine — no key leaves your computer.

- **Dashboard:** add/remove keys, see live quota ("Theos"), provision keys, refresh daily grants.
- **OpenAI API:** `http://127.0.0.1:6748/v1` — chat completions, models, file uploads.
- **Local only:** keys and settings stay in `data/` on your disk.

> Not affiliated with DeepAI. You need your own DeepAI account and API key(s); this project
> does not create accounts or grant quota.

## Requirements

- Python 3.11 or newer
- Windows, Linux or macOS

## Run it

**Windows** — double-click or run in a terminal:

```bat
start.bat
```

**Linux / macOS:**

```bash
chmod +x start.sh
./start.sh
```

The first run sets everything up for you: it creates `.env` from `.env.example`, creates
`data/`, builds a virtual environment in `.venv` and installs the few required packages.
Later runs start instantly and only reinstall when something is missing.

When you see this, the server is ready:

```text
Chat completions API ready at http://127.0.0.1:6748/v1/chat/completions
```

## Use it

1. Open the dashboard: **http://127.0.0.1:6748/**
2. Add at least one DeepAI API key.
3. Point your client at the proxy:

```text
Base URL: http://127.0.0.1:6748/v1
API key:  any value (the proxy uses the keys from the dashboard)
```

Quick test:

```bash
curl http://127.0.0.1:6748/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d "{\"model\":\"kimi-k3.1-pro\",\"messages\":[{\"role\":\"user\",\"content\":\"Say OK\"}]}"
```

Model ids come from the dashboard's model list (or `GET /v1/models`). The dashboard's
**Open models.json** button builds a ready-to-use config for the Pi harness.

## Settings

Everything lives in `.env` (created on first run). The defaults are fine for local use:

| Setting | Default | What it does |
| --- | --- | --- |
| `HOST` | `127.0.0.1` | Network interface to listen on |
| `PORT` | `6748` | Port to listen on |
| `DASHBOARD_TOKEN` | *(empty)* | Optional password for the dashboard |
| `WAITRESS_THREADS` | `16` | How many conversations can be in flight at once (each stream holds one thread) |
| `ATTACHMENT_TTL_SECONDS` | `604800` | Delete uploaded files after a week; `0` keeps them |

To change the port, edit `PORT` in `.env` and start again.

Optional: image resizing needs Pillow — `.venv/Scripts/python -m pip install Pillow`
(Windows) or `.venv/bin/python -m pip install Pillow` (Linux/macOS). Without it,
images are simply sent as-is.

## Troubleshooting

| Problem | Fix |
| --- | --- |
| `503 no_api_keys_configured` | Add a key in the dashboard (or enable a disabled one) |
| `429 theos_insufficient` / `machine_bound` | Your daily quota is used up — wait for the refresh time in the message |
| `429 session_busy` | DeepAI's capacity is full — just retry in a moment |
| Port already in use | Change `PORT` in `.env` |
| `400 model_not_found` | Pick a model id from the dashboard's list |

## Notes

- Keys are stored unencrypted in `data/` (they must be replayed to DeepAI). Keep the folder
  private and don't commit it.
- The proxy has no login of its own: anyone who can reach the port can use your keys. The
  default `127.0.0.1` bind keeps it on your machine.
- DeepAI's Terms of Service restrict third-party clients. Use it with your own account, at
  your own discretion.
