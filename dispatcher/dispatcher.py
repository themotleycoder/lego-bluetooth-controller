"""
Main orchestrator for the RFID dispatcher.

Consumes RFID tag events from the MQTT bridge, updates the track model,
enforces block/switch locking via BlockManager, and drives trains through
the existing BLE-based TrainController/SwitchController. Manual REST
commands (POST /train) bypass the dispatcher entirely in this version --
operators are responsible for not issuing conflicting manual commands to
a train under dispatcher control.
"""

from __future__ import annotations

import asyncio
import time
from typing import Dict, List, Optional

from config import Settings
from controllers.switch_controller import SwitchController
from controllers.train_controller import TrainController
from dispatcher.block_manager import BlockManager
from dispatcher.mqtt_bridge import MqttBridge, TagEvent
from dispatcher.track_model import Edge, LocateStatus, TagEventResult, TrackModel
from utils.logging_config import get_logger

logger = get_logger(__name__)


class DispatcherBusyError(Exception):
    """A train can't start locating while another is locating or moving."""


class Dispatcher:
    """
    Event-driven orchestrator: on each tag read it updates the train's
    position, releases the chain of blocks it just cleared (advancing any
    queued trains), and either advances the reporting train onto its next
    block chain or stops it if that chain isn't free. A watchdog stops every
    train if one goes too long without an expected tag, and auto-clears once
    that train's tag reappears.
    """

    def __init__(
        self,
        track_model: TrackModel,
        block_manager: BlockManager,
        bridge: MqttBridge,
        train_controller: TrainController,
        switch_controller: SwitchController,
        settings: Settings,
    ) -> None:
        """Wire together the components; does not start anything yet."""
        self._track_model = track_model
        self._block_manager = block_manager
        self._bridge = bridge
        self._train_controller = train_controller
        self._switch_controller = switch_controller
        self._settings = settings

        self.running = False
        self._watchdog_task: Optional[asyncio.Task] = None
        self._consumer_task: Optional[asyncio.Task] = None
        self._emergency = False
        self._emergency_train_id: Optional[str] = None
        self._pending_chain: Dict[str, List[Edge]] = {}
        # Chain each train confirmed last time, still held because its tail may
        # not have cleared it yet -- see _edges_safe_to_release.
        self._awaiting_release: Dict[str, List[Edge]] = {}
        # The one unlocalised train currently creeping to find its position.
        self._locating_train: Optional[str] = None
        # Trains stopped (blocks and granted chain kept) only so another train
        # can locate; they resume when it finishes.
        self._paused_for_locate: List[str] = []
        # The chain a smart-drive train's next switches were pre-set for. It is
        # binding: the train's next request uses it rather than re-deciding,
        # because a different choice (blocks that were free at preview time
        # aren't any more) would leave the physical switches set for another
        # path. Cleared when the chain is granted.
        self._planned_chain: Dict[str, List[Edge]] = {}
        self._locate_started_at = 0.0

    @property
    def track_model(self) -> TrackModel:
        """Expose the track model read-only for callers outside the dispatcher
        (e.g. the REST layer resolving a hub_id to a train_id)."""
        return self._track_model

    async def run(self) -> None:
        """Start the MQTT bridge and process tag events until `stop()`."""
        await self._bridge.start()
        self.running = True
        self._watchdog_task = asyncio.create_task(self._watchdog_loop())
        self._consumer_task = asyncio.create_task(self._consume_events())

        logger.info("Dispatcher started")
        await self._consumer_task

    async def _consume_events(self) -> None:
        """Process tag events forever; cancelled directly by `stop()`."""
        async for event in self._bridge.events():
            await self._handle_tag_event(event)

    async def stop(self) -> None:
        """Stop watchdog monitoring, event consumption, and the MQTT bridge."""
        self.running = False
        for task in (self._consumer_task, self._watchdog_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        await self._bridge.stop()
        logger.info("Dispatcher stopped")

    async def _handle_tag_event(self, event: TagEvent) -> None:
        """
        Process a single RFID tag read, or a status-only ping, from a train.

        A status ping (e.g. "ready"/"reconnected") arrives with the same
        TagEvent shape but an empty tag_uid -- there's no sensor to resolve
        or position to update, but it may still carry a fresh battery_v, so
        that's recorded before bailing out on the missing tag.
        """
        if event.train_id not in self._track_model.trains:
            logger.warning(
                f"Ignoring tag event from unregistered train: {event.train_id}"
            )
            return

        if event.battery_v is not None:
            self._track_model.update_battery(event.train_id, event.battery_v)

        if not event.tag_uid:
            return

        sensor_id = self._track_model.sensor_id_for_uid(event.tag_uid)
        if sensor_id is None:
            logger.warning(
                f"Ignoring unknown RFID UID {event.tag_uid} from train {event.train_id}"
            )
            return

        if event.train_id == self._locating_train:
            await self._handle_locate_read(event.train_id, sensor_id)
            return

        was_emergency_train = event.train_id == self._emergency_train_id

        # The Pico's own clock isn't trusted: after a reboot it can be minutes
        # or years off until NTP syncs, which would trip the watchdog.
        received_at = time.time()
        result = self._track_model.record_tag_event(
            event.train_id, sensor_id, received_at
        )

        if (
            not result.matched
            and not result.duplicate
            and not self._emergency
            and self._track_model.is_self_drive(event.train_id)
            and self._track_model.is_moving(event.train_id)
            and self._track_model.has_pending_edges(event.train_id)
        ):
            # A moving train holding a granted chain just read a sensor that
            # isn't on it. If it is exactly the next sensor along the train's
            # route, it most likely missed one read (bad read timing) and is
            # where the route says it should be; anything else means it is
            # somewhere the dispatcher didn't send it, so block protection can
            # no longer be trusted and everything is stopped.
            recovered = await self._recover_missed_read(event, sensor_id, received_at)
            if recovered is None:
                hint = (
                    " -- on the previous route edge, is it facing backwards?"
                    if self._track_model.sensor_behind_train(event.train_id, sensor_id)
                    else ""
                )
                await self._emergency_stop_all(
                    event.train_id,
                    f"read unexpected sensor {sensor_id} (position lost{hint})",
                )
                return
            result = recovered

        if was_emergency_train and self._emergency and result.matched:
            logger.warning(
                f"Train {event.train_id} reappeared after emergency stop; "
                "clearing failsafe and resuming all trains"
            )
            self._emergency = False
            self._emergency_train_id = None
            await self._resume_all_after_emergency()

        if result.edges_completed:
            retry_trains = await self._block_manager.release(
                event.train_id,
                self._edges_safe_to_release(event.train_id, result.edges_completed),
            )
            for retry_train in retry_trains:
                retry_chain = self._track_model.next_block_chain_for_train(retry_train)
                await self._attempt_advance(retry_train, retry_chain)

        if self._emergency:
            return

        next_chain = self._track_model.next_block_chain_for_train(event.train_id)
        await self._attempt_advance(event.train_id, next_chain)

    def _edges_safe_to_release(
        self, train_id: str, completed: List[Edge]
    ) -> List[Edge]:
        """
        Edges that can be freed now that `completed` has just been confirmed.

        The RFID reader sits on the train's nose, so a confirmed read means the
        nose has reached the tag while the tail is still behind it, usually in
        the chain's last block. Freeing `completed` right away would let a
        waiting train drive into a block the tail is still in. Instead the
        previously confirmed chain is freed (the whole train has passed it by
        now) and `completed` is held until the next confirmation.
        """
        previous = self._awaiting_release.get(train_id, [])
        self._awaiting_release[train_id] = list(completed)
        return [edge for edge in previous if edge not in completed]

    async def _recover_missed_read(
        self, event: TagEvent, sensor_id: int, received_at: float
    ) -> Optional[TagEventResult]:
        """
        Accept a read of the sensor after the one the train missed, if safe.

        Returns the resulting TagEventResult, or None if `sensor_id` isn't the
        next sensor on the train's route or another train holds a block the
        train has effectively already entered (the caller then stops all).
        """
        train_id = event.train_id
        chain = self._track_model.lookahead_chain_for_sensor(train_id, sensor_id)
        if not chain:
            return None
        if not await self._block_manager.try_claim(train_id, chain):
            logger.critical(
                f"Train {train_id} skipped ahead to sensor {sensor_id} but "
                "another train holds a block on that stretch"
            )
            return None
        logger.warning(
            f"Train {train_id} read sensor {sensor_id} without confirming the "
            "sensor before it; treating the earlier read as missed"
        )
        # The chain after the recovered one is what the train's switches were
        # pre-set for two chains ahead; it becomes the binding plan.
        after = (
            self._track_model.lookahead_chain(train_id, 2)
            if self._track_model.is_smart_drive(train_id)
            else None
        )
        self._track_model.extend_pending_chain(train_id, chain)
        if after:
            self._planned_chain[train_id] = list(after)
        return self._track_model.record_tag_event(train_id, sensor_id, received_at)

    async def _attempt_advance(
        self, train_id: str, chain: Optional[List[Edge]]
    ) -> None:
        """Try to move `train_id` onto `chain`; stop it if that isn't possible."""
        if not self._track_model.is_self_drive(train_id):
            return
        # An unlocalised train has no position to advance from, and while one
        # is locating no other train may move.
        if not self._track_model.is_localised(train_id):
            return
        if self._locating_train not in (None, train_id):
            return
        chain = self._bound_chain(train_id, chain)
        if not chain:
            logger.warning(
                f"Train {train_id} has no way onward from "
                f"{self._track_model.train_position.get(train_id)}; holding it "
                "(a manual switch's branch can't be set -- reposition the train "
                "or hand-set the switch)"
            )
            if self._track_model.is_moving(train_id):
                await self._stop_train(train_id)
            return

        self._pending_chain[train_id] = chain
        logger.info(f"Train {train_id} requesting chain {[e.id for e in chain]}")

        granted = await self._block_manager.request_entry(train_id, chain)
        if not granted:
            await self._stop_train(train_id)
            return
        if not self._still_wanted(train_id):
            await self._abandon_grant(train_id, chain)
            return

        switches_ok = await self._block_manager.set_switches_for_chain(
            chain, self._switch_controller
        )
        if not switches_ok:
            # Unsafe to proceed with a partially-set switch: give back the
            # blocks we just reserved and hold the train.
            await self._block_manager.release(train_id, chain)
            await self._stop_train(train_id)
            return
        if not self._still_wanted(train_id):
            await self._abandon_grant(train_id, chain)
            return

        self._track_model.grant_pending_chain(train_id, chain)
        self._pending_chain.pop(train_id, None)
        self._planned_chain.pop(train_id, None)
        await self._resume_train(train_id)
        await self._preset_next_chain_switches(train_id)

    def _bound_chain(
        self, train_id: str, chain: Optional[List[Edge]]
    ) -> Optional[List[Edge]]:
        """
        The chain a smart-drive train must take: the one its switches were
        pre-set for, if that is still a legal move from where it is, else the
        freshly chosen `chain`.
        """
        if not self._track_model.is_smart_drive(train_id):
            return chain
        planned = self._planned_chain.get(train_id)
        if not planned:
            return chain
        if not self._track_model.chain_is_next_for(train_id, planned):
            self._planned_chain.pop(train_id, None)
            return chain
        if chain and [e.id for e in chain] != [e.id for e in planned]:
            logger.info(
                f"Train {train_id} keeps its pre-set plan {[e.id for e in planned]} "
                f"instead of {[e.id for e in chain]}"
            )
        return planned

    def _still_wanted(self, train_id: str) -> bool:
        """
        Whether `train_id` should still be moved on after an await.

        Granting a chain awaits the block manager and the switch hubs, which
        takes a second or more; self-drive may be turned off, or a locate may
        start, in that time.
        """
        return self._track_model.is_self_drive(train_id) and (
            self._locating_train in (None, train_id)
        )

    async def _abandon_grant(self, train_id: str, chain: List[Edge]) -> None:
        """Give back a chain that was granted but is no longer wanted."""
        await self._block_manager.release(train_id, chain)
        self._pending_chain.pop(train_id, None)
        await self._stop_train(train_id)

    async def _preset_next_chain_switches(self, train_id: str) -> None:
        """
        Set the switches for the next two chains after the one just granted,
        ahead of the tag reads that would normally trigger them.

        Switches are otherwise only set once a tag confirms the previous
        chain, so a single missed read would leave the next switch in
        whatever position it happened to be in -- and the nose is usually
        close to that switch when a tag is read, leaving no time to move it.
        Setting two chains ahead gives a missed read one chain of margin.
        Best effort: a failure only logs, since a chain is set again (and
        verified) when it is actually granted. Switches a granted chain or
        another train depends on, or an earlier previewed chain needs, are
        left alone.
        """
        exclude = self._track_model.switches_reserved_from(train_id)
        for ahead in (1, 2):
            chain = self._track_model.lookahead_chain(train_id, ahead)
            if not chain:
                return
            logger.info(
                f"Train {train_id} pre-setting switches for chain "
                f"{[e.id for e in chain]} ({ahead} ahead)"
            )
            if ahead == 1 and self._track_model.is_smart_drive(train_id):
                self._planned_chain[train_id] = list(chain)
            ok = await self._block_manager.set_switches_for_chain(
                chain, self._switch_controller, exclude=set(exclude)
            )
            if not ok:
                logger.warning(
                    f"Could not pre-set switches for {train_id}'s next chain; "
                    "they will be set when the chain is granted"
                )
            exclude |= {sw for sw, _ in self._track_model.route_switch_settings(chain)}

    async def set_self_drive(self, train_id: str, enabled: bool) -> bool:
        """
        Enable or disable automatic dispatcher control of a single train.

        Enabling immediately attempts to advance the train onto its next
        block chain, the same way a stalled train resumes after an
        emergency-stop auto-clears -- otherwise it would just sit stationary
        until a tag it can no longer reach. Disabling stops the train right
        away and releases every block it currently holds (it may hold blocks
        from several past chain-grants, not just the most recent one), so
        other self-driving trains waiting on those blocks can proceed.

        Returns False if train_id isn't a registered train. Raises
        DispatcherBusyError if the train is unlocalised and another train is
        moving, or another train is already locating.
        """
        if train_id not in self._track_model.trains:
            return False

        if enabled:
            self._check_can_enable(train_id)

        self._track_model.set_self_drive(train_id, enabled)

        if enabled and not self._track_model.is_localised(train_id):
            await self._pause_others_for_locate(train_id)
            await self._start_locating(train_id)
        elif enabled:
            if self._track_model.last_confirmed_edge(train_id) is not None:
                await self._claim_known_position(train_id)
            else:
                await self._claim_start_blocks(train_id)
            chain = self._track_model.next_block_chain_for_train(train_id)
            await self._attempt_advance(train_id, chain)
        else:
            was_locating = train_id == self._locating_train
            if was_locating:
                self._locating_train = None
            if train_id in self._paused_for_locate:
                self._paused_for_locate.remove(train_id)
            self._planned_chain.pop(train_id, None)
            await self._stop_train(train_id)
            self._awaiting_release.pop(train_id, None)
            retry_trains = await self._block_manager.release_all(train_id)
            for retry_train in retry_trains:
                retry_chain = self._track_model.next_block_chain_for_train(retry_train)
                await self._attempt_advance(retry_train, retry_chain)
            if was_locating:
                await self._resume_paused_trains()

        return True

    def _check_can_enable(self, train_id: str) -> None:
        """
        Raise DispatcherBusyError if another train is already locating.

        An unlocalised train's position is unknown, so block protection can't
        cover it while it creeps: only one train may locate at a time. Other
        moving trains are paused for the duration (see
        _pause_others_for_locate) rather than refused.
        """
        if self._locating_train not in (None, train_id):
            raise DispatcherBusyError(
                f"Train {self._locating_train} is locating; wait for it to "
                f"finish before enabling {train_id}"
            )

    async def _pause_others_for_locate(self, train_id: str) -> None:
        """
        Stop every other moving train, keeping its blocks and granted chain, so
        `train_id` can creep without anything else in motion. Unlike turning
        self-drive off this leaves them protected where they stand.
        """
        for other in self._track_model.trains:
            if other == train_id or not self._track_model.is_moving(other):
                continue
            logger.info(f"Pausing train {other} while {train_id} locates")
            await self._stop_train(other)
            if other not in self._paused_for_locate:
                self._paused_for_locate.append(other)

    async def _resume_paused_trains(self) -> None:
        """Set paused trains going again once the locate that paused them ends."""
        paused, self._paused_for_locate = self._paused_for_locate, []
        if self._emergency:
            return
        for train_id in paused:
            if not self._track_model.is_self_drive(train_id):
                continue
            if self._track_model.has_pending_edges(train_id):
                await self._resume_train(train_id)  # its chain is still granted
            else:
                await self._attempt_advance(
                    train_id, self._track_model.next_block_chain_for_train(train_id)
                )

    async def _start_locating(self, train_id: str) -> None:
        """Creep `train_id` along its route until its first tag read."""
        self._locating_train = train_id
        self._locate_started_at = time.time()
        logger.info(
            f"Train {train_id} is unlocalised; creeping at "
            f"{self._settings.dispatcher_locate_power}% until its first tag read"
        )
        await self._resume_train(train_id, self._settings.dispatcher_locate_power)

    async def _abort_locating(self, train_id: str, reason: str) -> None:
        """Stop a locating train, turn its self-drive off and say why."""
        logger.critical(f"Train {train_id} could not be located: {reason}")
        self._locating_train = None
        self._track_model.set_self_drive(train_id, False)
        await self._stop_train(train_id)
        await self._resume_paused_trains()

    async def _handle_locate_read(self, train_id: str, sensor_id: int) -> None:
        """
        First tag read of a locating train: fix its position, take over the
        block it is on, then hand it to normal block-protected running.
        """
        status, edge = self._track_model.locate_read(train_id, sensor_id, time.time())
        if status is LocateStatus.OFF_ROUTE:
            await self._abort_locating(
                train_id,
                f"sensor {sensor_id} is not on its route; move it onto the route",
            )
            return
        if status is LocateStatus.NEED_MORE_READS or edge is None:
            logger.info(
                f"Train {train_id} read sensor {sensor_id}; direction still "
                "ambiguous, creeping on to the next tag"
            )
            return

        self._locating_train = None
        # Hold the train while its first chain's switches are set and verified:
        # it is still creeping, and the nose is usually close to the next
        # switch, so otherwise it can reach the switch before it has moved.
        await self._stop_train(train_id)
        unavailable = await self._block_manager.claim_available(train_id, [edge])
        if unavailable:
            await self._emergency_stop_all(
                train_id, f"located on {edge.id} but another train holds its block"
            )
            return
        self._awaiting_release[train_id] = [edge]
        logger.info(
            f"Train {train_id} localised on edge {edge.id} (sensor {sensor_id}); "
            f"now at switch {self._track_model.train_position[train_id]}"
        )

        await self._attempt_advance(
            train_id, self._track_model.next_block_chain_for_train(train_id)
        )
        # Trains paused for this locate, and any held back by it, can go again.
        await self._resume_paused_trains()
        for other in list(self._track_model.trains):
            if other != train_id and not self._track_model.is_moving(other):
                chain = self._pending_chain.get(
                    other
                ) or self._track_model.next_block_chain_for_train(other)
                await self._attempt_advance(other, chain)

    async def reset(self) -> Dict[str, str]:
        """
        Stop every train and return the dispatcher to its just-started state.

        Clears the emergency latch, held blocks, pending chains and each
        train's position (back to its route's first switch), and turns
        self-drive off. Touches no BLE connection, so hubs stay connected --
        use it after repositioning trains by hand instead of restarting the
        service. Returns each train's resulting position.
        """
        for train_id in list(self._track_model.trains):
            await self._stop_train(train_id)
        self._emergency = False
        self._emergency_train_id = None
        self._pending_chain.clear()
        self._awaiting_release.clear()
        self._locating_train = None
        self._paused_for_locate.clear()
        self._planned_chain.clear()
        self._block_manager.reset()
        for train_id in list(self._track_model.trains):
            self._track_model.reset_train(train_id)
        logger.info("Dispatcher state reset")
        return dict(self._track_model.train_position)

    async def _claim_known_position(self, train_id: str) -> None:
        """
        Hold the block of the edge a placed or localised train is on.

        Unlike _claim_start_blocks this knows where the train is, so it claims
        just that edge instead of everything around a switch. The edge is held
        until the train confirms its next chain.
        """
        edge = self._track_model.last_confirmed_edge(train_id)
        if edge is None:
            return
        unavailable = await self._block_manager.claim_available(train_id, [edge])
        if unavailable:
            logger.warning(
                f"Train {train_id} is on {edge.id} but another train holds its "
                "block; check the placements"
            )
        else:
            self._awaiting_release[train_id] = [edge]

    async def place_train(
        self, train_id: str, edge_id: str, toward_switch: str
    ) -> Edge:
        """
        Tell the dispatcher where a train physically is: on `edge_id`, facing
        `toward_switch`. The train is localised there and its block claimed,
        with no creeping to find it -- the way to bring on a second train, since
        a train feeling its way around has no block protection and can run
        into one that is parked.

        Raises ValueError if the placement is impossible (unknown train/edge,
        switch not an end of the edge, against a fixed route's direction), and
        DispatcherBusyError if the train is moving or locating, or another
        train holds the edge's block. The train is not started; enable
        self-drive afterwards.
        """
        edge, _ = self._track_model.validate_placement(train_id, edge_id, toward_switch)
        if self._track_model.is_moving(train_id) or self._locating_train == train_id:
            raise DispatcherBusyError(
                f"Train {train_id} is moving or locating; stop it before placing it"
            )
        holder = self._block_manager.edge_conflict(train_id, edge)
        if holder is not None:
            raise DispatcherBusyError(
                f"{edge_id} (or a switch at its ends) is held by {holder}; it can't "
                f"also be where {train_id} is"
            )
        # Drop whatever the train held from before, then take its real edge.
        retry_trains = await self._block_manager.release_all(train_id)
        self._awaiting_release.pop(train_id, None)
        self._pending_chain.pop(train_id, None)
        self._track_model.place_train(train_id, edge_id, toward_switch, time.time())
        await self._block_manager.claim_available(train_id, [edge])
        self._awaiting_release[train_id] = [edge]
        for retry_train in retry_trains:
            retry_chain = self._track_model.next_block_chain_for_train(retry_train)
            await self._attempt_advance(retry_train, retry_chain)
        logger.info(
            f"Train {train_id} placed on {edge_id} facing {toward_switch}; now at "
            f"{self._track_model.train_position[train_id]}"
        )
        return edge

    async def _claim_start_blocks(self, train_id: str) -> None:
        """
        Hold every block touching the train's switch until its first chain
        confirms.

        Before its first tag read nothing says where on the track the train
        physically is, only that it is at or heading for its recorded switch.
        Without this, a neighbouring block would look free and could be
        granted to another train that then drives straight into it.
        """
        position = self._track_model.train_position.get(train_id)
        if position is None:
            return
        edges = self._track_model.edges_from(position)
        unavailable = await self._block_manager.claim_available(train_id, edges)
        if unavailable:
            logger.warning(
                f"Train {train_id} starts at switch {position} but another train "
                f"holds {[e.id for e in unavailable]}; check the start positions"
            )
        self._awaiting_release[train_id] = [e for e in edges if e not in unavailable]

    async def _stop_train(self, train_id: str) -> None:
        """Stop a train and mark it as intentionally stopped."""
        train = self._track_model.trains.get(train_id)
        if train is None:
            return
        self._track_model.mark_stopped(train_id, True)
        try:
            await self._train_controller.handle_command(train.hub_id, 0)
        except (ValueError, ConnectionError) as e:
            logger.warning(f"Could not stop train {train_id}: {e}")

    async def _resume_train(self, train_id: str, power: Optional[int] = None) -> None:
        """Resume a train at `power`, defaulting to the configured cruise power."""
        train = self._track_model.trains.get(train_id)
        if train is None:
            return
        self._track_model.mark_stopped(train_id, False)
        # The watchdog times from the last tag read, which is stale for a train
        # that was stopped on purpose (parked, or queued on a held block):
        # restart its clock on resume so it isn't flagged as overdue instantly.
        self._track_model.mark_tag_seen(train_id, time.time())
        try:
            await self._train_controller.handle_command(
                train.hub_id,
                self._settings.dispatcher_cruise_power if power is None else power,
            )
        except (ValueError, ConnectionError) as e:
            logger.warning(f"Could not resume train {train_id}: {e}")

    async def _resume_all_after_emergency(self) -> None:
        """Re-evaluate every train's next chain after an e-stop auto-clears."""
        for train_id in list(self._track_model.trains.keys()):
            chain = self._pending_chain.get(
                train_id
            ) or self._track_model.next_block_chain_for_train(train_id)
            await self._attempt_advance(train_id, chain)

    async def _watchdog_loop(self) -> None:
        """Periodically check for trains that have missed an expected tag."""
        while self.running:
            await asyncio.sleep(self._settings.dispatcher_watchdog_check_interval)
            if self._emergency:
                continue
            locating = self._locating_train
            if (
                locating is not None
                and time.time() - self._locate_started_at
                > self._settings.dispatcher_locate_timeout
            ):
                await self._abort_locating(
                    locating,
                    f"no tag read within {self._settings.dispatcher_locate_timeout}s",
                )
            for train_id in list(self._track_model.trains.keys()):
                if train_id == locating or not self._track_model.is_moving(train_id):
                    continue
                elapsed = self._track_model.seconds_since_last_tag(train_id)
                if elapsed > self._settings.dispatcher_watchdog_timeout:
                    await self._emergency_stop_all(train_id)
                    break

    async def _emergency_stop_all(
        self,
        stalled_train_id: str,
        reason: str = "missed its expected tag",
    ) -> None:
        """Stop every train; latches until the train next confirms a pending tag."""
        logger.critical(
            f"Emergency stop: train {stalled_train_id} {reason}. Stopping all trains."
        )
        self._emergency = True
        self._emergency_train_id = stalled_train_id
        for train_id in list(self._track_model.trains.keys()):
            await self._stop_train(train_id)
