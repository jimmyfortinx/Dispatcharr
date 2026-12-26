import asyncio
from unittest import TestCase

from channels.layers import get_channel_layer


class ChannelLayerIsolationTests(TestCase):
    def test_websocket_send_does_not_start_the_asyncio_executor(self):
        """Closing that executor can block for 300 seconds, see settings_test.py."""

        async def send():
            await get_channel_layer().group_send("updates", {"type": "update"})
            return asyncio.get_running_loop()._default_executor

        self.assertIsNone(asyncio.run(send()))
