from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Dict, Optional, Tuple, Set, List

import paho.mqtt.client as mqtt

from .cni_connection import CniConnection
from .cni_protocol import parse_monitored_sals, parse_status_reply, diagnose_frame, RAMP_CODES, parse_binary_status_reply, parse_interface_reply, parse_identity_reply, parse_device_health_reply, parse_device_voltage_reply, parse_device_health_evidence
from .cni_protocol import (parse_monitored_labels, build_dlt_label_frame, parse_dlt_label_request)
from .ha_profiles import GroupProfile
from .utils import (
    BridgeDiagnostics,
    DeviceInventory,
    RampTracker,
    CommandRejected,
    clamp,
    checksum_2s_complement,
    level255_to_pct,
    normalize_hex_from_bytes,
    parse_first_int,
    parse_transition_payload,
    nearest_duration_rate,
    pct_to_level255,
    quantize_fan_level,
)

LOG = logging.getLogger("cbus_bridge.bridge")

# ACK tokens are 2 bytes: <tag><code>
# tag is g..z, code is one of: . # $ %
ACK_LINE_RE = re.compile(r"^[g-z][.\#$%]$")
BANG_LINE_RE = re.compile(r"^!$")


@dataclass
class AckWaiter:
    event: threading.Event
    result: Optional[str] = None  # '.', '#', '$', '%', or '!'


