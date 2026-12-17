"""Workload for crashsim: N rain tips through weatherpi.db.Database, ACK after each."""

import os
import sys
from datetime import UTC, datetime, timedelta

from weatherpi.db import Database

db = Database(sys.argv[1])
n = int(sys.argv[2])
t0 = datetime(2026, 12, 17, tzinfo=UTC)
for i in range(n):
    db.insert_rain(t0 + timedelta(seconds=i))
    os.write(1, f"ACK {i + 1}\n".encode())
db.close()
