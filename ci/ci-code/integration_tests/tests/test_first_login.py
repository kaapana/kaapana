# test_first_login.py
import os

import pytest
from integration_tests.utils.KaapanaPlaywrightDriver import KaapanaPlaywrightDriver


@pytest.mark.asyncio
async def test_first_login(driver: KaapanaPlaywrightDriver, host: str):
    await driver.goto(f"http://{host}")

    password_already_set = await driver.login("kaapana", "admin")
    if password_already_set and os.getenv("CI_EXEC_REDEPLOY") == "true":
        pytest.skip("The redeployed platform kept its data, so the admin password is already set.")
    assert not password_already_set
    assert await driver.login("kaapana", "kaapana")

    # Set new password
    await driver.set_new_password("admin")

    await driver.reset_session()
    await driver.goto(f"http://{host}")

    # Admin password may already be set
    assert await driver.login("kaapana", "admin"), "Login after setting new password failed"
