"""Run the daily paper bots on Modal (modal.com) so your computer can stay off.

One-time setup (on your computer, inside the kitebot folder, venv active):
    pip install modal
    modal setup                                   # log in to Modal in the browser
    modal secret create kitebot ANTHROPIC_API_KEY=sk-ant-...   # or NONE=1 to skip claude_picks
    modal deploy modal_app.py                     # schedules the daily run

Test it once now:            modal run modal_app.py
See the latest reports:      modal volume get kitebot-state reports ./modal_reports

Runs Monday to Friday at 16:15 IST. Paper trading only: this never places real orders.
Risk settings come from .env.example (the non-secret lines); secrets only from the Modal secret.
"""
import modal

app = modal.App("kitebot")

image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install_from_requirements("requirements.txt")
    .add_local_file(".env.example", "/root/.env.example")
    .add_local_python_source("kitebot")
)
volume = modal.Volume.from_name("kitebot-state", create_if_missing=True)
SECRET_KEYS = {"ANTHROPIC_API_KEY", "KITE_API_KEY", "KITE_API_SECRET"}


def _load_public_settings(path="/root/.env.example"):
    import os
    for line in open(path):
        line = line.split("#", 1)[0].strip()
        if "=" not in line:
            continue
        k, v = (x.strip() for x in line.split("=", 1))
        if k and v and k not in SECRET_KEYS:
            os.environ.setdefault(k, v)
    os.environ["LIVE_TRADING_ENABLED"] = "false"      # never live from the cloud
    os.environ["TZ"] = "Asia/Kolkata"                 # cloud machines run on UTC
    import time; time.tzset()


@app.function(image=image, volumes={"/vol": volume}, secrets=[modal.Secret.from_name("kitebot")],
              schedule=modal.Cron("15 16 * * 1-5", timezone="Asia/Kolkata"), timeout=1800)
def daily():
    import os
    _load_public_settings()
    os.chdir("/vol")
    from kitebot.__main__ import main
    try:
        main(["daily"])
    finally:
        volume.commit()


@app.local_entrypoint()
def run_once():
    daily.remote()
