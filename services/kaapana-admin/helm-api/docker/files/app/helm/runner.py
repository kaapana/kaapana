import asyncio
import logging
import time

from app.helm.exceptions import HelmError

logger = logging.getLogger(__name__)


async def run(binary: str, *arguments: str, timeout_s: float) -> tuple[int, str, str]:
    """Run helm and return its exit code, its output and its error text.

    It raises HelmError when helm gives no answer. Helm then cannot be started, does not finish in time, or is
    ended by a signal.
    """
    started = time.monotonic()
    try:
        process = await asyncio.create_subprocess_exec(
            binary,
            *arguments,
            # Helm reads values from its input when a values file is named "-". The server has no input to give it.
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as error:
        raise HelmError(f"helm cannot be started: {error}") from error
    no_answer = None
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout_s)
    except TimeoutError:
        # A timeout is no answer, whatever exit code helm has by then.
        no_answer = f"helm {arguments[0]} did not finish within {timeout_s:g} seconds."
    finally:
        # Kill a helm process that still runs after a timeout or a cancelled request, so that it stops using the CPU.
        if process.returncode is None:
            process.kill()
            await process.wait()
    returncode = process.returncode
    logger.info("helm %s exited with code %s after %.1f s", " ".join(arguments), returncode, time.monotonic() - started)
    # The exit code is negative when a signal ended helm. Helm then had no chance to report a result.
    if no_answer is None and returncode < 0:
        no_answer = f"helm {arguments[0]} was ended by signal {-returncode}."
    if no_answer is not None:
        raise HelmError(no_answer)
    return returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace").strip()
