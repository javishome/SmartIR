"""One owner per base topic: RX, capture, STOP/TX/guard/ARM and cleanup."""
import asyncio
from collections import Counter
from datetime import datetime, timezone
import json
import logging
import time

from homeassistant.components import mqtt
from homeassistant.core import callback
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.exceptions import HomeAssistantError

from .controller import AbstractController
from .ir_decoder import decode_profile_protocol
from .ir_matcher import match
from .ir_profile import MAX_BYTES, broadlink_tx, signal, signed_timings

_LOGGER = logging.getLogger(__name__)
PAUSE_STALE_WARN_SECONDS = 900.0


def _same_tx_state(rx_state, tx_state):
    if not isinstance(rx_state, dict) or not isinstance(tx_state, dict):
        return False
    if rx_state.get("power") != tx_state.get("power"):
        return False
    return all(
        rx_state.get(field) == tx_state.get(field)
        for field in ("mode", "fan", "swing", "temperature")
        if rx_state.get(field) is not None
    )


def validate_topic(topic):
    if (not isinstance(topic, str) or not topic or len(topic.encode()) > 512
            or any(c in topic for c in ("+", "#", "\x00"))
            or topic != topic.strip() or topic.endswith(("/", "/set"))):
        raise ValueError("controller_data: expected exact base topic without /set")
    return topic


def timestamp(value):
    # Z2M 2.14.1 raw captures use Date.now(): integer UNIX milliseconds.
    if type(value) == int and 0 < value < 10**14:
        return value / 1000
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("timestamp required")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include timezone")
    return parsed.timestamp()


