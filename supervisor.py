#!/usr/bin/env python3
"""
supervisor.py - Start all services for the AHU platform
"""
import os
import subprocess
import time
import signal
import sys

# Set up logging
os.makedirs("/app/logs", exist_ok=True)

services = [
    ("Market Poller", ["python", "market_poller.py"], "/app/logs/market_poller.log"),
    ("Feature Service", ["python", "-m", "uvicorn", "feature_service:app", "--host", "0.0.0.0", "--port", "6908"], "/app/logs/feature_service.log"),
    ("Main Backend", ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "6900"], "/app/logs/main.log"),
]

procs = []

def cleanup(sig=None, frame=None):
    print("\n[INFO] Shutting down services...")
    for name, proc in zip([s[0] for s in services], procs):
        if proc and proc.poll() is None:
            print(f"  Stopping {name}...")
            proc.terminate()
    time.sleep(1)
    for name, proc in zip([s[0] for s in services], procs):
        if proc and proc.poll() is None:
            proc.kill()
    sys.exit(0)

signal.signal(signal.SIGINT, cleanup)
signal.signal(signal.SIGTERM, cleanup)

print("🚀 Starting AHU services...")
for name, cmd, logfile in services:
    print(f"  Starting {name}...")
    with open(logfile, "a") as log:
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
        procs.append(proc)
    time.sleep(1)

print("[OK] All services started. Monitoring...")

# Monitor processes
while True:
    for i, (name, cmd, logfile) in enumerate(services):
        if procs[i].poll() is not None:
            print(f"[ERROR] {name} exited with code {procs[i].returncode}")
            # Restart
            with open(logfile, "a") as log:
                procs[i] = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    time.sleep(5)
