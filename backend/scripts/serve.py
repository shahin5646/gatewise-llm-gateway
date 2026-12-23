"""Start the Gatewise FastAPI gateway with SelectorEventLoop on Windows."""

import asyncio
import os
import sys
from pathlib import Path

import uvicorn

BACKEND_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = str(BACKEND_DIR / "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)


def main() -> None:
    """Run the uvicorn server on 127.0.0.1:8000 (or GATEWISE_HOST/PORT)."""
    host = os.environ.get("GATEWISE_HOST", "127.0.0.1")
    port = int(os.environ.get("GATEWISE_PORT", "8000"))
    config = uvicorn.Config("app.main:app", host=host, port=port)
    server = uvicorn.Server(config)
    if sys.platform == "win32":
        asyncio.run(server.serve(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(server.serve())


if __name__ == "__main__":
    main()