class CbusMqttBridge:
    """
    C-Bus CNI <-> MQTT bridge.

    STRICT ACK POLICY (mode A):
      - We only publish an "optimistic" state/level update to MQTT if we observe a tagged ACK success
        for the write we sent (tag '.').
      - If there is no ACK or a failure ACK (#/$/%/!), we do not publish a commanded-state update.
        Home Assistant will converge via actual C-Bus monitored/status traffic instead.

    Notes:
      - C-Bus traffic is still published based on monitored SAL/status messages.
      - Resync remains available via request_resync().
    """

    def __init__(
        self,
        cni: CniConnection,
        mqtt_client: mqtt.Client,
        profiles: Dict[Tuple[int, int, int], GroupProfile],
        readonly: bool,
        dimmer_ramp_cmd: int = 0x0A,  # ramp code
        ack_timeout_s: float = 2.5,
        diagnostics=None,
        ramp_readback_every=0,
        dlt_label_targets=(),
    ):
        self.diagnostics = diagnostics if diagnostics is not None else BridgeDiagnostics(profiles)
        self.inventory = DeviceInventory(self.diagnostics)
        self.cni = cni
        self.mqtt = mqtt_client
        self.profiles = profiles
        self.readonly = readonly
        self._duration_level = None
        self._duration_key = None
        self._duration_level_event = threading.Event()
        self._duration_session = 0
        self.health_progress = lambda: None
        self._last_valid_rx = time.monotonic()
        self._health_waiting = None
        self._health_probe_queued = False
        self._pending_setup = {}
        self.dimmer_ramp_cmd = dimmer_ramp_cmd
        self.ack_timeout_s = float(ack_timeout_s)

        # Index profiles by (app, group) to:
        #  - publish efficiently
        #  - provide human-readable names in logs
        self._profiles_by_app_group: Dict[Tuple[int, int], List[GroupProfile]] = {}
        for (_net, app, group), p in self.profiles.items():
            self._profiles_by_app_group.setdefault((app, group), []).append(p)

        # Track last inbound level per (app, group) so INFO logs show only changes.
        self._last_rx_level: Dict[Tuple[int, int], int] = {}

        # Some C-Bus dimmer switches emit plain ON/OFF SAL while dimming, followed by
        # the actual level. Delay those synthetic 0/255 updates so the real level wins.
        self._pending_synthetic_lock = threading.Lock()
        self._pending_synthetic_timers: Dict[Tuple[int, int], threading.Timer] = {}

        # Tag generator (g..z)
        self._tag_lock = threading.Lock()
        self._tag_index = 0
        self._setup_tag_reserved = False

        # Waiters keyed by tag
        self._ack_lock = threading.Lock()
        self._ack_waiters: Dict[str, AckWaiter] = {}

        # Ensure only one write is in flight at a time (simplifies ACK attribution)
        self._write_lock = threading.Lock()
        self._command_local = threading.local()
        self._read_generation = 0
        self._state_publish_lock = threading.RLock()
        self._last_published_state = {}
        self.ramps = RampTracker(self.diagnostics,
            {(p.app,p.group) for p in profiles.values() if p.level_mode == 'pct' and p.virtual_control_source is None},
            interval=0 if readonly else ramp_readback_every)
        self.virtual_controls = VirtualControls(self)
        self.dlt_labels = DltLabels(self, dlt_label_targets)

    def execute_queued(self, operation, lease):
        self._command_local.lease = lease
        try:
            return operation()
        finally:
            self._command_local.lease = None

    def _guarded(self, operation, *, expire=True):
        lease = getattr(self._command_local, 'lease', None)
        return lease.atomic(operation, expire=expire) if lease is not None else operation()

    def cancel_session(self):
        self.dlt_labels.reset()
        self.virtual_controls.reset()
        self.inventory.cancel()
        self._health_waiting = None
        self._health_probe_queued = False
        self._duration_session += 1
        self._duration_level = None
        self._duration_level_event.set()
        self._pending_setup = {}
        with self._state_publish_lock:
            self._last_published_state.clear()
            self.ramps.reset()
        with self._pending_synthetic_lock:
            self._read_generation += 1
            timers = list(self._pending_synthetic_timers.values())
            self._pending_synthetic_timers.clear()
            for timer in timers:
                timer.cancel()
        with self._ack_lock:
            for waiter in self._ack_waiters.values():
                waiter.result = 'cancelled'
                waiter.event.set()
        # Closing the old socket prevents late ACKs from being reused by a new
        # session. No commands are retried on the replacement connection.
        self.cni.close()

    # ----------------------------
    # Profile helpers (including friendly names for logging)
    # ----------------------------
    def _get_profile(self, net: int, app: int, group: int) -> Optional[GroupProfile]:
        return self.profiles.get((net, app, group))

    def _topic_for(self, p: GroupProfile, kind: str) -> str:
        if kind == "state":
            return p.state_topic
        if kind == "level" and p.level_state_topic:
            return p.level_state_topic
        return f"cbus/read/{p.net}/{p.app}/{p.group}/{kind}"

    def _profile_display_name(self, p: GroupProfile) -> str:
        """
        Best-effort friendly name for logs based on what your YAML ingestion provides.
        Prefer YAML `name`, then `unique_id`, then other common fields, then topic fallback.
        """
        for attr in ("name", "unique_id", "friendly_name", "entity_name", "entity_id", "ha_entity_id"):
            v = getattr(p, attr, None)
            if isinstance(v, str) and v.strip():
                return v.strip()

        # Fall back to something stable and useful
        st = getattr(p, "state_topic", None)
        if isinstance(st, str) and st.strip():
            return st.strip()

        return f"net={getattr(p, 'net', '?')} app={getattr(p, 'app', '?')} group={getattr(p, 'group', '?')}"

    def _labels_for(self, app: int, group: int) -> str:
        ps = self._profiles_by_app_group.get((int(app), int(group)), [])
        if not ps:
            return ""
        names = [self._profile_display_name(p) for p in ps]
        # De-dup while preserving order
        seen = set()
        out = []
        for n in names:
            if n not in seen:
                seen.add(n)
                out.append(n)
        return ", ".join(out)

    def _label_suffix_for(self, app: int, group: int) -> str:
        """
        Returns a stable suffix like: ' name="Upstairs Dimmer"' or '' if unknown.
        Uses the ingested HA profiles.
        """
        labels = self._labels_for(app, group)
        return f' name="{labels}"' if labels else ""

    def _label_suffix_for_profile(self, p: GroupProfile) -> str:
        n = self._profile_display_name(p)
        return f' name="{n}"' if n else ""

    def _has_pct_profile(self, app: int, group: int) -> bool:
        return any(
            p.level_mode == "pct" and p.virtual_control_source is None
            for p in self._profiles_by_app_group.get((int(app), int(group)), [])
        )

    def _cancel_pending_synthetic_level(self, app: int, group: int) -> None:
        key = (int(app), int(group))
        with self._pending_synthetic_lock:
            timer = self._pending_synthetic_timers.pop(key, None)
        if timer:
            timer.cancel()

    def _delay_synthetic_level_update(
        self,
        app: int,
        group: int,
        level255: int,
        *,
        source: str,
        delay_s: float = 0.75,
    ) -> None:
        key = (int(app), int(group))

        generation = self._read_generation

        def publish_if_still_pending() -> None:
            with self._pending_synthetic_lock:
                if generation != self._read_generation or self._pending_synthetic_timers.get(key) is not timer:
                    return
                self._pending_synthetic_timers.pop(key, None)
                self.handle_cbus_level_update(app=app, group=group, level255=level255, source=source)

        timer = threading.Timer(delay_s, publish_if_still_pending)
        timer.daemon = True

        with self._pending_synthetic_lock:
            old = self._pending_synthetic_timers.pop(key, None)
            self._pending_synthetic_timers[key] = timer
        if old:
            old.cancel()
        timer.start()

    # ----------------------------
    # Publishing helpers
    # ----------------------------
    def publish_state(self, p: GroupProfile, is_on: bool, *, only_if_changed=False):
        payload = "ON" if is_on else "OFF"
        topic = self._topic_for(p, "state")
        with self._state_publish_lock:
            if only_if_changed and self._last_published_state.get(topic) == payload:
                return 'unchanged'
            result = self.mqtt.publish(topic, payload=payload, retain=True, qos=1)
            if result.rc == mqtt.MQTT_ERR_SUCCESS:
                self._last_published_state[topic] = payload
                return 'published'
            self._last_published_state.pop(topic, None)
            return 'failed'

    def _begin_ramp(self, app, group, cmd, level, *, observed=False):
        if self.virtual_controls.contains(app,group): return None
        rates = {v:k for k,v in RAMP_CODES.items()}
        if cmd == 0x09:
            target, seconds = None, None
        elif cmd in rates:
            target, seconds = level, rates[cmd]
        elif cmd in (0x01,0x79):
            target, seconds = (0 if cmd == 0x01 else 255), 0
        else:
            return None
        with self._state_publish_lock:
            return self.ramps.begin(app,group,target,seconds,observed=observed)

    def queue_ramp_readback(self, worker):
        if not self.ramps.enabled or not worker.snapshot()['ready']:
            return
        token = self.ramps.reserve()
        if token is None:
            return
        def readback():
            self._guarded(lambda:self.ramps.send(token,self._send_status_block))
        if not worker.submit(lambda lease:self.execute_queued(readback,lease)):
            self.ramps.release(token)
            self.diagnostics.bump('ramp_readback_queue_rejections_total')

    def request_inventory(self, spec, worker):
        result = self.inventory.request(spec, worker.snapshot()['ready'], self.readonly)
        if not result:
            LOG.warning('Inventory request rejected: %s', self.inventory.snapshot()['last_request_error'])
        return result

    def queue_inventory(self, worker):
        # One short background send, never a wait for a CAL reply on the worker.
        # Keep manager locks out of worker admission to avoid lock-order inversion.
        token = self.inventory.reserve()
        if token is None:
            return
        state = worker.snapshot()
        if (self.readonly or not state['ready'] or state['depth'] or state['active'] or
                not self.ramps.inventory_probe_ready()):
            self.inventory.release(token)
            return
        def operation(lease):
            try:
                lease.atomic(lambda:self.ramps.send_inventory_probe(
                    lambda:self.inventory.transmit(token,self.cni.send_hex_frame)))
            finally:
                self.inventory.release(token)
        try:
            accepted = worker.submit(operation, key='inventory_identify')
        except Exception:
            self.inventory.release(token)
            raise
        if not accepted:
            self.inventory.release(token)

    def queue_health_probe(self, worker):
        if self._health_probe_queued and time.monotonic()-self._health_probe_queued >= 6:
            self._health_probe_queued = False
        if self.readonly or not self.profiles or self._health_probe_queued or self._health_waiting is not None:
            return
        if time.monotonic()-self._last_valid_rx < 120 or not worker.snapshot()['ready']:
            return
        profile = next(iter(self.profiles.values()))
        self._health_probe_queued = time.monotonic()
        def probe():
            self._health_probe_queued = False
            if time.monotonic()-self._last_valid_rx < 120:
                return
            def send(app, start):
                self._health_waiting = (app, start, time.monotonic())
                self._send_status_block(app, start)
            self._guarded(lambda:self.ramps.send_duration_probe(profile.app, profile.group//32*32, send))
        if not worker.submit(lambda lease:self.execute_queued(probe, lease)):
            self._health_probe_queued = False

    def _valid_rx(self, *, status=None):
        self._last_valid_rx = time.monotonic()
        if status is not None and self._health_waiting is not None:
            app, start, _ = self._health_waiting
            if status.app == app and status.start_group == start:
                self._health_waiting = None
                self.diagnostics.bump('health_probe_replies_total')

    def _send_status_block(self, app, start):
        if self.readonly:
            return
        frame = bytes([5,255,0,0x73,7,app,start])
        payload = (frame+bytes([checksum_2s_complement(frame)])).hex().upper()
        self.diagnostics.request(app,start)
        try:
            self.cni.send_hex_frame(payload)
        except Exception:
            self.diagnostics.bump('status_send_failures_total')
            raise
        self.diagnostics.tx('ramp_readback_request',app=app,start_group=start,hex=payload)

    def handle_binary_status(self, reply):
        self.diagnostics.binary_status(reply)
        for group, value in reply.states.items():
            if value not in ('on', 'off'):
                continue  # absence/error must not fabricate an OFF or numeric level
            self._cancel_pending_synthetic_level(reply.app,group)
            with self._state_publish_lock:
                if self.ramps.suppress_binary(reply.app,group):
                    self.diagnostics.bump('ramp_binary_updates_suppressed_total')
                    continue
                for profile in self._profiles_by_app_group.get((reply.app, group), []):
                    if profile.virtual_control_source is not None: continue
                    if profile.level_state_topic == profile.state_topic:
                        # Some existing templates derive state and brightness from a
                        # single numeric topic. An ON/OFF string would corrupt both.
                        self.diagnostics.bump('binary_shared_topic_skips_total')
                        continue
                    result = self.publish_state(profile, value == 'on', only_if_changed=True)
                    if result == 'published':
                        self.diagnostics.binary_published(profile)
                    elif result == 'failed':
                        self.diagnostics.bump('binary_state_publish_failures_total')

    def publish_level(self, p: GroupProfile, level255: int, *, source: str = "ACK") -> None:
        if source == 'ACK':
            self._guarded(lambda: self._publish_level(p, level255, source=source), expire=False)
        else:
            self._publish_level(p, level255, source=source)

    def _publish_level(self, p: GroupProfile, level255: int, *, source: str) -> None:
        """
        Publish readbacks matching HA expectations.

        pct mode: publish brightness topic (0..pct_scale) and state ON/OFF.
        fan mode: publish preset numeric level and state ON/OFF.
        none: publish state ON/OFF only.
        """
        if p.virtual_control_source is not None:
            if source == 'ACK':
                self.virtual_controls.acknowledge(p.app,p.group,RAMP_CODES[0],level255)
            return
        if source == 'STATUS' and (p.net,p.app,p.group) == self._duration_key:
            self._duration_level = int(level255)
            self._duration_level_event.set()
        remember_nonzero = True
        if p.level_mode == 'pct' and self.ramps.enabled:
            if source == 'ACK' or (source != 'STATUS' and self.ramps.suppress_binary(p.app,p.group)):
                return
            if source == 'STATUS':
                self.ramps.observe(p.app,p.group,level255)
                remember_nonzero = self.ramps.remember_level(p.app,p.group,level255)
        level255 = clamp(int(level255), 0, 255)

        if p.level_mode == "pct":
            pct = level255_to_pct(level255, p.pct_scale)
            if self.ramps.enabled and source == 'STATUS' and level255 > 0:
                pct = max(1,pct)  # nonzero raw status must not become a false OFF
            if pct > 0 and remember_nonzero:
                p.last_nonzero_255 = level255
            if p.level_state_topic:
                info = self.mqtt.publish(self._topic_for(p, "level"), payload=str(pct), retain=True, qos=1)
                if info.rc not in (0,) and isinstance(info.rc, int):
                    self.diagnostics.bump('state_publication_rejected_total')
                    return
            self.diagnostics.published(p, level255, source)
            if self._topic_for(p, "state") != self._topic_for(p, "level"):
                self.publish_state(p, pct > 0)
            return

        if p.level_mode == "fan":
            q = quantize_fan_level(level255)
            if q > 0:
                p.last_nonzero_255 = q
            out = p.fan_off_value_for_ha if (q == 0 and p.fan_off_value_for_ha == 5) else q
            if p.level_state_topic:
                info = self.mqtt.publish(self._topic_for(p, "level"), payload=str(out), retain=True, qos=1)
                if info.rc not in (0,) and isinstance(info.rc, int):
                    self.diagnostics.bump('state_publication_rejected_total')
                    return
            self.diagnostics.published(p, level255, source)
            if self._topic_for(p, "state") != self._topic_for(p, "level"):
                self.publish_state(p, q > 0)
            return

        if self.publish_state(p, level255 > 0) != 'failed':
            self.diagnostics.published(p, level255, source)

    def handle_cbus_level_update(self, app: int, group: int, level255: int, *, source: str = "") -> None:
        """
        Publish updates for configured groups and emit useful logs.

        Logging policy:
          - INFO: changes for configured groups
          - DEBUG: unchanged updates, and updates for unconfigured groups (to avoid log spam)
        """
        app_int = int(app)
        group_int = int(group)
        level_int = clamp(int(level255), 0, 255)

        ps = self._profiles_by_app_group.get((app_int, group_int), [])
        suffix = self._label_suffix_for(app_int, group_int)

        key = (app_int, group_int)
        prev = self._last_rx_level.get(key)
        changed = (prev is None) or (prev != level_int)
        self._last_rx_level[key] = level_int

        src = source or "CBUS"

        if ps:
            if changed:
                LOG.info("RX %s app=0x%02X group=%d level=%d%s", src, app_int, group_int, level_int, suffix)
            else:
                LOG.debug("RX %s app=0x%02X group=%d level=%d (unchanged)%s", src, app_int, group_int, level_int, suffix)

            for p in ps:
                self.publish_level(p, level_int, source=src)
        else:
            # Unconfigured: keep noise low
            if changed:
                LOG.debug("RX %s app=0x%02X group=%d level=%d (unconfigured)", src, app_int, group_int, level_int)

    # ----------------------------
    # ACK wait infrastructure
    # ----------------------------
    def _next_tag(self) -> str:
        with self._tag_lock:
            while True:
                tag = chr(ord("g") + (self._tag_index % 20))
                self._tag_index += 1
                if not (self._setup_tag_reserved and tag == 'g'):
                    return tag

    def _register_waiter(self, tag: str) -> AckWaiter:
        w = AckWaiter(event=threading.Event(), result=None)
        with self._ack_lock:
            self._ack_waiters[tag] = w
        return w

    def _complete_ack(self, tag: str, result: str) -> None:
        outcome = {".": "success", "#": "retries_exhausted", "$": "corruption", "%": "clock_loss", "!": "bang"}.get(result, "unknown")
        self.diagnostics.bump("ack_" + outcome + "_tokens_total")
        with self._ack_lock:
            w = self._ack_waiters.get(tag)
            if not w:
                self.diagnostics.bump("ack_unmatched_total")
                return
            w.result = result
            w.event.set()

    def _complete_bang(self) -> None:
        # With serialized writes, there should be at most one pending command.
        with self._ack_lock:
            tags = list(self._ack_waiters.keys())
        if len(tags) != 1:
            self.diagnostics.bump("ack_bang_tokens_total")
        if len(tags) == 1:
            self._complete_ack(tags[0], "!")
        elif len(tags) == 0:
            LOG.debug("RX '!' but no pending command")
        else:
            LOG.warning("RX '!' but multiple pending commands exist (%d) (unexpected)", len(tags))

    def _await_ack(self, tag: str, waiter: AckWaiter) -> Tuple[bool, Optional[str]]:
        got = waiter.event.wait(self.ack_timeout_s)
        res = waiter.result if got else None
        with self._ack_lock:
            self._ack_waiters.pop(tag, None)
        return got, res

    # ----------------------------
    # PCI/CNI transmit
    # ----------------------------
    def _send_lighting_command(self, app_byte: int, cmd: int, group: int, level: Optional[int]) -> bool:
        """
        Send a PCI/CNI lighting command:
          bytes: 05 <app> 00 <cmd> <group> [<level>]
          checksum: 2's complement of byte-sum
          tag: g..z (so we can read ack)

        Returns True only if ACK is tag '.'.
        """
        if self.readonly:
            LOG.info(
                "[readonly] Would send cmd=0x%02X group=%d level=%s%s",
                cmd, group, level, self._label_suffix_for(app_byte, group)
            )
            self.diagnostics.bump("readonly_commands_blocked_total")
            return False

        group = clamp(int(group), 0, 255)
        b = bytearray([0x05, app_byte, 0x00, cmd, group])
        if level is not None:
            b.append(clamp(int(level), 0, 255))

        cks = checksum_2s_complement(bytes(b))
        tag = self._next_tag()

        with self._write_lock:
            waiter = self._register_waiter(tag)
            payload = b.hex().upper() + f"{cks:02X}" + tag
            self.diagnostics.bump("command_attempts_total")
            started = time.monotonic()
            watch = None
            def send_command():
                nonlocal watch
                watch = self._begin_ramp(app_byte,group,cmd,level)
                if watch is not None:
                    self._cancel_pending_synthetic_level(app_byte,group)
                self.virtual_controls.capture_write(app_byte,group)
                self.cni.send_hex_frame(payload)
            try:
                self._guarded(send_command)
                self.diagnostics.tx("lighting_command", app=app_byte, group=group, command=cmd,
                                    level=level, tag=tag, hex=payload[:-1])
                got, res = self._await_ack(tag, waiter)
            except CommandRejected:
                self.ramps.ack(watch,False)
                raise
            except Exception:
                self.ramps.ack(watch,False)
                self.diagnostics.command_failure("send_failure", app=app_byte, group=group)
                self.diagnostics.bump("command_send_failures_total")
                self.diagnostics.event("command_result", "LOCAL", result="send_failure", tag=tag)
                raise
            finally:
                # A failed send must not leave a waiter attributed to a later command.
                with self._ack_lock:
                    self._ack_waiters.pop(tag, None)

        if res == 'cancelled':
            self.ramps.ack(watch,False)
            raise CommandRejected('session_changed')
        self._guarded(lambda: None, expire=False)
        outcome = "timeout" if not got else {".": "success", "#": "retries_exhausted", "$": "corruption", "%": "clock_loss", "!": "bang"}.get(res, "unknown")
        self.diagnostics.bump("command_" + outcome + "_total")
        if outcome != "success":
            self.diagnostics.command_failure(outcome, app=app_byte, group=group)
        if got:
            self.diagnostics.bump("command_acks_completed_total")
            self.diagnostics.bump("command_ack_latency_ms_sum", (time.monotonic() - started) * 1000)
        self.diagnostics.event("command_result", "LOCAL", app=app_byte, group=group, tag=tag,
                               result=outcome, elapsed_ms=round((time.monotonic() - started) * 1000, 1))
        if not got:
            self.ramps.ack(watch,False)
            lease = getattr(self._command_local, 'lease', None)
            if lease is not None:
                lease.invalidate()  # discard queue and close socket before tag reuse
            LOG.warning(
                "No ACK from CNI for tag=%s cmd=0x%02X group=%d level=%s%s",
                tag, cmd, group, level, self._label_suffix_for(app_byte, group)
            )
            return False

        self.ramps.ack(watch, got and res == ".")
        if res == ".":
            LOG.info(
                "CNI ACK %s. (success) cmd=0x%02X group=%d level=%s%s",
                tag, cmd, group, level, self._label_suffix_for(app_byte, group)
            )
            return True

        LOG.warning(
            "CNI ACK %s%s (failure) cmd=0x%02X group=%d level=%s%s",
            tag, res, cmd, group, level, self._label_suffix_for(app_byte, group)
        )
        return False

    def write_off(self, app_byte: int, group: int) -> bool:
        return self._send_lighting_command(app_byte=app_byte, cmd=0x01, group=group, level=None)

    def write_on(self, app_byte: int, group: int) -> bool:
        return self._send_lighting_command(app_byte=app_byte, cmd=0x79, group=group, level=None)

    def write_ramp_to_level(self, app_byte: int, group: int, level255: int, ramp_cmd: int) -> bool:
        return self._send_lighting_command(app_byte=app_byte, cmd=ramp_cmd, group=group, level=level255)

    def _duration_start_level(self, profile):
        self._duration_key = (profile.net, profile.app, profile.group)
        try:
            return self._wait_duration_start_level(profile)
        finally:
            self._duration_key = None

    def _wait_duration_start_level(self, profile):
        # Never use a remembered ON value or old HA state to calculate a duration.
        # This runs on the existing command worker; the independent reader delivers
        # the numeric reply. Lease guards prevent sends after queue/session expiry.
        deadline = time.monotonic()+4
        session = self._duration_session
        self._duration_key = (profile.net, profile.app, profile.group)
        self._duration_level = None
        self._duration_level_event.clear()
        while time.monotonic() < deadline:
            lease = getattr(self._command_local, 'lease', None)
            if lease is not None:
                lease.yield_to_interactive()
            if session != self._duration_session:
                return None
            def probe(app, start):
                self._duration_level = None
                self._duration_level_event.clear()
                self._send_status_block(app,start)
            sent = self._guarded(lambda:self.ramps.send_duration_probe(
                profile.app,profile.group//32*32,probe))
            if sent:
                break
            self._duration_level_event.wait(.05)
            self._duration_level_event.clear()
        else:
            return None
        # The send callback cleared any sample received while waiting for budget.
        # No transaction IDs exist: a coincident valid unsolicited numeric report
        # is also acceptable fresh network evidence, as with ordinary readback.
        remaining = min(3,max(0,deadline-time.monotonic()))
        until = time.monotonic()+remaining
        while self._duration_level is None and time.monotonic() < until:
            lease = getattr(self._command_local, 'lease', None)
            if lease is not None:
                lease.yield_to_interactive()
            if session != self._duration_session:
                return None
            self._duration_level_event.wait(min(.05,max(0,until-time.monotonic())))
        if session != self._duration_session:
            return None
        self._guarded(lambda:None)
        return self._duration_level

    def _handle_transition(self, profile, text):
        if profile.level_mode != 'pct' or not profile.level_command_topic:
            self.diagnostics.bump('transition_rejected_total')
            self.diagnostics.command_failure('unsupported_profile', app=profile.app, group=profile.group)
            return
        try:
            action, level, seconds = parse_transition_payload(text, profile.pct_scale)
        except ValueError:
            self.diagnostics.bump('transition_rejected_total')
            self.diagnostics.command_failure('invalid_transition', app=profile.app, group=profile.group)
            LOG.warning('Rejected invalid dimmer transition')
            return
        duration = action in ('duration','duration_restore')
        if duration and profile.virtual_control_source is not None and seconds:
            self.diagnostics.command_failure('virtual_duration_unsupported',app=profile.app,group=profile.group)
            return
        start_level = nominal_duration = None
        requested_seconds = seconds
        if duration:
            if self.readonly or not self.ramps.enabled:
                self.diagnostics.command_failure('readonly' if self.readonly else 'tracking_disabled', app=profile.app, group=profile.group)
                self.diagnostics.bump('transition_rejected_total')
                return
            target = (profile.last_nonzero_255 if profile.last_nonzero_255 > 0 else 255) if action == 'duration_restore' else pct_to_level255(level,profile.pct_scale)
            if seconds:
                start_level = self._duration_start_level(profile)
                if start_level is None:
                    self.diagnostics.command_failure('fresh_level_unavailable', app=profile.app, group=profile.group)
                    self.diagnostics.bump('duration_level_unavailable_total')
                    self.diagnostics.event('duration_transition_rejected','LOCAL',group=profile.group,
                                           result='fresh_level_unavailable')
                    LOG.warning('Duration transition rejected: no fresh level available for group=%d',profile.group)
                    return
                seconds, nominal_duration = nearest_duration_rate(start_level,target,seconds)
            else:
                seconds, nominal_duration = 0, 0.
        self.diagnostics.bump('transition_requests_total')
        if action == 'stop':
            # Stop carries no level. Never invent the stopped brightness.
            ok = self._send_lighting_command(app_byte=profile.app, cmd=0x09,
                                              group=profile.group, level=None)
            target = None
        else:
            if not duration:
                target = pct_to_level255(level, profile.pct_scale)
            # Even target zero must use RAMP, rather than immediate OFF.
            ok = self.write_ramp_to_level(profile.app, profile.group, target, RAMP_CODES[seconds])
        if ok:
            def record():
                self._cancel_pending_synthetic_level(profile.app, profile.group)
                self.diagnostics.transition_transmitted(profile, target, seconds, stopped=action == 'stop')
                if duration:
                    self.diagnostics.duration_transmitted(profile,start_level,target,
                        requested_seconds,seconds,nominal_duration)
                    LOG.info('Duration transition group=%d target=%d requested=%ss full_scale=%ss nominal=%.3fs',
                             profile.group,target,requested_seconds,seconds,nominal_duration)
            self._guarded(record, expire=False)
            if profile.virtual_control_source is not None:
                cmd = 0x09 if action == 'stop' else RAMP_CODES[seconds]
                self._guarded(lambda:self.virtual_controls.acknowledge(profile.app,profile.group,cmd,target),expire=False)
            # These opt-in commands do not publish a target as current brightness,
            # even at rate zero: only subsequent monitored/status traffic does.

    # ----------------------------
    # MQTT command handling (publish ONLY on ACK success)
    # ----------------------------
    def sync_virtual_level(self, profile: GroupProfile, payload: bytes, observed: int) -> None:
        """Mirror an external controller's level without emitting a user action."""
        if profile.virtual_control_source is None or not re.fullmatch(rb'(?:0|[1-9][0-9]{0,2})', payload):
            return
        percent = int(payload)
        if percent > profile.pct_scale:
            return
        target = pct_to_level255(percent, profile.pct_scale)
        if not self.virtual_controls.feedback_needed(profile, target, observed):
            return
        cmd = RAMP_CODES[0] if target else 0x01
        ok = (self.write_ramp_to_level(profile.app, profile.group, target, cmd)
              if target else self.write_off(profile.app, profile.group))
        if ok:
            self._guarded(lambda: self.virtual_controls.acknowledge(
                profile.app, profile.group, cmd, target, origin='external_feedback'), expire=False)

    def handle_mqtt_command(self, topic: str, payload: bytes) -> None:
        text = payload.decode("utf-8", errors="ignore").strip()
        LOG.info("MQTT %s payload=%r", topic, text)

        m = re.match(r"^cbus/write/(\d+)/(\d+)/(\d+)/(switch|ramp)$", topic)
        if not m:
            return

        net = int(m.group(1))
        app = int(m.group(2))
        group = int(m.group(3))
        action = m.group(4)

        p = self._get_profile(net, app, group)
        if p is None:
            LOG.warning("Ignoring write to unknown group=%d (net=%d app=%d)", group, net, app)
            return

        allowed_topic = p.command_topic if action == "switch" else p.level_command_topic
        if topic != allowed_topic:
            self.diagnostics.bump("commands_not_enabled_total")
            LOG.warning("Ignoring command not enabled for this profile")
            return

        is_fan = (p.level_mode == "fan")
        is_dimmer = (p.level_mode == "pct")

        # Lighting application in your setup is decimal 56 => hex 0x38 for PCI payload.
        app_byte = 0x38 if app == 56 else app
        p_suffix = self._label_suffix_for_profile(p)

        if action == "switch":
            if text.upper() == "OFF":
                ok = self.write_off(app_byte, group)
                if ok:
                    self.publish_level(p, 0)
                return

            if text.upper() == "ON":
                if is_fan:
                    ok = self.write_ramp_to_level(app_byte, group, level255=10, ramp_cmd=self.dimmer_ramp_cmd)
                    if ok:
                        self.publish_level(p, 10)
                    return

                if is_dimmer:
                    level255 = p.last_nonzero_255 if p.last_nonzero_255 > 0 else 255
                    ok = self.write_ramp_to_level(app_byte, group, level255=level255, ramp_cmd=RAMP_CODES[0])
                    if ok:
                        self.publish_level(p, level255)
                    return

                ok = self.write_on(app_byte, group)
                if ok:
                    self.publish_level(p, 255)
                return

            self.diagnostics.command_failure("invalid_switch_payload", app=app, group=group)
            LOG.warning("Unexpected switch payload for group=%d%s: %r", group, p_suffix, text)
            return

        # Structured transitions are opt-in on an already permitted brightness
        # topic. Preserve the existing numeric/comma behavior for HA controls.
        if text.startswith(('{', '[', '"', '\ufeff')):
            if len(payload) > 256:
                self.diagnostics.bump('transition_rejected_total')
                self.diagnostics.command_failure('invalid_transition_encoding_or_size', app=app, group=group)
                return
            try:
                strict_text = payload.decode('utf-8').strip()
            except UnicodeDecodeError:
                self.diagnostics.bump('transition_rejected_total')
                self.diagnostics.command_failure('invalid_transition_encoding_or_size', app=app, group=group)
                return
            self._handle_transition(p, strict_text)
            return

        # action == "ramp"
        val = parse_first_int(text)
        if val is None:
            self.diagnostics.command_failure("invalid_numeric_payload", app=app, group=group)
            LOG.warning("Bad ramp payload for group=%d%s: %r", group, p_suffix, text)
            return

        if is_fan:
            level255 = clamp(val, 0, 255)
            if level255 <= 0:
                ok = self.write_off(app_byte, group)
                if ok:
                    self.publish_level(p, 0)
            else:
                ok = self.write_ramp_to_level(app_byte, group, level255=level255, ramp_cmd=self.dimmer_ramp_cmd)
                if ok:
                    self.publish_level(p, level255)
            return

        if is_dimmer:
            level_pct = clamp(val, 0, p.pct_scale)
            if level_pct <= 0:
                ok = self.write_off(app_byte, group)
                if ok:
                    self.publish_level(p, 0)
                return

            level255 = pct_to_level255(level_pct, p.pct_scale)
            ok = self.write_ramp_to_level(app_byte, group, level255=level255, ramp_cmd=RAMP_CODES[0])
            if ok:
                self.publish_level(p, level255)
            return

        # relay-like ramp
        if val <= 0:
            ok = self.write_off(app_byte, group)
            if ok:
                self.publish_level(p, 0)
        else:
            ok = self.write_on(app_byte, group)
            if ok:
                self.publish_level(p, 255)

    # ----------------------------
    # Init + status + resync (manual use)
    # ----------------------------
    def send_init(self, app: int, monitor: bool = False) -> None:
        """
        PCI init sequence used in your setup.
        """
        if self.readonly:
            LOG.info("[readonly] Skipping CNI initialization")
            return
        self._setup_tag_reserved = True  # setup ACK g must never satisfy a lighting write
        self.cni.send_line("~~~")
        self.diagnostics.tx("initialization")
        time.sleep(0.1)
        if app != 56:
            LOG.warning("Init strings are hard-coded for app=56 (0x38). You passed app=%d.", app)

        self._pending_setup = {"A3210038": time.monotonic()+10,
                               "A3420002": time.monotonic()+10,
                               "A3300079" if monitor else "A3300059": time.monotonic()+10}
        self.cni.send_line("A3210038g")
        self.diagnostics.tx("initialization")
        time.sleep(0.05)
        self.cni.send_line("A3420002g")
        self.diagnostics.tx("initialization")
        time.sleep(0.05)
        self.cni.send_line("A3300079g" if monitor else "A3300059g")
        self.diagnostics.tx("initialization")
        time.sleep(0.05)

    def request_status_blocks(self, app_byte: int, groups: Set[int], include_96: bool = False) -> None:
        if self.readonly:
            LOG.info("[readonly] Skipping CNI status requests")
            return
        if not groups:
            return
        # include_96 is retained for CLI compatibility; every configured block is queried.
        starts = sorted({(group // 32) * 32 for group in groups})
        for start in starts:
            frame = bytes([0x05, 0xFF, 0x00, 0x73, 0x07, app_byte, start])
            cks = checksum_2s_complement(frame)
            payload = frame.hex().upper() + f"{cks:02X}"
            LOG.info("Requesting status start_group=%d (0x%02X)", start, start)
            def send_status():
                self.diagnostics.request(app_byte, start)
                self.cni.send_hex_frame(payload)
            try:
                self._guarded(send_status)
            except CommandRejected:
                raise
            except Exception:
                self.diagnostics.bump("status_send_failures_total")
                raise
            self.diagnostics.tx("status_request", app=app_byte, start_group=start, hex=payload)
            time.sleep(0.2)

    def request_resync(self, mode: str = "configured") -> None:
        if self.readonly:
            LOG.info("[readonly] Skipping CNI resync")
            return
        apps = {k[1] for k in self.profiles.keys()}
        app = 56 if 56 in apps else (next(iter(apps)) if apps else 56)
        app_byte = 0x38 if app == 56 else app

        if mode == "full":
            starts = list(range(0, 256, 32))
        else:
            groups = {k[2] for k in self.profiles.keys() if k[1] == app}
            starts = sorted({(g // 32) * 32 for g in groups})
            if not starts:
                return

        for start in starts:
            frame = bytes([0x05, 0xFF, 0x00, 0x73, 0x07, app_byte, start])
            cks = checksum_2s_complement(frame)
            payload = frame.hex().upper() + f"{cks:02X}"
            LOG.info("Resync: requesting status start_group=%d (mode=%s)", start, mode)
            def send_status():
                self.diagnostics.request(app_byte, start)
                self.cni.send_hex_frame(payload)
            try:
                self._guarded(send_status)
            except CommandRejected:
                raise
            except Exception:
                self.diagnostics.bump("status_send_failures_total")
                raise
            self.diagnostics.tx("status_request", app=app_byte, start_group=start, hex=payload)
            time.sleep(0.2)

    # ----------------------------
    # Read loop: process ACK tokens + normal C-Bus traffic
    # ----------------------------
    def run_forever(self, init: bool, status: bool, status_include_96: bool = False, on_ready=None, monitor: bool = False) -> None:
        apps = {k[1] for k in self.profiles.keys()}
        app = 56 if 56 in apps else (next(iter(apps)) if apps else 56)

        if init:
            LOG.info("Sending init sequence")
            self.send_init(app=app, monitor=monitor)

        if status:
            groups = {k[2] for k in self.profiles.keys() if k[1] == app}
            self.request_status_blocks(app_byte=0x38 if app == 56 else app, groups=groups, include_96=status_include_96)

        LOG.info("Entering read loop")
        self._last_valid_rx = time.monotonic()
        self.virtual_controls.ready()
        if on_ready is not None:
            on_ready()
        while True:
            self.health_progress()
            if self._health_waiting is not None and time.monotonic()-self._health_waiting[2] >= 10:
                self.diagnostics.bump('health_probe_timeouts_total')
                raise ConnectionError('CNI functional status probe timed out')
            raw = self.cni.recv_line_bytes()
            if raw is None or not raw:
                continue

            self.diagnostics.rx()
            # ACK tokens are returned as standalone "lines" by cni_connection
            text_line = raw.decode("ascii", errors="ignore").strip()
            if text_line:
                if BANG_LINE_RE.match(text_line):
                    self.diagnostics.bump("ack_tokens_total")
                    self.diagnostics.event("ack", "RX", code="!")
                    LOG.debug("RX: '!'")
                    self._complete_bang()
                    continue

                if ACK_LINE_RE.match(text_line):
                    self._valid_rx()
                    tag = text_line[0]
                    res = text_line[1]
                    self.diagnostics.bump("ack_tokens_total")
                    self.diagnostics.event("ack", "RX", tag=tag, code=res)
                    LOG.debug("RX ACK token: %s%s", tag, res)
                    self._complete_ack(tag, res)
                    continue

                # Some devices may echo commands; ignore echoes
                if text_line.startswith("\\"):
                    self.diagnostics.bump("echo_tokens_total")
                    self.diagnostics.event("echo", "RX")
                    LOG.debug("RX echo ignored: %r", text_line)
                    continue

            pending = [cmd for cmd, deadline in self._pending_setup.items()
                       if time.monotonic() <= deadline]
            setup = parse_interface_reply(text_line, pending)
            if setup:
                self._valid_rx()
                if setup.get('unit') is not None:
                    self.inventory.set_interface_unit(setup['unit'])
                self.diagnostics.bump('interface_setup_replies_total')
                self.diagnostics.event('interface_setup_reply', 'RX', **setup)
                self._pending_setup = {cmd: deadline for cmd, deadline in self._pending_setup.items()
                                       if int(cmd[2:4],16) != setup['parameter'] and time.monotonic() <= deadline}
                continue

            # Normal hex traffic
            norm = normalize_hex_from_bytes(raw)
            if not norm:
                self.diagnostics.bump("nonhex_tokens_total")
                self.diagnostics.event("unclassified", "RX")
                LOG.debug("RX non-hex/empty after normalize: raw=%r text=%r", raw, text_line)
                continue

            # DEBUG: show every inbound non-ACK frame (parsed or not)
            LOG.debug("RX frame: raw=%r norm=%s", raw, norm)

            identity = parse_identity_reply(norm)
            if identity:
                self._valid_rx()
                matched = self.inventory.receive(identity)
                self.diagnostics.bump('rx_identity_total')
                self.diagnostics.event('inventory_identity_reply', 'RX', unit=identity.unit,
                                       attribute=identity.attribute, matched=matched)
                continue

            health = parse_device_health_reply(norm) or parse_device_voltage_reply(norm)
            if health:
                self._valid_rx()
                matched = self.inventory.receive(health)
                self.diagnostics.bump('rx_device_health_total')
                self.diagnostics.event('inventory_health_reply', 'RX', unit=health.unit,
                                       attribute=health.attribute, matched=matched)
                continue

            evidence = parse_device_health_evidence(norm)
            if evidence and self.inventory.record_health_evidence(evidence):
                self._valid_rx()
                self.diagnostics.bump('rx_device_health_unrecognized_total')
                continue

            presence = parse_binary_status_reply(norm)
            if presence and presence.app == 0xFF:
                self._valid_rx()
                matched = self.inventory.receive_presence(presence)
                self.diagnostics.bump('rx_presence_total')
                self.diagnostics.event('inventory_presence_report', 'RX',
                                       start_group=presence.start_group,
                                       slots=len(presence.states), matched=matched)
                continue

            category = diagnose_frame(norm)
            self.diagnostics.bump("rx_" + category + "_total")
            if category == 'unsupported':
                self.diagnostics.sample_unsupported(norm)
            self.diagnostics.event(category + "_frame", "RX", hex=norm[:160], truncated=len(norm) > 160)
            if norm != text_line.upper():
                self.diagnostics.bump("normalized_tokens_total")
            binary_reply = parse_binary_status_reply(norm)
            if binary_reply and binary_reply.app == 0x38:
                self._valid_rx()
                self.handle_binary_status(binary_reply)
                continue
            sr = parse_status_reply(norm)
            if sr and sr.app == 0x38:
                self._valid_rx(status=sr)
                self.diagnostics.status(sr)
                LOG.debug(
                    "RX status-reply: hdr=0x%02X coding=0x%02X app=0x%02X start_group=%d",
                    sr.hdr, sr.coding, sr.app, sr.start_group
                )
                for g, lvl in sr.levels.items():
                    if lvl is None:
                        continue
                    self._cancel_pending_synthetic_level(sr.app, g)
                    self.handle_cbus_level_update(app=sr.app, group=g, level255=lvl, source="STATUS")
                continue

            labels = parse_monitored_labels(norm)
            for label in labels:
                self._valid_rx()
                self.dlt_labels.observe(label)
            if labels and category == 'label':
                continue

            sals = parse_monitored_sals(norm)
            for sal in (item for item in sals if item.app == 0x38):
                self.inventory.observe_unit(sal.dev)
                self._valid_rx()
                self.diagnostics.bump("lighting_commands_observed_total")
                self.diagnostics.observed(sal.app, sal.group)
                self.diagnostics.event("lighting", "RX", app=sal.app, group=sal.group,
                                       unit=sal.dev, command=sal.cmd, level=sal.level)
                if self.virtual_controls.contains(sal.app,sal.group):
                    self.virtual_controls.command(sal.app,sal.group,sal.cmd,sal.level,unit=sal.dev)
                    continue
                if self.ramps.enabled and self._has_pct_profile(sal.app,sal.group):
                    self._begin_ramp(sal.app,sal.group,sal.cmd,sal.level,observed=True)
                    self._cancel_pending_synthetic_level(sal.app,sal.group)
                    if sal.cmd == 0x09:
                        self.diagnostics.bump('transition_stops_observed_total')
                    continue
                if sal.cmd == 0x09:
                    self._cancel_pending_synthetic_level(sal.app, sal.group)
                    self.diagnostics.bump('transition_stops_observed_total')
                    continue
                if sal.level is not None:
                    lvl = sal.level

                    if (
                        self._has_pct_profile(sal.app, sal.group)
                        and sal.cmd == 0x0A
                        and (lvl <= 1 or lvl >= 254)
                    ):
                        LOG.debug(
                            "RX SAL cmd=0x%02X group=%d edge level=%d; delaying for final dim level%s raw=%s",
                            sal.cmd,
                            sal.group,
                            lvl,
                            self._label_suffix_for(sal.app, sal.group),
                            sal.raw_hex,
                        )
                        self._delay_synthetic_level_update(
                            app=sal.app,
                            group=sal.group,
                            level255=lvl,
                            source=f"SAL cmd=0x{sal.cmd:02X}",
                            delay_s=5.0,
                        )
                        continue

                    self._cancel_pending_synthetic_level(sal.app, sal.group)
                else:
                    # cmd 0x79 is ON, 0x01 is OFF
                    if sal.cmd == 0x79:
                        lvl = 255
                    elif sal.cmd == 0x01:
                        lvl = 0
                    else:
                        LOG.debug("RX SAL cmd=0x%02X without level; ignored (raw=%s)", sal.cmd, sal.raw_hex)
                        continue

                    if self._has_pct_profile(sal.app, sal.group):
                        LOG.debug(
                            "RX SAL cmd=0x%02X group=%d has no explicit level; delaying synthetic level=%d%s raw=%s",
                            sal.cmd,
                            sal.group,
                            lvl,
                            self._label_suffix_for(sal.app, sal.group),
                            sal.raw_hex,
                        )
                        self._delay_synthetic_level_update(
                            app=sal.app,
                            group=sal.group,
                            level255=lvl,
                            source=f"SAL cmd=0x{sal.cmd:02X}",
                        )
                        continue

                LOG.debug(
                    "RX SAL: dev=0x%02X app=0x%02X cmd=0x%02X group=%d level=%d%s raw=%s",
                    sal.dev, sal.app, sal.cmd, sal.group, lvl,
                    self._label_suffix_for(sal.app, sal.group),
                    sal.raw_hex
                )
                self.handle_cbus_level_update(
                    app=sal.app,
                    group=sal.group,
                    level255=lvl,
                    source=f"SAL cmd=0x{sal.cmd:02X}",
                )
                continue

            if sals:
                continue
            LOG.debug("Unparsed RX line: raw=%r norm=%s", raw, norm)


class VirtualControls:
    """Session-local control model, never a measurement of a physical load.

    Only opted-in groups enter here. Full-scale ramp rates are estimated with a
    monotonic clock; unknown starts remain unknown until an absolute command.
    No sockets, timers, persistence, replay queues or writes back to the bus.
    """
    def __init__(self, bridge, clock=None):
        import uuid
        self.bridge=bridge
        self.clock=clock or time.monotonic
        self.lock=threading.RLock()
        self.profiles={(p.app,p.group):p for p in bridge.profiles.values()
                       if p.virtual_control_source is not None}
        self.states={}
        self.observations={key:0 for key in self.profiles}
        self.session=uuid.uuid4().hex
        self.sequence=0
        self.active=False

    def contains(self, app, group): return (app,group) in self.profiles

    def capture_write(self,app,group):
        with self.lock:
            self.bridge._command_local.virtual_token=(app,group,self.session,self.observations[(app,group)]) if (app,group) in self.profiles else None

    def acknowledge(self,app,group,cmd,level,*,origin='transmitted_command'):
        with self.lock:
            token=getattr(self.bridge._command_local,'virtual_token',None)
            if token and token[:2]==(app,group):
                self.bridge._command_local.virtual_token=None
                if token[2:]!=(self.session,self.observations[(app,group)]):
                    self.bridge.diagnostics.bump('virtual_control_superseded_acks_total')
                    return False
            return self.command(app,group,cmd,level,origin=origin)

    def observation_count(self, profile):
        with self.lock:
            return self.observations[(profile.app, profile.group)]

    def feedback_needed(self, profile, target, observed):
        key = (profile.app, profile.group)
        with self.lock:
            state = self.states.get(key, {})
            return (self.active and self.observations[key] == observed
                    and state.get('ramp') is None and state.get('level') != target)

    def availability_topic(self,p):return f'cbus/read/{p.net}/{p.app}/{p.group}/control_availability'

    def reset(self):
        import uuid
        with self.lock:
            self.active=False;self.states.clear();self.session=uuid.uuid4().hex;self.sequence=0
            for p in self.profiles.values():
                self.bridge.mqtt.publish(self.availability_topic(p),payload='offline',qos=1,retain=True)

    def ready(self):
        with self.lock:self.active=True

    def _sample(self,s,now):
        ramp=s.get('ramp')
        if ramp and s['level'] is not None:
            start,target,at,seconds=ramp
            delta=255*max(0,now-at)/seconds
            s['level']=min(target,start+delta) if target>=start else max(target,start-delta)
            if s['level']==target:s['ramp']=None

    def _emit(self,p,s,action,*,force=False):
        import json
        level=None if s['level'] is None else clamp(round(s['level']),0,255)
        pct=None if level is None else level255_to_pct(level,p.pct_scale)
        if level and pct == 0:pct=1
        if not force and pct==s.get('published_pct'):return
        if action in ('level','stop') and pct and s.get('published_pct') in (None,0):action='on'
        if pct is not None:
            # Retained display state is separate from the non-retained action stream.
            # QoS 0 avoids a Paho reconnect queue; availability invalidates old sessions.
            info=self.bridge.mqtt.publish(self.bridge._topic_for(p,'level'),payload=str(pct),qos=0,retain=True)
            if info.rc != mqtt.MQTT_ERR_SUCCESS:return
            s['published_pct']=pct
            if p.state_topic!=p.level_state_topic:
                self.bridge.mqtt.publish(p.state_topic,payload='ON' if level else 'OFF',qos=0,retain=True)
            if level:p.last_nonzero_255=level
            self.bridge.diagnostics.published(p,level,'VIRTUAL_ESTIMATE' if s['estimated'] else 'VIRTUAL_COMMAND')
            self.bridge.mqtt.publish(self.availability_topic(p),payload='online',qos=1,retain=True)
        self.sequence+=1
        event={'schema':1,'session':self.session,'sequence':self.sequence,
               'action':action,'net':p.net,'app':p.app,'group':p.group,
               'unit':s['unit'],'level':level,'percent':pct,'origin':s['origin'],
               'ts':time.time(),'semantics':'virtual_command_model','estimated':s['estimated'],
               'physical_confirmed':False,'ramping':s.get('ramp') is not None,
               'command':s['last'][0] if s.get('last') else None}
        self.bridge.mqtt.publish(f'cbus/bridge/controls/{p.net}/{p.app}/{p.group}/event',
                                payload=json.dumps(event,separators=(',',':')),qos=0,retain=False)

    def command(self,app,group,cmd,level,*,unit=None,origin='observed_command'):
        with self.lock:
            p=self.profiles.get((app,group))
            if not p or not self.active:return False
            if origin=='observed_command' and unit!=p.virtual_control_source:
                self.bridge.diagnostics.bump('virtual_control_foreign_source_total');return False
            now=self.clock()
            s=self.states.setdefault((app,group),{'level':None,'ramp':None,'estimated':False,
                'unit':unit,'origin':origin,'last':None,'last_at':float('-inf')})
            signature=(cmd,level)
            if s['last']==signature and now-s['last_at']<=1:
                self.bridge.diagnostics.bump('virtual_control_duplicates_total');return False
            # Repeated copies of an active ramp must not restart its clock.
            rate={v:k for k,v in RAMP_CODES.items()}.get(cmd)
            if s['ramp'] and rate and s['ramp'][1]==level and s['ramp'][3]==rate:return False
            moving_before = s['ramp'] is not None
            if origin=='observed_command':self.observations[(app,group)]+=1
            self._sample(s,now)
            before=s['level'];was_on=before is not None and before>0
            s.update(last=signature,last_at=now,unit=unit,origin=origin)
            if cmd==0x09:
                moving=moving_before
                s['ramp']=None
                if moving or before is None:self._emit(p,s,'stop',force=True)
                return True
            target=255 if cmd==0x79 else 0 if cmd==0x01 else level
            seconds=0 if cmd in (0x79,0x01) else rate
            if seconds is None or target is None:return False
            if seconds and before is None:
                # The bus supplies a target, not a current level. Do not invent an
                # initial volume or jump to a high endpoint while a button is held.
                s['ramp']=None;s['estimated']=True
                self._emit(p,s,'unknown_ramp',force=True)
                return True
            s['ramp']=None
            if seconds and before!=target:
                s['ramp']=(before,target,now,seconds);s['estimated']=True
                return True
            s['level']=target;s['estimated']=False
            action='off' if target==0 else 'on' if not was_on else 'level'
            if target!=before:self._emit(p,s,'feedback' if origin=='external_feedback' else action)
            return True

    def tick(self):
        with self.lock:
            if not self.active:return
            now=self.clock()
            for key,s in self.states.items():
                if s['ramp']:
                    self._sample(s,now)
                    self._emit(self.profiles[key],s,'off' if s['level']==0 else 'level')


class DltLabels:
    """Explicit local text labels, serialized on the existing session worker.

    No timers, sockets, persistence or startup replay. Cached ACKs are short-lived
    transmission evidence only; never proof that a particular DLT displayed text.
    """
    MIN_INTERVAL = 1.0
    DEDUP_SECONDS = 30.0

    def __init__(self, bridge, targets=(), clock=None):
        self.bridge = bridge
        self.targets = frozenset(targets)
        if len(self.targets) > 16 or any(type(g) is not int or not 0 <= g <= 254 for g in self.targets):
            raise ValueError('Invalid DLT label target allowlist')
        self.topics = {f'cbus/write/254/56/{g}/label': g for g in self.targets}
        self.clock = clock or time.monotonic
        self.lock = threading.RLock()
        self.epoch = 0
        self.cache = {}  # at most16 targets *2 languages *4 variants
        self.last_sent = float('-inf')

    def reset(self):
        with self.lock:
            self.epoch += 1
            self.cache.clear()
            # Preserve rate limit across reconnects, but not duplicate evidence.

    def snapshot(self):
        return {'enabled': bool(self.targets), 'targets': sorted(self.targets),
                'min_send_interval_s': self.MIN_INTERVAL,
                'text_limit_ascii_bytes': 16, 'variant_numbering': 'Toolkit_1_to_4',
                'delivery_semantics': 'cni_ack_not_display_confirmation'}

    def _result(self, request, outcome):
        import json
        self.bridge.diagnostics.bump('dlt_label_' + outcome + '_total')
        result = {'schema': 1, 'ts': int(time.time()), 'net': 254, 'app': 56,
                  'group': request.group, 'language': request.language,
                  'variant': request.variant, 'text': request.text,
                  'result': outcome, 'display_confirmed': False}
        self.bridge.mqtt.publish(f'cbus/read/254/56/{request.group}/label_result',
                                payload=json.dumps(result, separators=(',', ':')),
                                qos=0, retain=False)

    def admit(self, topic, payload, enqueue):
        if topic not in self.topics:
            self.bridge.diagnostics.bump('dlt_label_unconfigured_total')
            return False
        if self.bridge.readonly or len(payload) > 256:
            self.bridge.diagnostics.bump('dlt_label_rejected_total')
            return False
        try:
            request = parse_dlt_label_request(self.topics[topic], payload)
        except ValueError:
            self.bridge.diagnostics.bump('dlt_label_invalid_total')
            return False
        accepted = enqueue(lambda: self.send(request), interactive=False,
                           key=('dlt-label', request.group, request.language, request.variant))
        if not accepted:
            self._result(request, 'queue_rejected')
        return accepted

    def observe(self, label):
        self.bridge.diagnostics.event('dlt_label', 'RX', app=label.app, group=label.group,
                                      unit=label.dev, language=label.language, variant=label.variant,
                                      text=label.text)
        if label.app != 56 or label.group not in self.targets:
            return
        key = (label.group, label.language, label.variant)
        with self.lock:
            cached = self.cache.get(key)
            if cached and cached[0] != label.text:
                self.cache.pop(key, None)

    def send(self, request):
        b = self.bridge
        # Build and validate before acquiring the write lock. Never send raw MQTT.
        frame = build_dlt_label_frame(request)
        if request.group not in self.targets or b.readonly:
            b.diagnostics.bump('dlt_label_rejected_total')
            return False
        key = (request.group, request.language, request.variant)
        with self.lock:
            epoch, now = self.epoch, self.clock()
            cached = self.cache.get(key)
            if cached and cached[0] == request.text and now - cached[1] < self.DEDUP_SECONDS:
                b._guarded(lambda: self._result(request, 'duplicate_skipped'))
                return False
            if now - self.last_sent < self.MIN_INTERVAL:
                b._guarded(lambda: self._result(request, 'rate_limited'))
                return False
        tag = b._next_tag()
        with b._write_lock:
            waiter = b._register_waiter(tag)
            try:
                def transmit():
                    with self.lock:
                        if epoch != self.epoch:
                            raise CommandRejected('session_changed')
                        self.last_sent = self.clock()
                    b.cni.send_hex_frame(frame + tag)
                b._guarded(transmit)
                b.diagnostics.tx('dlt_label', app=56, group=request.group, tag=tag,
                                 language=request.language, variant=request.variant, hex=frame)
                b.diagnostics.bump('dlt_label_attempts_total')
                got, result = b._await_ack(tag, waiter)
            except CommandRejected:
                raise
            except Exception:
                b.diagnostics.bump('dlt_label_send_failure_total')
                raise
            finally:
                with b._ack_lock:
                    b._ack_waiters.pop(tag, None)
        if result == 'cancelled':
            raise CommandRejected('session_changed')
        if not got:
            b.diagnostics.command_failure('label_ack_timeout', app=56, group=request.group)
            b._guarded(lambda: self._result(request, 'ack_timeout'), expire=False)
            lease = getattr(b._command_local, 'lease', None)
            if lease is not None:
                lease.invalidate()  # ambiguous ACK: never reuse tags on this socket
            return False
        outcome = {'.': 'ack_success', '#': 'retries_exhausted', '$': 'corruption',
                   '%': 'clock_loss', '!': 'bang'}.get(result, 'ack_failure')
        def complete():
            with self.lock:
                if epoch != self.epoch:
                    raise CommandRejected('session_changed')
                if result == '.':
                    self.cache[key] = (request.text, self.clock())
            self._result(request, outcome)
        b._guarded(complete, expire=False)
        if result != '.':
            b.diagnostics.command_failure('label_' + outcome, app=56, group=request.group)
        return result == '.'
