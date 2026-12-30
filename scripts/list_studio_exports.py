"""List the video copies an earlier version left in the S3 storage. Read only.

They are named studio_export_…; nothing deletes them. Today's copies lie below
studio_exports/ and are cleared by routes/studio/studio_exports.py.

    docker compose exec -T odysseus python scripts/list_studio_exports.py
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import src.s3_utils as s3  # noqa: E402

PREFIX = "studio_export_"


def main() -> None:
    found = sorted(asyncio.run(s3.list_objects(PREFIX)), key=lambda item: item[2])
    for name, size, date in found:
        print(f"{date:%Y-%m-%d}  {size / 1e6:8.1f} MB  {name}")
    print(f"{len(found)} files, {sum(size for _, size, _ in found) / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
