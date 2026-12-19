import os

# Libraries read these when they load. SmartLex promises that nothing is reported to anyone.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
