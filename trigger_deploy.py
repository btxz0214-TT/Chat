#!/usr/bin/env python3
"""Queue AI Builders deployment (POST /v1/deployments). Reads deploy-config.json + .env."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

CONFIG_PATH = Path(__file__).resolve().parent / "deploy-config.json"
BASE = "https://space.ai-builders.com/backend/v1/deployments"


def load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def main() -> int:
    load_dotenv(Path(__file__).resolve().parent / ".env")
    token = os.environ.get("AI_BUILDER_TOKEN", "").strip()
    if not token:
        print("Missing AI_BUILDER_TOKEN (set in environment or .env)", file=sys.stderr)
        return 1

    if not CONFIG_PATH.is_file():
        print(
            f"Missing {CONFIG_PATH.name}. Copy deploy-config.example.json, edit values, save as deploy-config.json.",
            file=sys.stderr,
        )
        return 1

    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    body = {
        "repo_url": cfg["repo_url"],
        "service_name": cfg["service_name"],
        "branch": cfg["branch"],
        "port": int(cfg.get("port", 8000)),
    }
    if cfg.get("env_vars"):
        body["env_vars"] = cfg["env_vars"]
    if cfg.get("streaming_log_timeout_seconds") is not None:
        body["streaming_log_timeout_seconds"] = cfg["streaming_log_timeout_seconds"]

    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        BASE,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            out = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        print(e.read().decode()[:4000], file=sys.stderr)
        return 1

    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
