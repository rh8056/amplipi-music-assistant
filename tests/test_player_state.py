"""Focused state handoff tests without a running Music Assistant server."""

import asyncio
import importlib.util
import sys
import types
import unittest
from enum import Enum
from pathlib import Path
from unittest.mock import AsyncMock, patch


class PlaybackState(Enum):
    IDLE = "idle"
    PLAYING = "playing"
    PAUSED = "paused"


class PlayerFeature(Enum):
    POWER = "power"
    VOLUME_SET = "volume_set"
    VOLUME_MUTE = "volume_mute"
    PAUSE = "pause"
    SET_MEMBERS = "set_members"
    PLAY_MEDIA = "play_media"


class PlayerType(Enum):
    PLAYER = "player"


class PlayerCommandFailed(Exception):
    pass


class Player:
    def __init__(self, provider, player_id):
        self.provider = provider
        self.player_id = player_id
        self.mass = provider.mass
        self._attr_current_media = None
        self._attr_playback_state = PlaybackState.IDLE

    def update_state(self):
        pass


class PlayerMedia:
    def __init__(self, uri, source_id, duration=None):
        self.uri = uri
        self.source_id = source_id
        self.duration = duration


def load_player_class():
    """Supply the MA models needed to import the player under test."""
    models = types.ModuleType("music_assistant_models")
    models.__path__ = []
    models_player = types.ModuleType("music_assistant_models.player")
    models_player.DeviceInfo = lambda **kwargs: types.SimpleNamespace(**kwargs)
    models_enums = types.ModuleType("music_assistant_models.enums")
    models_enums.PlaybackState = PlaybackState
    models_enums.PlayerFeature = PlayerFeature
    models_enums.PlayerType = PlayerType
    models_errors = types.ModuleType("music_assistant_models.errors")
    models_errors.PlayerCommandFailed = PlayerCommandFailed
    assistant = types.ModuleType("music_assistant")
    assistant.__path__ = []
    assistant_models = types.ModuleType("music_assistant.models")
    assistant_models.__path__ = []
    assistant_player = types.ModuleType("music_assistant.models.player")
    assistant_player.Player = Player
    assistant_player.PlayerMedia = PlayerMedia
    for module in (
        models, models_player, models_enums, models_errors, assistant, assistant_models, assistant_player
    ):
        sys.modules[module.__name__] = module
    path = Path(__file__).resolve().parents[1] / "ma_provider/amplipi/player.py"
    spec = importlib.util.spec_from_file_location("amplipi_player_under_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.AmpliPiPlayer


AmpliPiPlayer = load_player_class()


class FakeProvider:
    instance_id = "amplipi-test"

    def __init__(self):
        self.mass = types.SimpleNamespace(player_queues=types.SimpleNamespace(get=lambda _: None))
        self.warnings = []
        self.logger = types.SimpleNamespace(
            isEnabledFor=lambda _: False,
            warning=lambda *args: self.warnings.append(args),
        )
        self.source_state = "stopped"
        self.source_info_missing = False
        self.source_id = 0
        self.stream_id = 10
        self.stream_url = None
        self.stream_name = "External Media"
        self.writes = []

    def _extract_firmware_version(self, data):
        return None

    def get_all_mass_players(self):
        return []

    async def _request(self, host, method, path, payload=None):
        if method == "GET":
            return {
                "zones": [{"id": 1, "source_id": self.source_id, "mute": False, "vol_f": 0.2}],
                "sources": [{
                    "id": 0,
                    "input": f"stream={self.stream_id}",
                    "info": None if self.source_info_missing else {"state": self.source_state},
                }],
                "streams": [{"id": self.stream_id, "url": self.stream_url, "name": self.stream_name}],
            }
        self.writes.append((method, path, payload))
        if method == "PATCH" and path == "/api/zones/1" and "source_id" in payload:
            self.source_id = payload["source_id"]
        return {}


class PlayerStateTests(unittest.TestCase):
    def make_player(self):
        provider = FakeProvider()
        player = AmpliPiPlayer(provider, "zone-1", "amplipi.local", 1, "Zone 1", 0, 0.2)

        return player, provider

    def test_delayed_stream_change_preserves_ma_media_and_queue(self):
        async def scenario():
            player, provider = self.make_player()
            media = PlayerMedia("http://ma/track", "ma-queue-1")
            await player.play_media(media)
            self.assertEqual(player._attr_playback_state, PlaybackState.IDLE)
            self.assertEqual(player.poll_interval, 1)
            provider.stream_id = 11
            provider.source_state = "playing"
            await player.poll()
            self.assertIs(player._attr_current_media, media)
            self.assertEqual(player._attr_active_source, "ma-queue-1")
            self.assertEqual(player._attr_playback_state, PlaybackState.PLAYING)

        asyncio.run(scenario())

    def test_command_success_does_not_fake_playing_state(self):
        async def scenario():
            player, provider = self.make_player()
            provider.source_state = "buffering"
            await player.play_media(PlayerMedia("http://ma/track", "ma-queue-1"))
            self.assertEqual(player._attr_playback_state, PlaybackState.IDLE)
            self.assertEqual(
                [(method, path) for method, path, _ in provider.writes],
                [("POST", "/api/play"), ("PATCH", "/api/zones/1")],
            )

        asyncio.run(scenario())

    def test_announcement_exit_does_not_reenter_restoration(self):
        async def scenario():
            player, provider = self.make_player()
            provider.source_state = "playing"
            player._announce_source_active = True
            player._resume_after_announce = True
            player._attr_playback_state = PlaybackState.PLAYING
            await asyncio.wait_for(player.poll(), timeout=1)
            self.assertFalse(player._announce_source_active)
            self.assertFalse(player._resume_after_announce)

        asyncio.run(scenario())

    def test_unconfirmed_play_expires_without_stale_queue_state(self):
        async def scenario():
            player, provider = self.make_player()
            await player.play_media(PlayerMedia("http://ma/track", "ma-queue-1"))
            player._pending_media_until = 0.0
            await player.poll()
            self.assertIsNone(player._attr_current_media)
            self.assertIsNone(player._attr_active_source)
            self.assertEqual(len(provider.warnings), 1)

        asyncio.run(scenario())

    def test_missing_optional_source_info_does_not_break_poll(self):
        async def scenario():
            player, provider = self.make_player()
            provider.source_info_missing = True
            await player.poll()
            self.assertEqual(player._attr_playback_state, PlaybackState.IDLE)

        asyncio.run(scenario())

    def test_flow_clock_survives_track_boundaries_and_queue_tail(self):
        async def scenario():
            player, provider = self.make_player()
            provider.source_state = "playing"
            media = PlayerMedia("http://ma/flow/playlist.flac", "ma-queue-1", duration=60)
            provider.stream_url = media.uri
            provider.mass.player_queues.get = lambda _: types.SimpleNamespace(
                current_item=media, next_item=None, elapsed_time=60
            )
            self.assertTrue(player.requires_flow_mode)
            with patch("amplipi_player_under_test.time") as clock:
                clock.time.return_value = 1000
                clock.monotonic.return_value = 100
                await player.play_media(media)
                for position in range(1, 601):
                    clock.monotonic.return_value = 100 + position
                    await player.poll()
                self.assertEqual(player._attr_elapsed_time, 600)
            self.assertIs(player._attr_current_media, media)
            self.assertEqual(player._attr_playback_state, PlaybackState.PLAYING)
            provider.source_state = "stopped"
            await player.poll()
            self.assertEqual(player._attr_playback_state, PlaybackState.IDLE)
            self.assertEqual([path for _, path, _ in provider.writes], ["/api/play", "/api/zones/1"])

        asyncio.run(scenario())

    def test_reused_file_player_requires_matching_url_and_resets_clock(self):
        async def scenario():
            player, provider = self.make_player()
            provider.source_state = "playing"
            first = PlayerMedia("http://ma/flow/first.flac", "ma-queue-1")
            second = PlayerMedia("http://ma/flow/second.flac", "ma-queue-1")
            provider.stream_url = first.uri
            await player.play_media(first)
            player._attr_elapsed_time = 123
            await player.play_media(second)
            self.assertIsNone(player._attr_current_media)
            self.assertEqual(player._attr_playback_state, PlaybackState.IDLE)
            provider.stream_url = second.uri
            await player.poll()
            self.assertIs(player._attr_current_media, second)
            self.assertEqual(player._attr_elapsed_time, 0)

        asyncio.run(scenario())

    def test_queue_media_resolves_with_music_assistant_resolver(self):
        async def scenario():
            player, provider = self.make_player()
            media = PlayerMedia("library://track/12", "ma-queue-1")
            stream_url = "http://ma/flow/playlist.flac"
            resolver = AsyncMock(return_value=stream_url)
            provider.mass.streams = types.SimpleNamespace(resolve_stream_url=resolver)
            await player.play_media(media)
            resolver.assert_awaited_once_with(player.player_id, media)
            self.assertEqual(provider.writes[0][2]["media"], stream_url)

        asyncio.run(scenario())

    def test_poll_started_before_play_cannot_overwrite_new_stream(self):
        async def scenario():
            player, provider = self.make_player()
            read_started = asyncio.Event()
            release_read = asyncio.Event()
            request = provider._request

            async def delay_first_read(host, method, path, payload=None):
                response = await request(host, method, path, payload)
                if method == "GET" and not read_started.is_set():
                    read_started.set()
                    await release_read.wait()
                return response

            provider._request = delay_first_read
            old_poll = asyncio.create_task(player.poll())
            await read_started.wait()
            media = PlayerMedia("http://ma/flow/playlist.flac", "ma-queue-1")
            provider.stream_id = 11
            provider.stream_url = media.uri
            provider.source_state = "playing"
            await player.play_media(media)
            release_read.set()
            await old_poll
            self.assertIs(player._attr_current_media, media)
            self.assertEqual(player.last_stream_id, 11)
            self.assertEqual(player._attr_playback_state, PlaybackState.PLAYING)

        asyncio.run(asyncio.wait_for(scenario(), timeout=1))

    def test_announcement_preserves_music_and_poll_does_not_change_routing(self):
        async def scenario():
            player, provider = self.make_player()
            media = PlayerMedia("http://ma/flow/playlist.flac", "ma-queue-1")
            provider.stream_url = media.uri
            provider.source_state = "playing"
            await player.play_media(media)
            player._attr_elapsed_time = 90
            provider.stream_name = "Announcement"
            provider.stream_url = "http://ha/chime.mp3"
            provider.stream_id = 11
            provider.writes.clear()
            await player.poll()
            self.assertEqual(provider.writes, [])
            self.assertEqual(player._attr_playback_state, PlaybackState.PAUSED)
            self.assertIs(player._attr_current_media, media)
            self.assertEqual(player._attr_elapsed_time, 90)

        asyncio.run(scenario())

    def test_stop_leaves_reused_home_assistant_stream_intact(self):
        async def scenario():
            player, provider = self.make_player()
            media = PlayerMedia("http://ma/flow/playlist.flac", "ma-queue-1")
            provider.stream_url = media.uri
            provider.source_state = "playing"
            await player.play_media(media)
            provider.stream_url = "http://ha/chime.mp3"
            await player.stop()
            self.assertFalse(any(method == "DELETE" for method, _, _ in provider.writes))
            self.assertIsNone(player._attr_current_media)
            self.assertIsNone(player._attr_active_source)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