class ZS06Controller(AbstractController):
    def check_encoding(self, encoding):
        if encoding != "RawTimings":
            raise ValueError("ZS06 requires RawTimings")

    def __init__(self, hass, controller, encoding, controller_data, delay):
        super().__init__(hass, controller, encoding, controller_data, delay)
        self.topic = validate_topic(controller_data)
        self.lock = asyncio.Lock()
        self.closed = True
        self.connected = False
        self.feedback = False
        self.apply_matches = True
        self.apply_protocol = False
        self.profile = None
        self.apply = None
        self.probe_apply = None
        self.tasks = set()
        self.unsubscribers = []
        self.timer = None
        self.capture = None
        self.busy = False
        self.tx_state = None
        self.pending_remote = None
        self.stats = Counter()
        self.guard_until = 0.0
        self.guard = 2.0
        self.stop_wait = 0.5
        self.rearm_delay = 0.0
        self.converter_auto_rearm = False
        self.watchdog = 10.0
        self.max_age = 5.0
        self.started = 0
        self.last_timestamp = 0
        self.last_arm = 0
        self.arm_task = None
        self.feedback_paused = False
        self.pause_timer = None
        self.pause_until = None
        self.pause_started_at = None
        self._pause_started_mono = None
        self.pause_renewals = 0
        self._pause_deadline = None
        self.reset_learning_on_start = False
        self.state_changed = None

    async def async_start(self, profile, apply, *, feedback=False, apply_matches=True, apply_protocol=False,
                          guard=2.0, stop_wait=0.5, probe_apply=None, rearm_delay=None, converter_auto_rearm=False,
                          state_changed=None, reset_learning_on_start=False):
        if not self.closed:
            return
        owners = self.hass.data.setdefault("smartir_zs06", {})
        if self.topic in owners:
            raise HomeAssistantError("This IR controller already has an owner")
        if not 0 <= guard <= 30 or not 0 <= stop_wait <= 30:
            raise ValueError("guard/stop_wait: expected 0..30 seconds")
        if rearm_delay is not None:
            if not 0 <= rearm_delay <= 30:
                raise ValueError("rearm_delay: expected 0..30 seconds")
            self.rearm_delay = rearm_delay
        if not isinstance(converter_auto_rearm, bool):
            raise ValueError("converter_auto_rearm: expected bool")
        self.converter_auto_rearm = converter_auto_rearm
        owners[self.topic] = self
        self.closed = False
        self.profile, self.apply, self.feedback, self.apply_matches = profile, apply, feedback, apply_matches
        self.apply_protocol = bool(apply_protocol)
        self.probe_apply = probe_apply
        self.state_changed = state_changed
        self.reset_learning_on_start = bool(reset_learning_on_start)
        self.guard, self.stop_wait = guard, stop_wait
        self.started = time.time()
        try:
            # Register listener before any request to arm. HA owns resubscription.
            self.unsubscribers.append(await mqtt.async_subscribe(self.hass, self.topic, self._receive, qos=0))
            self.unsubscribers.append(mqtt.async_subscribe_connection_status(self.hass, self._connection))
            self.unsubscribers.append(self.hass.bus.async_listen(
                EVENT_HOMEASSISTANT_STOP, self._ha_stop))
            self._connection(mqtt.is_connected(self.hass))
        except BaseException:
            await self.async_close()
            raise

    async def _ha_stop(self, event):
        await self.async_close()

    def _task(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    @callback
    def _connection(self, connected):
        if self.closed:
            return
        self.connected = connected
        if not connected:
            self._cancel_timer()
            if self.capture and not self.capture.done():
                self.capture.cancel()
            # Do not replay TX on reconnection, including a TX waiting for STOP.
            for task in tuple(self.tasks):
                task.cancel()
            return
        self.started = time.time()  # reject cached frames predating this connection
        if self.feedback:
            self._schedule_arm(0)
        elif self.reset_learning_on_start and not self.busy and not self.feedback_paused:
            self._task(self._disarm())

    def _cancel_timer(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None

    def _cancel_pause_timer(self):
        if self.pause_timer:
            self.pause_timer.cancel()
            self.pause_timer = None

    def _notify_state_changed(self):
        if self.state_changed is not None:
            self.state_changed()

    def _pause_timeout_due(self):
        self.pause_timer = None
        self._task(self._resume_from_timeout())

    async def _resume_from_timeout(self):
        if self.feedback_paused and not self.closed:
            _LOGGER.warning("ZS06 feedback pause timed out for %s; resuming", self.topic)
            await self.async_set_feedback_pause(False)

    def _schedule_arm(self, delay):
        if self.closed or not self.connected or not self.feedback or self.busy or self.feedback_paused:
            return
        self._cancel_timer()
        delay = max(0.0, delay, self.guard_until - time.monotonic())
        self.timer = asyncio.get_running_loop().call_later(delay, self._arm_due)

    def _arm_due(self):
        self.timer = None
        if self.arm_task is None or self.arm_task.done():
            self.arm_task = self._task(self._arm())
        else:
            self._schedule_arm(max(self.rearm_delay, 0.01))

    async def _publish(self, payload):
        if self.closed or not self.connected:
            raise HomeAssistantError("IR controller is not connected")
        # Transport ACK is not IR completion. No automatic retransmission of IR.
        async with asyncio.timeout(10):
            await mqtt.async_publish(self.hass, self.topic + "/set", json.dumps(payload), qos=0, retain=False)

    async def _arm(self):
        try:
            async with self.lock:
                if not self.closed and self.connected and self.feedback and not self.busy and not self.feedback_paused:
                    if self.converter_auto_rearm:
                        await self._publish({"auto_rearm_after_rx": "ON"})
                    await self._publish({"learn_ir_code": "ON"})
                    self.last_arm = time.monotonic()
                    self.stats["rearm"] += 1
        except Exception:
            self.stats["arm_failed"] += 1
            _LOGGER.warning("ZS06 learning request failed for %s", self.topic)
        finally:
            if self.timer is None:
                self._schedule_arm(self.watchdog)

    async def _disarm(self):
        try:
            async with self.lock:
                if not self.closed and self.connected and not self.feedback and not self.busy and not self.feedback_paused:
                    await self._publish({"learn_ir_code": "OFF"})
        except Exception:
            _LOGGER.warning("ZS06 disarm request failed for %s", self.topic)

    @callback
    def _receive(self, msg):
        if self.closed or not self.connected or msg.topic != self.topic:
            return
        if self.feedback_paused:
            self.stats["paused_suppressed"] += 1
            return
        if msg.retain:
            self.stats["retained"] += 1
            return
        try:
            if (not isinstance(msg.payload, (str, bytes))
                    or len(msg.payload.encode("utf-8") if isinstance(msg.payload, str)
                           else msg.payload) > MAX_BYTES):
                raise ValueError("payload size/type")
            data = json.loads(msg.payload)
            if not isinstance(data, dict):
                raise ValueError("payload is not object")
            raw = data.get("learned_ir_timings")
            if raw in (None, ""):
                self.stats["clear"] += 1
                return
            timings = signed_timings(signal(raw)["timings"])
            stamp = timestamp(raw.get("timestamp"))
            now = time.time()
            if stamp < self.started or not -1 <= now - stamp <= self.max_age:
                self.stats["stale"] += 1
                return
            if stamp <= self.last_timestamp:
                self.stats["duplicate"] += 1
                return
            self.last_timestamp = stamp
        except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
            self.stats["malformed"] += 1
            return
        if self.capture is not None:
            if not self.capture.done():
                self.capture.set_result(raw)
            return
        if not self.feedback or (self.busy and self.tx_state is None):
            self.stats["suppressed"] += 1
            return
        # Schedule re-arm before synchronous match() so non-zero rearm_delay overlaps
        # matcher CPU time and unknown/ambiguous/failed matches still re-arm hardware.
        # _schedule_arm is a no-op when self.busy is True (TX/guard owns post-guard arm).
        # When converter_auto_rearm is enabled, Z2M re-arms directly after Code05 and
        # HA keeps the 10s watchdog active without publishing duplicate ON per RX.
        self._schedule_arm(self.watchdog if self.converter_auto_rearm else self.rearm_delay)
        # ponytail: synchronous matcher for a bounded small profile; move to an
        # executor with a bounded queue if measured callback latency grows.
        # One timestamp candidate is not proof of one physical button press.
        candidates = self.profile.get("candidate_references", self.profile.get("probe_references", ()))
        candidate_index = self.profile.get("candidate_match_index", self.profile.get("probe_match_index", {}))
        result = match(timings, self.profile["match_index"], **self.profile["matcher"])
        self.stats[result["status"]] += 1

        proto = None
        if not (result["status"] == "matched" and result["applyable"]) and (
                self.profile.get("protocols") or self.profile.get("auto_decoder")):
            proto = decode_profile_protocol(timings, self.profile)

        if candidates and self.probe_apply:
            try:
                diagnostic = match(timings, candidate_index, **self.profile["matcher"])
                if diagnostic["status"] == "unknown" and proto is not None:
                    diagnostic = {
                        "status": "matched",
                        "state": proto["state"],
                        "applyable": True,
                        "reason": "protocol_decode",
                        "protocol": proto["protocol"],
                        "source": "protocol",
                        "candidates": [],
                    }
                self.probe_apply(diagnostic, datetime.fromtimestamp(stamp, timezone.utc).isoformat())
            except Exception:
                self.stats["probe_failed"] += 1
                _LOGGER.exception("ZS06 diagnostic probe failed for %s", self.topic)

        applied_state = applied_source = applied_meta = None
        if result["status"] == "matched" and result["applyable"] and self.apply_matches:
            applied_state, applied_source = result["state"], "verified"
        elif proto is not None and self.apply_protocol:
            self.stats["protocol_matched"] += 1
            applied_state, applied_source, applied_meta = proto["state"], "protocol", proto

        if applied_state is not None:
            received_at = datetime.fromtimestamp(stamp, timezone.utc).isoformat()
            if self.busy:
                # Keep a different remote state during TX/guard; same-state echo
                # cannot be distinguished from a real press in this window.
                if not _same_tx_state(applied_state, self.tx_state):
                    self.pending_remote = (applied_state, received_at, applied_source, applied_meta)
                else:
                    self.stats["possible_echo"] += 1
            else:
                self._invoke_apply(applied_state, received_at, source=applied_source, meta=applied_meta)

    def _invoke_apply(self, state, received_at, source="verified", meta=None):
        if source == "verified" and meta is None:
            self.apply(state, received_at)
            return
        try:
            self.apply(state, received_at, source=source, meta=meta)
        except TypeError:
            self.apply(state, received_at)

    async def send(self, command, state=None):
        if not self.profile or not self.profile["tx_enabled"]:
            raise HomeAssistantError("This profile is RX-only")
        if not isinstance(command, dict) or command.get("tx") is None:
            raise HomeAssistantError("No TX template for this state")
        tx = ({"ir_code_to_send": broadlink_tx(command["tx"])}
              if self.profile["tx_encoding"] == "BroadlinkBase64" else
              {"ir_emitter": signal(command["tx"], tx=True)})
        self.stats["tx_requested"] += 1
        await self._transaction(tx=tx, state=state)

    async def async_capture(self, timeout=30):
        """Capture one fresh signal without applying state or assigning a label."""
        if not 0 < timeout <= 300:
            raise ValueError("capture timeout: expected 0..300 seconds")
        return await self._transaction(timeout=timeout)

    async def async_set_feedback_pause(self, paused: bool, timeout: float = 120.0):
        """Pause or resume continuous UFO-R4Z feedback for external HC Tool IR learning."""
        if not isinstance(paused, bool):
            raise ValueError("paused: expected bool")
        if paused and (isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 5 <= timeout <= 1800):
            raise ValueError("timeout: expected 5..1800 seconds")
        if self.closed:
            raise HomeAssistantError("IR controller is closed")
        if paused:
            if self.busy:
                raise HomeAssistantError("IR controller is busy; retry after current operation")
            async with self.lock:
                if self.closed:
                    raise HomeAssistantError("IR controller is closed")
                if self.busy:
                    raise HomeAssistantError("IR controller is busy; retry after current operation")
                already_paused = self.feedback_paused
                self.feedback_paused = True
                self._cancel_timer()
                self._cancel_pause_timer()
                if self.connected and not already_paused:
                    try:
                        if self.converter_auto_rearm:
                            await self._publish({"auto_rearm_after_rx": "OFF"})
                        await self._publish({"learn_ir_code": "OFF"})
                    except Exception:
                        self.feedback_paused = False
                        if self.feedback and not self.busy:
                            self._schedule_arm(0)
                        self._notify_state_changed()
                        raise
                now_mono = time.monotonic()
                now_wall = time.time()
                if not already_paused:
                    self._pause_started_mono = now_mono
                    self.pause_started_at = datetime.fromtimestamp(now_wall, timezone.utc).isoformat()
                    self.pause_renewals = 0
                    _LOGGER.info("ZS06 feedback paused for %s (timeout=%ss)", self.topic, round(timeout))
                else:
                    self.pause_renewals += 1
                    elapsed = (now_mono - self._pause_started_mono) if self._pause_started_mono is not None else 0.0
                    if elapsed >= PAUSE_STALE_WARN_SECONDS:
                        _LOGGER.warning(
                            "ZS06 feedback pause for %s has been renewed %d times over %.0fs "
                            "(check whether an external learning tool such as HC Tool has a stuck pause loop)",
                            self.topic,
                            self.pause_renewals,
                            elapsed,
                        )
                    else:
                        _LOGGER.debug(
                            "ZS06 feedback pause lease renewed for %s (timeout=%ss, renewals=%d)",
                            self.topic,
                            round(timeout),
                            self.pause_renewals,
                        )
                self.pause_timer = asyncio.get_running_loop().call_later(timeout, self._pause_timeout_due)
                self._pause_deadline = now_mono + timeout
                self.pause_until = datetime.fromtimestamp(now_wall + timeout, timezone.utc).isoformat()
                self.stats["pause_enabled"] += 1
                self._notify_state_changed()
            return

        async with self.lock:
            was_paused = self.feedback_paused
            self._cancel_pause_timer()
            self._pause_deadline = None
            self.pause_until = None
            self.pause_started_at = None
            self._pause_started_mono = None
            self.pause_renewals = 0
            self.feedback_paused = False
            self.started = time.time()  # ignore frames captured during external learning
            self.stats["pause_resumed"] += 1
            if was_paused:
                _LOGGER.info("ZS06 feedback resumed for %s", self.topic)
            if self.connected and not self.feedback and not self.busy:
                try:
                    await self._publish({"learn_ir_code": "OFF"})
                except Exception:
                    _LOGGER.warning("ZS06 resume disarm failed for %s", self.topic)
            if self.connected and self.feedback and not self.busy:
                self._schedule_arm(0)
            self._notify_state_changed()

    async def _transaction(self, *, tx=None, state=None, timeout=30):
        # Reject competing operations instead of queuing stale commands/captures.
        if self.feedback_paused:
            if self._pause_deadline is not None:
                remaining = max(1, round(self._pause_deadline - time.monotonic()))
                raise HomeAssistantError(
                    f"IR controller is paused for external learning (auto-resumes in {remaining}s; "
                    "open SmartIR Configure or call smartir.set_feedback_pause with paused=false to resume now)"
                )
            raise HomeAssistantError(
                "IR controller is paused for external learning "
                "(open SmartIR Configure or call smartir.set_feedback_pause with paused=false to resume now)"
            )
        if self.busy or self.closed or not self.connected or time.monotonic() < self.guard_until:
            raise HomeAssistantError("IR controller is busy or disconnected")
        self.busy = True
        self.tx_state = state
        self.pending_remote = None
        self._cancel_timer()
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            async with self.lock:
                await self._publish({"learn_ir_code": "OFF"})
                await asyncio.sleep(self.stop_wait)
                if tx is not None:
                    try:
                        await self._publish(tx)
                        self.stats["tx_published"] += 1
                    except Exception:
                        self.stats["tx_publish_failed"] += 1
                        raise
                    finally:
                        # Keep the deadline even if cancellation interrupts this sleep.
                        # Experimental delay; never infer IR completion from publish ACK.
                        self.guard_until = time.monotonic() + self.guard
                        await asyncio.sleep(self.guard)
                else:
                    self.capture = asyncio.get_running_loop().create_future()
                    self.started = time.time()
                    if self.converter_auto_rearm:
                        await self._publish({"auto_rearm_after_rx": "OFF"})
                    await self._publish({"learn_ir_code": "ON"})
                    async with asyncio.timeout(timeout):
                        return await self.capture
        finally:
            if self.capture is not None:
                if not self.capture.done():
                    self.capture.cancel()
                self.capture = None
                if not self.closed and self.connected:
                    try:
                        await self._publish({"learn_ir_code": "OFF"})
                    except Exception:
                        self.stats["stop_failed"] += 1
            self.tasks.discard(task)
            self.busy = False
            self.tx_state = None
            pending, self.pending_remote = self.pending_remote, None
            self._schedule_arm(self.rearm_delay)
            if pending and not self.closed and self.connected:
                self._invoke_apply(*pending)

    async def async_close(self):
        if self.closed:
            return
        self.closed = True
        self.feedback_paused = False
        self._pause_deadline = None
        self.pause_until = None
        self.pause_started_at = None
        self._pause_started_mono = None
        self.pause_renewals = 0
        self._cancel_timer()
        self._cancel_pause_timer()
        for unsubscribe in self.unsubscribers:
            unsubscribe()
        self.unsubscribers.clear()
        tasks = list(self.tasks - {asyncio.current_task()})
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.connected and (self.feedback or self.capture is not None or self.last_arm):
            try:
                async with asyncio.timeout(2):
                    if self.converter_auto_rearm:
                        await mqtt.async_publish(self.hass, self.topic + "/set", '{"auto_rearm_after_rx":"OFF"}', qos=0, retain=False)
                    await mqtt.async_publish(self.hass, self.topic + "/set", '{"learn_ir_code":"OFF"}', qos=0, retain=False)
            except Exception:
                self.stats["stop_failed"] += 1
        owners = self.hass.data.get("smartir_zs06", {})
        if owners.get(self.topic) is self:
            del owners[self.topic]
        self.apply = None
        self.state_changed = None
