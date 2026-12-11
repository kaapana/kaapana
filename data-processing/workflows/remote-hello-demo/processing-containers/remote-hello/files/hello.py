import os
import platform
import socket
import sys
import time
from datetime import datetime, timezone

SLEEP_SECONDS = int(os.getenv("SLEEP_SECONDS", "5"))
EXIT_CODE = int(os.getenv("EXIT_CODE", "0"))

print(f"hello from container {socket.gethostname()}, kernel {platform.release()}")
print(f"started at {datetime.now(timezone.utc).isoformat()}")
for second in range(SLEEP_SECONDS):
    print(f"working {second + 1}/{SLEEP_SECONDS}", flush=True)
    time.sleep(1)
print(f"finished at {datetime.now(timezone.utc).isoformat()}, exit code {EXIT_CODE}")
sys.exit(EXIT_CODE)
