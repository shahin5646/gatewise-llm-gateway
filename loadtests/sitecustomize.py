"""Ensure spawned Windows uvicorn workers use SelectorEventLoop for psycopg async."""

import asyncio
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
