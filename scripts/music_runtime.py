"""Initialize the pinned downloader with project-local cache locations."""
import os
import asyncio
import sys

from project_paths import APP, ROOT, configure_environment

configure_environment()
os.chdir(APP)
sys.path.insert(0, str(APP))

# Use upstream's registration order; importing main does not launch its UI.
import main as upstream
from creart import it
from src.api import WebAPI
from src.config import Config
from src.wrapper import WrapperClient


async def close_clients():
    api = it(WebAPI)
    await api.client.aclose()
    if api.download_client is not None:
        await api.download_client.aclose()
    await it(WrapperClient).close()


def run(coroutine):
    try:
        return upstream.loop.run_until_complete(coroutine)
    finally:
        pending = [task for task in asyncio.all_tasks(upstream.loop) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            upstream.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        upstream.loop.run_until_complete(close_clients())
        upstream.loop.close()
