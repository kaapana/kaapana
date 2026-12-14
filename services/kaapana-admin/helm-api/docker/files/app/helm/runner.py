import asyncio
import logging
import time

logger = logging.getLogger(__name__)


async def run(binary: str, *arguments: str, timeout_s: float) -> tuple[int | None, str, str]:
    """Run helm and return its exit code, its output and its error text. The exit code is None after a timeout."""
    started = time.monotonic()
    process = await asyncio.create_subprocess_exec(
        binary,
        *arguments,
        # Helm reads values from its input when a values file is named "-". The server has no input to give it.
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout_s)
        returncode, error = process.returncode, stderr.decode(errors="replace").strip()
    except TimeoutError:
        # A timeout is a failure, whatever exit code helm has by then.
        returncode, stdout = None, b""
        error = f"helm {arguments[0]} did not finish within {timeout_s:g} seconds."
    finally:
        # Kill a helm process that still runs after a timeout or a cancelled request, so that it stops using the CPU.
        if process.returncode is None:
            process.kill()
            await process.wait()
    logger.info("helm %s exited with code %s after %.1f s", " ".join(arguments), returncode, time.monotonic() - started)
    return returncode, stdout.decode(errors="replace"), error
