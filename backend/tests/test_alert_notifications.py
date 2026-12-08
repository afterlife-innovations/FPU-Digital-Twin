import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.config import settings
from app.services.alert_notifications import (
    _active_alert_categories,
    dispatch_new_anomalies,
)


class PackVoltageAlertTests(unittest.IsolatedAsyncioTestCase):
    async def test_threshold_alert_sends_once_and_rearms_after_recovery(self):
        pack_id = "test-pack-voltage-alert"
        _active_alert_categories.pop(pack_id, None)

        client = AsyncMock()
        client.get.return_value = SimpleNamespace(is_error=False, status_code=200)
        client_context = MagicMock()
        client_context.__aenter__ = AsyncMock(return_value=client)
        client_context.__aexit__ = AsyncMock(return_value=False)

        try:
            with (
                patch.object(settings, "callmebot_api_key", "test-key"),
                patch.object(settings, "callmebot_phone", "+10000000000"),
                patch(
                    "app.services.alert_notifications.httpx.AsyncClient",
                    return_value=client_context,
                ),
            ):
                await dispatch_new_anomalies(pack_id, "now", {}, 24.85)
                await dispatch_new_anomalies(pack_id, "now", {}, 24.84)
                await dispatch_new_anomalies(pack_id, "now", {}, 24.86)
                await dispatch_new_anomalies(pack_id, "now", {}, 24.85)

            self.assertEqual(client.get.await_count, 2)
            first_message = client.get.await_args_list[0].kwargs["params"]["text"]
            self.assertIn("24.85 V", first_message)
            self.assertIn("Charge the pack.", first_message)
        finally:
            _active_alert_categories.pop(pack_id, None)


if __name__ == "__main__":
    unittest.main()
