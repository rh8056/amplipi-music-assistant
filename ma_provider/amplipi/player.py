"""AmpliPi Player implementation for Music Assistant."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
from typing import TYPE_CHECKING, Any

from music_assistant_models.errors import PlayerCommandFailed
from music_assistant_models.player import DeviceInfo
from music_assistant_models.enums import PlaybackState, PlayerFeature, PlayerType

from music_assistant.models.player import Player, PlayerMedia

if TYPE_CHECKING:
    from .provider import AmpliPiPlayerProvider


class AmpliPiPlayer(Player):
    """AmpliPi zone mapped as a Music Assistant player."""

    def __init__(
        self,
        provider: AmpliPiPlayerProvider,
        player_id: str,
        host: str,
        zone_id: int,
        zone_name: str,
        preferred_source_id: int,
        play_vol_f: float,
        firmware_version: str | None = None,
    ) -> None:
        super().__init__(provider, player_id)
        self.host = host
        self.zone_id = zone_id
        self.zone_name = zone_name
        self.preferred_source_id = preferred_source_id
        self.play_vol_f = play_vol_f
        self.firmware_version = firmware_version

        self.last_source_id: int = -1
        self.last_stream_id: int = -1
        self.last_stream_supported_cmds: list[str] = []
        self._transport_lock = asyncio.Lock()
        self._transport_generation = 0
        self._last_clock_tick: float | None = None
        self._media_url: str | None = None
        self._media_source_id = -1
        self._media_stream_id = -1
        self._pending_media: PlayerMedia | None = None
        self._pending_media_until: float = 0.0
        self._sync_leader: str | None = None
        self._announce_source_active: bool = False
        self._resume_after_announce: bool = False
        self._announce_snapshot_valid: bool = False
        self._announce_snapshot_index: int | None = None
        self._announce_snapshot_item_id: str | None = None
        self._announce_snapshot_elapsed: float = 0.0

        # group model: leader has group_members list including itself, followers have synced_to.
        self._attr_group_members = [player_id]
        self._attr_can_group_with = {provider.instance_id}

        self._attr_name = zone_name
        self._attr_type = PlayerType.PLAYER
        self._attr_device_info = DeviceInfo(
            model="AmpliPro",
            manufacturer="MicroNova",
            software_version=firmware_version,
        )
        self._attr_available = True
        self._attr_powered = True
        self._attr_supported_features = {
            PlayerFeature.POWER,
            PlayerFeature.VOLUME_SET,
            PlayerFeature.VOLUME_MUTE,
            PlayerFeature.PAUSE,
            PlayerFeature.SET_MEMBERS,
        }
        play_media_feature = getattr(PlayerFeature, "PLAY_MEDIA", None)
        if play_media_feature is not None:
            self._attr_supported_features.add(play_media_feature)

        # MA beta expects players to advertise at least one output protocol/format.
        # Populate commonly used attribute names for cross-version compatibility.
        for attr_name, value in (
            ("_attr_supported_output_protocols", {"http", "https"}),
            ("_attr_output_protocols", {"http", "https"}),
            ("_attr_supported_output_formats", {"http"}),
            ("_attr_output_formats", {"http"}),
        ):
            if hasattr(self, attr_name):
                setattr(self, attr_name, value)
        self._attr_elapsed_time = 0
        self._attr_elapsed_time_last_updated = time.time()

    @property
    def synced_to(self) -> str | None:
        """Return sync leader player id if this player is grouped as follower."""
        return self._sync_leader

    @property
    def requires_flow_mode(self) -> bool:
        """Keep queue track transitions on the Music Assistant stream server."""
        return True

    def _log_debug(self, msg: str, *args: Any, **kwargs: Any) -> None:
        if self.provider.logger.isEnabledFor(logging.DEBUG):
            self.provider.logger.debug(
                "[zone=%s name=%s] " + msg,
                self.zone_id,
                self.zone_name,
                *args,
                **kwargs,
            )

    def _log_action(self, action: str, **kwargs: Any) -> None:
        """Log high-signal action breadcrumbs for playback debugging."""
        if not self.provider.logger.isEnabledFor(logging.DEBUG):
            return
        details = " ".join(f"{k}={v}" for k, v in kwargs.items())
        self.provider.logger.debug(
            "[zone=%s name=%s] action=%s %s",
            self.zone_id,
            self.zone_name,
            action,
            details,
        )

    async def _set_zone_by_id(self, zone_id: int, payload: dict[str, Any]) -> None:
        """Set a zone by numeric id with PATCH->POST fallback."""
        try:
            await self.provider._request(self.host, "PATCH", f"/api/zones/{zone_id}", payload)
        except Exception:
            await self.provider._request(self.host, "POST", f"/api/zones/{zone_id}", payload)

    @property
    def needs_poll(self) -> bool:
        """Return True: polling is used for zone/source/stream updates."""
        return True

    @property
    def poll_interval(self) -> int:
        """Return polling interval in seconds."""
        return 1 if (
            self._attr_playback_state == PlaybackState.PLAYING
            or self._pending_media is not None
            or self._announce_source_active
        ) else 30

    @staticmethod
    def _parse_stream_id(source_input: str | None) -> int:
        if not source_input:
            return -1
        match = re.search(r"stream=(\d+)", source_input)
        return int(match.group(1)) if match else -1

    def _clear_media(self) -> None:
        """Release the provider's current Music Assistant stream."""
        self._pending_media = None
        self._pending_media_until = 0.0
        self._media_url = None
        self._media_source_id = -1
        self._media_stream_id = -1
        self._attr_current_media = None
        self._attr_active_source = None
        self._attr_elapsed_time = 0
        self._attr_elapsed_time_last_updated = time.time()
        self._last_clock_tick = None

    async def _resolve_playable_uri(self, media: PlayerMedia) -> str:
        """Resolve a directly playable URI for AmpliPi.

        MA beta may pass library:// style identifiers to play_media. Try to
        resolve these via stream helpers when available.
        """
        uri = getattr(media, "uri", None) or ""

        # Prefer any explicitly provided direct URL-like attributes.
        for attr_name in ("url", "stream_url", "direct_url"):
            candidate = getattr(media, attr_name, None)
            if isinstance(candidate, str) and candidate.startswith(("http://", "https://")):
                return candidate

        if isinstance(uri, str) and uri.startswith(("http://", "https://")):
            return uri

        if uri.startswith(("/", "file://")):
            return uri

        resolver = getattr(getattr(self.mass, "streams", None), "resolve_stream_url", None)
        if callable(resolver):
            url = resolver(self.player_id, media)
            if inspect.isawaitable(url):
                url = await url
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                return url
        raise PlayerCommandFailed("Music Assistant did not provide a playable URL for AmpliPi")

    async def _set_zone(self, payload: dict[str, Any]) -> None:
        """Patch zone values with fallback to POST."""
        try:
            await self.provider._request(self.host, "PATCH", f"/api/zones/{self.zone_id}", payload)
        except Exception:
            await self.provider._request(self.host, "POST", f"/api/zones/{self.zone_id}", payload)

    async def _exec_stream_cmd(self, cmd: str) -> bool:
        """Execute a stream command when available/supported."""
        if self.last_stream_id < 0:
            return False
        if self.last_stream_supported_cmds and cmd not in self.last_stream_supported_cmds:
            self._log_debug("skip unsupported cmd=%s supported=%s", cmd, self.last_stream_supported_cmds)
            return False
        try:
            await self.provider._request(self.host, "POST", f"/api/streams/{self.last_stream_id}/{cmd}")
            return True
        except Exception as err:  # noqa: BLE001
            self._log_debug("stream cmd failed cmd=%s err=%s", cmd, err)
            return False

    async def _play_with_retry(self, attempts: int = 3, delay_seconds: float = 0.25) -> bool:
        for _ in range(attempts):
            await self.poll()
            if self._announce_source_active:
                return False
            if self._attr_playback_state == PlaybackState.PLAYING:
                return True
            if await self._exec_stream_cmd("play"):
                return True
            await asyncio.sleep(delay_seconds)
        return False

    async def _queue_cmd(self, method_name: str, *args: Any) -> bool:
        """Call a queue controller method if available."""
        controller = getattr(self.mass, "player_queues", None)
        if controller is None:
            return False
        method = getattr(controller, method_name, None)
        if not callable(method):
            return False
        try:
            result = method(*args)
            if inspect.isawaitable(result):
                await result
            return True
        except Exception as err:  # noqa: BLE001
            self._log_debug("announce queue cmd failed method=%s args=%s err=%s", method_name, args, err)
            return False

    async def _restore_seek_position(self, position: float) -> bool:
        """Seek to captured position with duration clamping when possible."""
        seek_pos = max(0, int(position))
        try:
            if queue := self.mass.player_queues.get(self.player_id):
                current_item = getattr(queue, "current_item", None)
                duration = float(getattr(current_item, "duration", 0) or 0)
                if duration > 2:
                    seek_pos = min(seek_pos, max(0, int(duration - 1)))
        except Exception:  # noqa: BLE001
            pass

        self._log_debug("announce_restore_seek_target requested=%.1f clamped=%s", position, seek_pos)
        for method_name in ("seek", "set_seek_position", "cmd_seek"):
            if await self._queue_cmd(method_name, self.player_id, seek_pos):
                return True

        players_controller = getattr(self.mass, "players", None)
        if players_controller is not None:
            for method_name in ("cmd_seek", "seek", "player_seek"):
                method = getattr(players_controller, method_name, None)
                if not callable(method):
                    continue
                try:
                    result = method(self.player_id, seek_pos)
                    if inspect.isawaitable(result):
                        await result
                    return True
                except Exception as err:  # noqa: BLE001
                    self._log_debug(
                        "announce player seek failed method=%s pos=%s err=%s",
                        method_name,
                        seek_pos,
                        err,
                    )
        return False

    def _sync_child_states_from_leader(self) -> None:
        """Mirror leader playback/media state onto grouped children in MA."""
        for member_id in self._attr_group_members:
            if member_id == self.player_id:
                continue
            member = self.provider.get_mass_player(member_id)
            if not isinstance(member, AmpliPiPlayer):
                continue
            member._attr_playback_state = self._attr_playback_state
            member._attr_current_media = self._attr_current_media
            member._attr_active_source = self._attr_active_source
            member._attr_powered = self._attr_powered
            member._attr_elapsed_time = self._attr_elapsed_time
            member._attr_elapsed_time_last_updated = self._attr_elapsed_time_last_updated
            member.update_state()

    def _select_source_for_play(
        self, sources: list[dict[str, Any]], zones: list[dict[str, Any]], current_source_id: int
    ) -> int:
        """Pick a source that avoids pulling in non-group zones when possible."""
        grouped_zone_ids = {self.zone_id}
        for member_id in self._attr_group_members:
            if member_id == self.player_id:
                continue
            member = self.provider.get_mass_player(member_id)
            if isinstance(member, AmpliPiPlayer):
                grouped_zone_ids.add(member.zone_id)

        # Determine which sources are currently used by zones that are NOT in this group.
        external_source_ids: set[int] = set()
        for zone in zones:
            zid = int(zone.get("id", -1))
            sid = int(zone.get("source_id", -1))
            if zid not in grouped_zone_ids and sid >= 0:
                external_source_ids.add(sid)

        # Reuse current source only if it is not feeding external zones.
        if current_source_id >= 0 and current_source_id not in external_source_ids:
            return current_source_id

        # Prefer configured fallback first (commonly source_id=0 for best codec/bitrate support)
        # when it is not feeding external zones.
        if self.preferred_source_id >= 0 and self.preferred_source_id not in external_source_ids:
            return self.preferred_source_id

        # Prefer an idle source that is not currently used by external zones.
        for src in sources:
            sid = int(src.get("id", -1))
            state = str((src.get("info") or {}).get("state", "")).lower()
            if sid >= 0 and sid not in external_source_ids and state in {"stopped", "idle", "none"}:
                return sid

        # Next-best: any source not in use by external zones.
        for src in sources:
            sid = int(src.get("id", -1))
            if sid >= 0 and sid not in external_source_ids:
                return sid

        # Last resort fallback (may also feed other zones if all sources are occupied).
        return self.preferred_source_id

    async def poll(self) -> None:
        """Poll player for updates."""
        if self._transport_lock.locked():
            return
        generation = self._transport_generation
        data = await self.provider._request(self.host, "GET", "/api")
        if generation != self._transport_generation:
            return
        zones = data.get("zones", [])
        sources = data.get("sources", [])

        zone = next((z for z in zones if int(z.get("id", -1)) == self.zone_id), None)
        if zone is None:
            self._attr_available = False
            self.update_state()
            return

        if self.firmware_version is None:
            self.firmware_version = self.provider._extract_firmware_version(data)
            if self.firmware_version and self._attr_device_info:
                self._attr_device_info.software_version = self.firmware_version

        self._attr_available = True
        self._attr_volume_muted = bool(zone.get("mute", False))
        self._attr_volume_level = int(max(0.0, min(1.0, float(zone.get("vol_f", 0.5)))) * 100)

        source_id = int(zone.get("source_id", -1))
        source_info: dict[str, Any] = {}
        source_state = "stopped"
        source_input = None
        stream_url = None
        stream_supported_cmds: list[str] = []
        if source_id >= 0:
            src = next((s for s in sources if int(s.get("id", -1)) == source_id), None)
            source_info = (src or {}).get("info") or {}
            source_state = str(source_info.get("state", "stopped")).lower()
            source_input = (src or {}).get("input")

        # MA power model: zone is considered powered when attached to an active source.
        # This keeps Power On/Off UI semantics usable even when we do not set disabled=true.
        self._attr_powered = source_id >= 0 and not bool(zone.get("disabled", False))

        stream_id = self._parse_stream_id(source_input)
        source_name = str(source_info.get("name") or "")
        is_announce_source = source_name.lower().startswith("announcement")
        if stream_id >= 0:
            stream = next((s for s in data.get("streams", []) if int(s.get("id", -1)) == stream_id), {})
            stream_url = stream.get("url")
            stream_supported_cmds = (
                source_info.get("supported_cmds")
                or (stream.get("info") or {}).get("stream_cmds")
                or stream.get("stream_cmds")
                or []
            )
            stream_name = str(stream.get("name") or "")
            stream_type = str(stream.get("type") or "")
            if not is_announce_source and (
                stream_name.lower().startswith("announcement") or stream_type.lower() == "announcement"
            ):
                is_announce_source = True

        previous_source_id = self.last_source_id
        previous_stream_id = self.last_stream_id
        self.last_source_id = source_id
        self.last_stream_id = stream_id
        self.last_stream_supported_cmds = stream_supported_cmds

        if previous_source_id != source_id:
            self._log_debug(
                "transport_source_change old=%s new=%s stream_id=%s state=%s",
                previous_source_id,
                source_id,
                stream_id,
                self._attr_playback_state,
            )
        if previous_stream_id != stream_id:
            self._log_debug(
                "transport_stream_change old=%s new=%s source_id=%s state=%s",
                previous_stream_id,
                stream_id,
                source_id,
                self._attr_playback_state,
            )

        prev_playback_state = self._attr_playback_state
        now = time.monotonic()
        matches_media = (
            self._attr_powered
            and source_id == self._media_source_id
            and stream_id >= 0
            and (
                stream_url == self._media_url
                if stream_url
                else self._media_stream_id in (-1, stream_id)
            )
        )
        if not is_announce_source:
            if self._pending_media is not None:
                if matches_media and source_state == "playing":
                    self._attr_current_media = self._pending_media
                    self._pending_media = None
                    self._pending_media_until = 0.0
                    self._media_stream_id = stream_id
                elif now >= self._pending_media_until:
                    self.provider.logger.warning(
                        "AmpliPi zone %s did not start requested playback "
                        "(requested_source=%s, source=%s, state=%s, stream=%s)",
                        self.zone_id,
                        self._media_source_id,
                        source_id,
                        source_state,
                        stream_id,
                    )
                    self._clear_media()
            elif self._media_url is not None and not matches_media:
                # An external player can replace the URL on the same file player.
                self._clear_media()

        if self._pending_media is not None or not self._attr_powered:
            self._attr_playback_state = PlaybackState.IDLE
        elif is_announce_source and self._attr_current_media is not None:
            # Keep the Music Assistant stream through AmpliPi's temporary preset.
            self._attr_playback_state = PlaybackState.PAUSED
        elif source_state in {"playing", "buffering"}:
            self._attr_playback_state = PlaybackState.PLAYING
        elif source_state == "paused":
            self._attr_playback_state = PlaybackState.PAUSED
        else:
            self._attr_playback_state = PlaybackState.IDLE

        media = self._attr_current_media or self._pending_media
        self._attr_active_source = getattr(media, "source_id", None)

        # Music Assistant uses the elapsed time of the entire HTTP stream to
        # locate the current song in a flow queue. Reset it only for a new stream.
        if self._media_url is None and (
            previous_source_id != source_id or previous_stream_id != stream_id
        ):
            self._attr_elapsed_time = 0
            self._last_clock_tick = None
        if (
            not is_announce_source
            and source_state == "playing"
            and self._attr_playback_state == PlaybackState.PLAYING
        ):
            if self._last_clock_tick is not None:
                self._attr_elapsed_time += now - self._last_clock_tick
            self._last_clock_tick = now
        else:
            self._last_clock_tick = None
        self._attr_elapsed_time_last_updated = time.time()

        if self._attr_playback_state != prev_playback_state:
            self._log_debug(
                "playback_state_change old=%s new=%s source_state=%s source_id=%s stream_id=%s powered=%s",
                prev_playback_state,
                self._attr_playback_state,
                source_state,
                source_id,
                stream_id,
                self._attr_powered,
            )

        # Authoritative announce detection from /api source/stream metadata.
        if is_announce_source and not self._announce_source_active:
            self._announce_source_active = True
            was_playing = prev_playback_state == PlaybackState.PLAYING and not self._sync_leader
            self._resume_after_announce = was_playing
            self._announce_snapshot_valid = False
            self._announce_snapshot_index = None
            self._announce_snapshot_item_id = None
            self._announce_snapshot_elapsed = float(self._attr_elapsed_time or 0)
            try:
                if queue := self.mass.player_queues.get(self.player_id):
                    idx = getattr(queue, "current_index", None)
                    self._announce_snapshot_index = int(idx) if isinstance(idx, int) else None
                    current_item = getattr(queue, "current_item", None)
                    self._announce_snapshot_item_id = getattr(current_item, "queue_item_id", None) or getattr(
                        current_item, "item_id", None
                    )
                    self._announce_snapshot_elapsed = float(
                        getattr(queue, "elapsed_time", self._announce_snapshot_elapsed) or self._announce_snapshot_elapsed
                    )
                    self._announce_snapshot_valid = True
            except Exception:  # noqa: BLE001
                self._announce_snapshot_valid = False
            self._log_debug(
                "announce_state_entered source_id=%s stream_id=%s source_name=%s was_playing=%s",
                source_id,
                stream_id,
                source_name,
                was_playing,
            )
            self._log_debug(
                "announce_snapshot_captured valid=%s index=%s item_id=%s elapsed=%.1f",
                self._announce_snapshot_valid,
                self._announce_snapshot_index,
                self._announce_snapshot_item_id,
                self._announce_snapshot_elapsed,
            )

        if not is_announce_source and self._announce_source_active:
            resume_requested = self._resume_after_announce
            # Restoration can call play(), which polls again. Mark the exit
            # before awaiting it so the nested poll cannot restore twice.
            self._announce_source_active = False
            self._log_debug(
                "announce_state_exited source_id=%s stream_id=%s source_name=%s resume_requested=%s",
                source_id,
                stream_id,
                source_name,
                resume_requested,
            )
            self._resume_after_announce = False
            if resume_requested:
                restored_index = False
                if self._announce_snapshot_valid and self._announce_snapshot_index is not None:
                    current_idx = None
                    try:
                        if queue := self.mass.player_queues.get(self.player_id):
                            idx = getattr(queue, "current_index", None)
                            current_idx = int(idx) if isinstance(idx, int) else None
                    except Exception:  # noqa: BLE001
                        current_idx = None

                    if current_idx != self._announce_snapshot_index:
                        self._log_debug(
                            "announce_restore_index_needed current_index=%s target_index=%s",
                            current_idx,
                            self._announce_snapshot_index,
                        )
                        for method_name in ("play_index", "set_current_index", "set_index"):
                            if await self._queue_cmd(method_name, self.player_id, self._announce_snapshot_index):
                                restored_index = True
                                break
                        self._log_debug(
                            "announce_restore_index_%s target_index=%s",
                            "applied" if restored_index else "failed",
                            self._announce_snapshot_index,
                        )
                    else:
                        restored_index = True
                        self._log_debug("announce_restore_index_already_current index=%s", current_idx)

                seek_applied = False
                if self._announce_snapshot_valid and self._announce_snapshot_elapsed > 2:
                    seek_applied = await self._restore_seek_position(self._announce_snapshot_elapsed)
                    self._log_debug(
                        "announce_restore_seek_%s elapsed=%.1f",
                        "applied" if seek_applied else "failed",
                        self._announce_snapshot_elapsed,
                    )

                if not restored_index and not seek_applied:
                    self._log_debug("announce_restore_fallback_play")
                    await self.play()

            self._announce_snapshot_valid = False
            self._announce_snapshot_index = None
            self._announce_snapshot_item_id = None
            self._announce_snapshot_elapsed = 0.0

        # Only mirror the leader while this zone is routed to its source.
        # AmpliPi can temporarily move an individual room for an announcement.
        if self._sync_leader and not is_announce_source:
            leader = self.provider.get_mass_player(self._sync_leader)
            if isinstance(leader, AmpliPiPlayer) and source_id >= 0 and source_id == leader.last_source_id:
                self._attr_playback_state = leader.playback_state
                self._attr_current_media = leader.current_media
                self._attr_active_source = leader.active_source
                self._attr_elapsed_time = leader.elapsed_time
                self._attr_elapsed_time_last_updated = leader.elapsed_time_last_updated
            else:
                self._attr_current_media = None
                self._attr_active_source = None

        self.update_state()

    async def power(self, powered: bool) -> None:
        """Power management with group-aware shutdown semantics.

        Notes:
        - If invoked on a grouped child, delegate to leader.
        - On power-off, mute first, then detach from source.
        - For grouped playback, resolve targets from MA state and live AmpliPi source usage.
        """
        self._log_action("power", requested=powered, sync_leader=self._sync_leader)
        # If called on a synced child, delegate to leader for coherent group behavior.
        if self._sync_leader:
            leader = self.provider.get_mass_player(self._sync_leader)
            if isinstance(leader, AmpliPiPlayer):
                self._log_debug("power(%s) delegated to leader=%s", powered, leader.player_id)
                await leader.power(powered)
            return

        async with self._transport_lock:
            self._transport_generation += 1
            await self._set_power(powered)

    async def _set_power(self, powered: bool) -> None:
        """Apply a power change while transport commands are serialized."""
        if powered:
            # Power-on should not implicitly join an already playing source used by other zones.
            data = await self.provider._request(self.host, "GET", "/api")
            zones = data.get("zones", [])
            sources = data.get("sources", [])
            external_source_ids: set[int] = {
                int(z.get("source_id", -1))
                for z in zones
                if int(z.get("id", -1)) != self.zone_id and int(z.get("source_id", -1)) >= 0
            }

            source = -1
            if self.last_source_id >= 0 and self.last_source_id not in external_source_ids:
                source = self.last_source_id
            elif self.preferred_source_id >= 0 and self.preferred_source_id not in external_source_ids:
                source = self.preferred_source_id
            else:
                for src in sources:
                    sid = int(src.get("id", -1))
                    state = str((src.get("info") or {}).get("state", "")).lower()
                    if sid >= 0 and sid not in external_source_ids and state in {"stopped", "idle", "none"}:
                        source = sid
                        break
                if source < 0:
                    for src in sources:
                        sid = int(src.get("id", -1))
                        if sid >= 0 and sid not in external_source_ids:
                            source = sid
                            break

            if source >= 0:
                await self._set_zone({"source_id": source, "mute": False})
                self._attr_powered = True
            else:
                # No safe source available without joining other active zones.
                self._log_debug("power(True): no free source available; refusing auto-join")
                self._attr_powered = False
        else:
            self._log_debug(
                "power(False) start: last_source_id=%s explicit_group_members=%s",
                self.last_source_id,
                list(self._attr_group_members),
            )
            # Build robust sibling set: explicit members, synced followers and
            # players currently sharing the same source.
            members: list[AmpliPiPlayer] = []
            for mass_player in self.provider.get_all_mass_players():
                if not isinstance(mass_player, AmpliPiPlayer):
                    continue
                if mass_player.player_id == self.player_id:
                    continue
                is_explicit_member = mass_player.player_id in self._attr_group_members
                is_synced_follower = mass_player._sync_leader == self.player_id
                shares_source = self.last_source_id >= 0 and mass_player.last_source_id == self.last_source_id
                if is_explicit_member or is_synced_follower or shares_source:
                    members.append(mass_player)

            self._log_debug(
                "power(False) MA-derived target players=%s",
                [m.player_id for m in members],
            )

            # Also include any zones currently on the same source from live AmpliPi state,
            # in case MA grouping metadata is stale.
            live_shared_zone_ids: set[int] = set()
            try:
                data = await self.provider._request(self.host, "GET", "/api")
                zones = data.get("zones", [])
                live_shared_zone_ids = {
                    int(z.get("id", -1))
                    for z in zones
                    if self.last_source_id >= 0
                    and int(z.get("source_id", -1)) == self.last_source_id
                    and int(z.get("id", -1)) >= 0
                }
                for mass_player in self.provider.get_all_mass_players():
                    if not isinstance(mass_player, AmpliPiPlayer):
                        continue
                    if mass_player.player_id == self.player_id:
                        continue
                    if mass_player.zone_id in live_shared_zone_ids and mass_player not in members:
                        members.append(mass_player)
                self._log_debug(
                    "power(False) live same-source zone_ids=%s",
                    sorted(live_shared_zone_ids),
                )
            except Exception:
                self._log_debug("power(False) failed to read live zone/source data", exc_info=True)
                pass

            # Build a de-duplicated zone target set for fast bulk operations.
            target_zone_ids = {m.zone_id for m in members}
            target_zone_ids.update(z for z in live_shared_zone_ids if z != self.zone_id)

            # Mute all targets in parallel.
            await asyncio.gather(
                *(self._set_zone_by_id(zid, {"mute": True}) for zid in sorted(target_zone_ids)),
                return_exceptions=True,
            )

            await asyncio.sleep(0.15)
            # Detach all targets in parallel (do not disable zones).
            await asyncio.gather(
                *(
                    self._set_zone_by_id(zid, {"source_id": -1})
                    for zid in sorted(target_zone_ids)
                ),
                return_exceptions=True,
            )

            # Keep MA player model state aligned for mapped members.
            for member in members:
                member._attr_volume_muted = True
                member._attr_powered = False
                member._attr_playback_state = PlaybackState.IDLE
                member._clear_media()
                member._sync_leader = None
                member.update_state()

            # Requested shutdown behavior: mute first, then detach from source.
            self._log_debug("power(False) muting/detaching leader zone_id=%s", self.zone_id)
            await self._set_zone({"mute": True})
            await asyncio.sleep(0.15)
            await self._set_zone({"source_id": -1})

            # AmpliPi can reuse the same file player ID for Home Assistant audio.
            # Only delete the stream if the URL still identifies our playback.
            try:
                if self._media_source_id >= 0 and self._media_url is not None:
                    latest = await self.provider._request(self.host, "GET", "/api")
                    source = next(
                        (s for s in latest.get("sources", []) if s.get("id") == self._media_source_id),
                        {},
                    )
                    stream_id = self._parse_stream_id(source.get("input"))
                    owns_stream = stream_id >= 0 and any(
                        s.get("id") == stream_id and s.get("url") == self._media_url
                        for s in latest.get("streams", [])
                    )
                    source_still_in_use = any(
                        int(z.get("source_id", -1)) == self._media_source_id
                        for z in latest.get("zones", [])
                    )
                    if owns_stream and not source_still_in_use:
                        try:
                            await self.provider._request(
                                self.host,
                                "DELETE",
                                f"/api/streams/{stream_id}",
                            )
                            self._log_debug(
                                "power(False) deleted stream_id=%s after last zone detached",
                                stream_id,
                            )
                        except Exception as err:  # noqa: BLE001
                            # Stream can already be gone due to concurrent cleanup; ignore 404.
                            if getattr(err, "status", None) == 404:
                                self._log_debug(
                                    "power(False) stream cleanup skipped: stream_id=%s already removed",
                                    stream_id,
                                )
                            else:
                                raise
            except Exception:
                self._log_debug("power(False) failed stream cleanup", exc_info=True)

            self._attr_volume_muted = True
            self._attr_powered = False
            self._attr_playback_state = PlaybackState.IDLE
            self._clear_media()
        self.update_state()

    async def volume_set(self, volume_level: int) -> None:
        self._log_action("volume_set", level=volume_level)
        await self._set_zone({"vol_f": max(0.0, min(1.0, volume_level / 100))})
        self._attr_volume_level = volume_level
        self.update_state()

    async def volume_mute(self, muted: bool) -> None:
        self._log_action("volume_mute", muted=muted)
        await self._set_zone({"mute": bool(muted)})
        self._attr_volume_muted = muted
        self.update_state()

    async def play(self) -> None:
        if self._announce_source_active or self._pending_media is not None:
            return

        self._log_action("play", stream_id=self.last_stream_id, source_id=self.last_source_id)
        await self._set_zone({"mute": False})
        await self._play_with_retry()
        await self.poll()

    async def pause(self) -> None:
        self._log_action("pause", stream_id=self.last_stream_id, source_id=self.last_source_id)
        did_pause = await self._exec_stream_cmd("pause")
        if not did_pause:
            await self._set_zone({"mute": True})
        self._attr_playback_state = PlaybackState.PAUSED
        self._last_clock_tick = None
        self._attr_elapsed_time_last_updated = time.time()
        self.update_state()
        self._sync_child_states_from_leader()

    async def stop(self) -> None:
        await self.power(False)

    async def set_members(
        self,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        """Group/ungroup players by aligning members to this leader's active source."""
        self._log_action(
            "set_members",
            add=player_ids_to_add or [],
            remove=player_ids_to_remove or [],
            leader_source=self.last_source_id,
        )
        # MA may call SET_MEMBERS on any involved player. If this player is currently
        # a synced child, delegate to leader to avoid split-brain group state.
        if self._sync_leader:
            leader = self.provider.get_mass_player(self._sync_leader)
            if isinstance(leader, AmpliPiPlayer):
                await leader.set_members(player_ids_to_add, player_ids_to_remove)
            return

        # determine leader source to share across grouped zones
        leader_source = self.last_source_id if self.last_source_id >= 0 else self.preferred_source_id

        # add members to this leader
        for player_id in player_ids_to_add or []:
            if player_id == self.player_id:
                continue
            member = self.provider.get_mass_player(player_id)
            if not isinstance(member, AmpliPiPlayer):
                continue
            await member._set_zone(
                {
                    "source_id": leader_source,
                    "mute": False,
                }
            )
            member._sync_leader = self.player_id
            member._attr_volume_muted = False
            if player_id not in self._attr_group_members:
                self._attr_group_members.append(player_id)
            member.update_state()

        # remove members from this leader
        for player_id in player_ids_to_remove or []:
            member = self.provider.get_mass_player(player_id)
            if isinstance(member, AmpliPiPlayer):
                member._sync_leader = None
                # Explicit ungroup from this leader: detach the member from this source
                # so AmpliPi no longer keeps that zone on shared playback.
                await member._set_zone({"mute": True})
                await asyncio.sleep(0.1)
                await member._set_zone({"source_id": -1})
                member._attr_playback_state = PlaybackState.IDLE
                member.update_state()
            if player_id in self._attr_group_members:
                self._attr_group_members.remove(player_id)

        # enforce invariant that leader is always in its own members list
        if self.player_id not in self._attr_group_members:
            self._attr_group_members.insert(0, self.player_id)
        self.update_state()
        self._sync_child_states_from_leader()

    async def play_media(self, media: PlayerMedia) -> None:
        """Play media URL/path on selected AmpliPi source."""
        # If play is invoked on a synced child, route to leader so grouped zones
        # are handled coherently.
        if self._sync_leader:
            leader = self.provider.get_mass_player(self._sync_leader)
            if isinstance(leader, AmpliPiPlayer):
                await leader.play_media(media)
            return

        async with self._transport_lock:
            self._transport_generation += 1
            await self._start_media(media)
        await self.poll()
        self._sync_child_states_from_leader()

    async def _start_media(self, media: PlayerMedia) -> None:
        """Start the firmware file player and route the requested zones."""
        resolved_media_uri = await self._resolve_playable_uri(media)
        data = await self.provider._request(self.host, "GET", "/api")
        zone = next((z for z in data.get("zones", []) if int(z.get("id", -1)) == self.zone_id), None)
        current_zone_source = int((zone or {}).get("source_id", -1))
        selected_source_id = self._select_source_for_play(
            data.get("sources", []),
            data.get("zones", []),
            current_zone_source,
        )
        self._log_action(
            "play_media_source_selected",
            selected_source_id=selected_source_id,
            current_zone_source=current_zone_source,
            preferred_source_id=self.preferred_source_id,
        )
        play_payload = {
            "media": resolved_media_uri,
            "source_id": selected_source_id,
        }
        # Apply startup volume only when beginning a fresh session on this zone/source.
        # Avoid resetting volume on queue track changes/seek operations.
        if current_zone_source < 0 or current_zone_source != selected_source_id:
            play_payload["vol_f"] = self.play_vol_f
        # The firmware starts playback itself. A second play command could hit
        # the previous stream or reopen a URL that Music Assistant has finished.
        await self.provider._request(self.host, "POST", "/api/play", play_payload)
        self._clear_media()
        self._pending_media = media
        self._media_url = resolved_media_uri
        self._media_source_id = selected_source_id
        self._pending_media_until = time.monotonic() + 30.0
        await self._set_zone({"source_id": selected_source_id, "mute": False})

        # Ensure currently grouped members are explicitly attached to the same source.
        for member_id in self._attr_group_members:
            if member_id == self.player_id:
                continue
            member = self.provider.get_mass_player(member_id)
            if not isinstance(member, AmpliPiPlayer):
                continue
            await member._set_zone({"source_id": selected_source_id, "mute": False})
            member._sync_leader = self.player_id
            member._attr_powered = True
            member.update_state()
