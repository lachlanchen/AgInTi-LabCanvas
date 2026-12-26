#!/usr/bin/env python3
"""Back up and validate the chat ledgers before a storage recovery review.

Run while intake is paused. This never acknowledges the guard or replays work.
"""

from contextlib import closing
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile


ROOT = Path(__file__).resolve().parents[1]
LEDGERS = {
    "wechat_gui_agent": (
        "wechat_task_queue.jsonl", "wechat_mirror.sqlite", "wechat_memory.sqlite",
        "source_knowledge.sqlite",
    ),
    "wecom_agent": (
        "wecom_task_queue.jsonl", "wecom_member_knowledge.sqlite",
        "wecom_messages.local.sqlite", "wecom_gui_bridge.local.sqlite",
    ),
}


def snapshot_queue(source: Path, destination: Path) -> int:
    with source.with_suffix(source.suffix + ".lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        shutil.copyfile(source, destination)
    seen = set()
    with destination.open(encoding="utf-8") as stream:
        for index, line in enumerate(stream, 1):
            task = json.loads(line)
            if not task.get("id") or not task.get("status") or task["id"] in seen:
                raise ValueError(f"{source.name}: invalid or duplicate task at row {index}")
            seen.add(task["id"])
    if not seen:
        raise ValueError(f"{source.name}: empty queue requires review")
    return len(seen)


def snapshot_db(source: Path, destination: Path) -> None:
    uri = source.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as original, closing(sqlite3.connect(destination)) as backup:
        original.backup(backup, pages=512)
        if not backup.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
            raise ValueError(f"{source.name}: no tables")
        if backup.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError(f"{source.name}: integrity check failed")


def main() -> None:
    os.umask(0o077)
    base = Path.home() / ".local/state/labcanvas/ledger-reviews"
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    if base.stat().st_dev == ROOT.stat().st_dev:
        raise SystemExit("Review snapshots require a separate volume")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = Path(tempfile.mkdtemp(dir=base, prefix=f"{stamp}-"))
    print(f"Private review: {dest}", flush=True)
    for name, (queue, *databases) in LEDGERS.items():
        private = ROOT / "agentic_tools" / name / ".private"
        out = dest / name
        out.mkdir()
        count = snapshot_queue(private / queue, out / queue)
        print(f"{queue}: {count} unique tasks", flush=True)
        for db in databases:
            snapshot_db(private / db, out / db)
            print(f"{db}: integrity ok", flush=True)
        for pattern in ("*-direct-chatops.state.json", "native_text_delivery/*.json", "daily-briefs/**/*.json"):
            for path in private.glob(pattern):
                target = out / path.relative_to(private)
                target.parent.mkdir(exist_ok=True, parents=True)
                shutil.copyfile(path, target)
                if not isinstance(json.loads(target.read_bytes()), dict):
                    raise ValueError(f"{pattern}: invalid state record")
    print("Snapshots checked. Review cursors and receipts separately; guard unchanged.")


if __name__ == "__main__":
    main()
