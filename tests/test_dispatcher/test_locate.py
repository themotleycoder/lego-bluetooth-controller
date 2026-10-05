"""Tests for locate-on-start: unlocalised trains creep until their first tag."""

import time

import pytest

from dispatcher.dispatcher import DispatcherBusyError
from dispatcher.mqtt_bridge import TagEvent
from dispatcher.track_model import LocateStatus, TrackModel
from tests.test_dispatcher.test_dispatcher import (
    TRN_A_HUB,
    TRN_B_HUB,
    build_dispatcher,
    build_settings,
)

ROUTE = ["B", "D", "E", "I", "K"]


def build_model(locate: bool = True) -> TrackModel:
    model = TrackModel()
    for i, sw in enumerate(["D", "E", "I", "K"], start=1):
        model.configure_switch_wiring(sw, hub_id=i, port_name="SWITCH_A")
    model.register_train("TRN-A", TRN_A_HUB, route=ROUTE, locate_on_start=locate)
    model.register_train("TRN-B", TRN_B_HUB, route=ROUTE, locate_on_start=locate)
    return model


class TestTrackModelLocalise:
    def test_trains_start_localised_by_default(self):
        assert build_model(locate=False).is_localised("TRN-A")

    def test_locate_on_start_begins_unlocalised(self):
        assert not build_model().is_localised("TRN-A")

    def test_smart_drive_can_start_unlocalised(self):
        model = TrackModel()
        model.register_train("S", "AA", smart_drive=True, locate_on_start=True)
        assert not model.is_localised("S")

    def test_localise_places_train_at_far_switch_of_the_edge(self):
        model = build_model()
        edge = model.localise("TRN-A", 3, 1.0)  # D-E edge
        assert edge.id == "DE_S"
        assert model.train_position["TRN-A"] == "E"
        assert model.is_localised("TRN-A")
        assert not model.has_pending_edges("TRN-A")
        # Next chain continues from E along the route
        assert [e.id for e in model.next_block_chain_for_train("TRN-A")] == ["EI"]

    def test_localise_on_cycle_closing_edge_wraps(self):
        model = build_model()
        model.localise("TRN-A", 2, 1.0)  # K-B edge
        assert model.train_position["TRN-A"] == "B"
        assert [e.id for e in model.next_block_chain_for_train("TRN-A")] == ["BD"]

    def test_sensor_not_on_route_leaves_train_unlocalised(self):
        model = build_model()
        assert model.localise("TRN-A", 6, 1.0) is None  # A-H, not on route
        assert not model.is_localised("TRN-A")

    def test_reset_makes_train_unlocalised_again(self):
        model = build_model()
        model.localise("TRN-A", 3, 1.0)
        model.reset_train("TRN-A")
        assert not model.is_localised("TRN-A")

    def test_sensor_behind_train_detects_previous_route_edge(self):
        model = build_model()
        model.localise("TRN-A", 3, 1.0)  # on D-E; previous edge is B-D
        assert model.sensor_behind_train("TRN-A", 1)
        assert not model.sensor_behind_train("TRN-A", 10)


class TestDispatcherLocating:
    async def test_enabling_creeps_at_locate_power_without_claiming_blocks(self):
        settings = build_settings(dispatcher_locate_power=40)
        d, model, _, tc, _ = build_dispatcher(build_model(), settings)
        await d.set_self_drive("TRN-A", True)
        tc.handle_command.assert_awaited_with(TRN_A_HUB, 40)
        assert model.is_moving("TRN-A")
        assert d._block_manager._reserved_by == {}

    async def test_first_read_localises_claims_block_and_advances_at_cruise(self):
        settings = build_settings(
            dispatcher_locate_power=25, dispatcher_cruise_power=60
        )
        d, model, _, tc, _ = build_dispatcher(build_model(), settings)
        await d.set_self_drive("TRN-A", True)

        await d._handle_tag_event(TagEvent("TRN-A", "3", 1.0))

        assert model.is_localised("TRN-A")
        assert model.train_position["TRN-A"] == "E"
        assert d._locating_train is None
        assert d._block_manager._reserved_by["BLK_DE_S"] == "TRN-A"
        assert d._block_manager._reserved_by["BLK_EI"] == "TRN-A"
        tc.handle_command.assert_awaited_with(TRN_A_HUB, 60)

    async def test_sensor_off_route_stops_train_and_disables_self_drive(self):
        d, model, _, tc, _ = build_dispatcher(build_model())
        await d.set_self_drive("TRN-A", True)

        await d._handle_tag_event(TagEvent("TRN-A", "6", 1.0))

        assert not model.is_localised("TRN-A")
        assert not model.is_self_drive("TRN-A")
        assert not model.is_moving("TRN-A")
        assert d._locating_train is None
        tc.handle_command.assert_awaited_with(TRN_A_HUB, 0)

    async def test_located_on_block_held_by_another_train_emergency_stops(self):
        d, model, _, tc, _ = build_dispatcher(build_model())
        await d._block_manager.claim_available(
            "TRN-B", [model.edges["DE_S"]]
        )  # TRN-B already sits there
        await d.set_self_drive("TRN-A", True)

        await d._handle_tag_event(TagEvent("TRN-A", "3", 1.0))

        assert d._emergency
        assert not model.is_moving("TRN-A")

    async def test_locating_pauses_a_moving_train_and_keeps_its_blocks(self):
        d, model, _, tc, _ = build_dispatcher(build_model())
        await d.set_self_drive("TRN-A", True)
        await d._handle_tag_event(TagEvent("TRN-A", "3", 1.0))  # A on DE_S, moving
        assert model.is_moving("TRN-A")
        held = {b for b, t in d._block_manager._reserved_by.items() if t == "TRN-A"}
        assert held

        await d.set_self_drive("TRN-B", True)  # B must locate

        assert not model.is_moving("TRN-A")  # paused
        assert model.is_self_drive("TRN-A")  # not disabled
        assert {
            b for b, t in d._block_manager._reserved_by.items() if t == "TRN-A"
        } == held
        assert d._locating_train == "TRN-B"

    async def test_paused_train_resumes_when_the_locate_finishes(self):
        d, model, _, tc, _ = build_dispatcher(
            build_model(), build_settings(dispatcher_cruise_power=60)
        )
        await d.set_self_drive("TRN-A", True)
        await d._handle_tag_event(TagEvent("TRN-A", "3", 1.0))
        await d.set_self_drive("TRN-B", True)
        tc.handle_command.reset_mock()

        # B located on BK: no switch shared with TRN-A, which holds DE_S and EI
        await d._handle_tag_event(TagEvent("TRN-B", "5", 2.0))

        assert model.is_localised("TRN-B")
        assert model.is_moving("TRN-A")
        assert (TRN_A_HUB, 60) in [c.args for c in tc.handle_command.await_args_list]

    async def test_disabling_the_locating_train_resumes_the_paused_one(self):
        d, model, *_ = build_dispatcher(build_model())
        await d.set_self_drive("TRN-A", True)
        await d._handle_tag_event(TagEvent("TRN-A", "3", 1.0))
        await d.set_self_drive("TRN-B", True)
        assert not model.is_moving("TRN-A")

        await d.set_self_drive("TRN-B", False)

        assert model.is_moving("TRN-A")

    async def test_turning_self_drive_off_while_a_grant_is_in_flight_does_not_resume(
        self,
    ):
        d, model, _, tc, sc = build_dispatcher(build_model())
        await d.set_self_drive("TRN-A", True)

        async def disable_during_switch_setting(*args, **kwargs):
            model.set_self_drive("TRN-A", False)
            return True

        sc.send_command_with_retry.side_effect = disable_during_switch_setting
        tc.handle_command.reset_mock()

        await d._handle_tag_event(TagEvent("TRN-A", "3", 1.0))

        powers = [c.args[1] for c in tc.handle_command.await_args_list]
        assert 0 in powers and powers[-1] == 0  # stopped, not resumed
        assert not model.is_moving("TRN-A")
        # the chain being granted (EI) was given back
        assert d._block_manager._reserved_by.get("BLK_EI") != "TRN-A"

    async def test_other_train_cannot_start_while_one_is_locating(self):
        d, model, *_ = build_dispatcher(build_model())
        await d.set_self_drive("TRN-A", True)
        with pytest.raises(DispatcherBusyError):
            await d.set_self_drive("TRN-B", True)

    async def test_locate_timeout_stops_the_train(self):
        settings = build_settings(dispatcher_locate_timeout=0.05)
        d, model, _, tc, _ = build_dispatcher(build_model(), settings)
        await d.set_self_drive("TRN-A", True)
        d.running = True
        import asyncio

        task = asyncio.create_task(d._watchdog_loop())
        await asyncio.sleep(0.2)
        d.running = False
        task.cancel()

        assert d._locating_train is None
        assert not model.is_moving("TRN-A")
        assert not d._emergency
        assert not model.is_self_drive("TRN-A")

    async def test_locating_train_is_not_hit_by_tag_watchdog(self):
        settings = build_settings(dispatcher_locate_timeout=60)
        d, model, *_ = build_dispatcher(build_model(), settings)
        await d.set_self_drive("TRN-A", True)
        model.mark_tag_seen("TRN-A", time.time() - 1000)  # stale tag time
        import asyncio

        d.running = True
        task = asyncio.create_task(d._watchdog_loop())
        await asyncio.sleep(0.1)
        d.running = False
        task.cancel()

        assert not d._emergency
        assert model.is_moving("TRN-A")

    async def test_disabling_self_drive_cancels_locating(self):
        d, model, *_ = build_dispatcher(build_model())
        await d.set_self_drive("TRN-A", True)
        await d.set_self_drive("TRN-A", False)
        assert d._locating_train is None
        assert not model.is_moving("TRN-A")

    async def test_reset_clears_locating_and_localisation(self):
        d, model, *_ = build_dispatcher(build_model())
        await d.set_self_drive("TRN-A", True)
        await d._handle_tag_event(TagEvent("TRN-A", "3", 1.0))
        await d.reset()
        assert not model.is_localised("TRN-A")

    async def test_facing_backwards_is_reported_distinctly(self, caplog):
        d, model, *_ = build_dispatcher(build_model())
        await d.set_self_drive("TRN-A", True)
        await d._handle_tag_event(TagEvent("TRN-A", "3", 1.0))  # located on D-E
        with caplog.at_level("CRITICAL"):
            await d._handle_tag_event(TagEvent("TRN-A", "1", 2.0))  # B-D: behind it
        assert d._emergency
        assert "facing backwards" in caplog.text


def build_smart_model() -> TrackModel:
    model = TrackModel()
    for i, sw in enumerate(["D", "E", "F", "G", "H", "I", "K"], start=1):
        model.configure_switch_wiring(sw, hub_id=i, port_name="SWITCH_A")
    model.register_train("S", TRN_A_HUB, smart_drive=True, locate_on_start=True)
    return model


class TestSmartDriveLocalise:
    def test_first_read_is_ambiguous(self):
        model = build_smart_model()
        status, edge = model.locate_read("S", 3, 1.0)
        assert status is LocateStatus.NEED_MORE_READS and edge is None
        assert not model.is_localised("S")

    def test_two_adjacent_sensors_give_direction_forward(self):
        model = build_smart_model()
        model.locate_read("S", 3, 1.0)  # D-E
        status, edge = model.locate_read("S", 10, 2.0)  # E-I
        assert status is LocateStatus.LOCATED and edge.id == "EI"
        assert model.train_position["S"] == "I"
        assert model.is_localised("S")

    def test_two_adjacent_sensors_give_direction_backward(self):
        model = build_smart_model()
        model.locate_read("S", 10, 1.0)  # E-I
        status, edge = model.locate_read("S", 3, 2.0)  # then D-E: heading to D
        assert status is LocateStatus.LOCATED and edge.id == "DE_S"
        assert model.train_position["S"] == "D"

    def test_direction_across_sensorless_edges(self):
        model = build_smart_model()
        model.locate_read("S", 10, 1.0)  # E-I, heading to I
        status, edge = model.locate_read("S", 5, 2.0)  # I-K sensorless, then K-B
        assert status is LocateStatus.LOCATED and edge.id == "BK"
        assert model.train_position["S"] == "B"

    def test_tag_order_on_a_multi_tag_edge_gives_direction(self):
        model = build_smart_model()
        model.locate_read("S", 5, 1.0)  # BK is [2, 14, 5], B -> K
        status, edge = model.locate_read("S", 14, 2.0)  # 5 then 14: toward B
        assert status is LocateStatus.LOCATED and edge.id == "BK"
        assert model.train_position["S"] == "B"

    def test_repeated_read_of_same_tag_stays_ambiguous(self):
        model = build_smart_model()
        model.locate_read("S", 3, 1.0)
        status, _ = model.locate_read("S", 3, 2.0)
        assert status is LocateStatus.NEED_MORE_READS

    def test_inconsistent_read_restarts_the_search(self):
        model = build_smart_model()
        model.locate_read("S", 3, 1.0)
        status, _ = model.locate_read("S", 6, 2.0)  # nowhere near D-E
        assert status is LocateStatus.NEED_MORE_READS
        status, edge = model.locate_read("S", 12, 3.0)  # A-C after A-H: heading to C
        assert status is LocateStatus.LOCATED and edge.id == "AC"
        assert model.train_position["S"] == "C"

    def test_reset_makes_smart_train_unlocalised_again(self):
        model = build_smart_model()
        model.locate_read("S", 3, 1.0)
        model.locate_read("S", 10, 2.0)
        model.reset_train("S")
        assert not model.is_localised("S")
        status, _ = model.locate_read("S", 10, 3.0)
        assert status is LocateStatus.NEED_MORE_READS


class TestDispatcherSmartLocating:
    async def test_second_read_localises_and_train_continues_at_cruise(self):
        settings = build_settings(
            dispatcher_locate_power=25, dispatcher_cruise_power=60
        )
        d, model, _, tc, _ = build_dispatcher(build_smart_model(), settings)
        await d.set_self_drive("S", True)
        tc.handle_command.assert_awaited_with(TRN_A_HUB, 25)

        await d._handle_tag_event(TagEvent("S", "3", 1.0))
        assert d._locating_train == "S"  # still creeping, direction unknown
        tc.handle_command.assert_awaited_with(TRN_A_HUB, 25)

        await d._handle_tag_event(TagEvent("S", "10", 2.0))
        assert d._locating_train is None
        assert model.train_position["S"] == "I"
        assert d._block_manager._reserved_by["BLK_EI"] == "S"
        tc.handle_command.assert_awaited_with(TRN_A_HUB, 60)


class TestLocateHandoff:
    async def test_train_is_stopped_before_its_first_chain_is_resumed(self):
        settings = build_settings(
            dispatcher_locate_power=25, dispatcher_cruise_power=60
        )
        d, model, _, tc, _ = build_dispatcher(build_model(), settings)
        await d.set_self_drive("TRN-A", True)

        await d._handle_tag_event(TagEvent("TRN-A", "3", 1.0))

        powers = [c.args[1] for c in tc.handle_command.await_args_list]
        assert powers == [25, 0, 60]


class TestSmartDrivePresetNextChain:
    def test_preview_follows_the_pending_chain(self):
        model = build_smart_model()
        model.locate_read("S", 5, 1.0)  # BK, then 14: toward B
        model.locate_read("S", 14, 2.0)
        chain = model.next_block_chain_for_train("S")
        assert [e.id for e in chain] == ["BD"]
        model.grant_pending_chain("S", chain)

        preview = model.preview_next_chain_smart_drive("S")

        # Arriving at D on its straight port the train can only leave by the
        # trunk, so DE_S (sensor 3) -- not the DE_D crossover.
        assert [e.id for e in preview] == ["DE_S"]

    def test_preview_is_none_for_fixed_route_trains(self):
        assert build_model(locate=False).preview_next_chain_smart_drive("TRN-A") is None

    async def test_granting_a_chain_presets_the_next_chains_switches(self):
        d, model, _, _, sc = build_dispatcher(build_smart_model())
        await d.set_self_drive("S", True)
        await d._handle_tag_event(TagEvent("S", "5", 1.0))
        await d._handle_tag_event(TagEvent("S", "14", 2.0))  # localised, BD granted
        sc.send_command_with_retry.reset_mock()

        await d._preset_next_chain_switches("S")

        # DE_S needs E straight; D is left alone while the pending chain
        # still has to drive through it.
        sent = {
            (c.args[0], c.args[2]) for c in sc.send_command_with_retry.await_args_list
        }
        assert (2, 0) in sent  # E (hub 2 in the test wiring) -> straight
        assert all(hub != 1 for hub, _ in sent)


class TestSmartDriveMissedRead:
    async def _running(self):
        d, model, _, tc, sc = build_dispatcher(build_smart_model())
        await d.set_self_drive("S", True)
        await d._handle_tag_event(TagEvent("S", "8", 1.0))
        await d._handle_tag_event(TagEvent("S", "1", 2.0))  # located on BD at D
        await d._handle_tag_event(TagEvent("S", "3", 3.0))  # DE_S confirmed
        return d, model

    async def test_skipping_one_tag_on_the_predicted_chain_is_tolerated(self):
        d, model = await self._running()
        predicted = model.lookahead_chain("S")
        assert predicted and model.has_pending_edges("S")

        # The pending edge's tag (10) is never reported; the next one is
        await d._handle_tag_event(TagEvent("S", str(predicted[-1].sensors[0]), 4.0))

        assert not d._emergency
        assert not model.has_pending_edges("S") or model.is_moving("S")

    async def test_a_tag_off_the_predicted_chain_still_stops_everything(self):
        d, model = await self._running()
        assert "CF" not in {e.id for e in model.lookahead_chain("S")}
        await d._handle_tag_event(TagEvent("S", "11", 4.0))  # C-F: nowhere near
        assert d._emergency


class TestLookaheadDepth:
    def test_fixed_route_lookahead_steps_one_chain_at_a_time(self):
        model = build_model(locate=False)
        assert [e.id for e in model.lookahead_chain("TRN-A", 1)] == ["BD"]
        assert [e.id for e in model.lookahead_chain("TRN-A", 2)] == ["DE_S"]
        assert [e.id for e in model.lookahead_chain("TRN-A", 3)] == ["EI"]

    def test_smart_preview_two_ahead_continues_from_the_first(self):
        model = build_smart_model()
        model.locate_read("S", 5, 1.0)
        model.locate_read("S", 14, 2.0)  # at B heading to D
        first = model.preview_next_chain_smart_drive("S", 1)
        second = model.preview_next_chain_smart_drive("S", 2)
        assert first and second and first != second

    async def test_two_chains_ahead_are_preset_after_a_grant(self):
        d, model, _, _, sc = build_dispatcher(build_model(locate=False))
        await d.set_self_drive("TRN-A", True)  # grants BD (D straight)
        # BD needs D; the next chain (DE_S) needs E, which is pre-set ahead
        hubs = {c.args[0] for c in sc.send_command_with_retry.await_args_list}
        assert 2 in hubs  # E, for the next chain (D->E straight)


class TestNoWayOnward:
    async def test_locating_into_a_manual_switch_dead_end_holds_and_says_why(
        self, caplog
    ):
        d, model, _, tc, _ = build_dispatcher(build_smart_model())
        await d.set_self_drive("S", True)
        await d._handle_tag_event(TagEvent("S", "13", 1.0))  # F-G
        with caplog.at_level("WARNING"):
            await d._handle_tag_event(TagEvent("S", "11", 2.0))  # C-F, toward C

        assert model.train_position["S"] == "C"
        assert not model.is_moving("S")
        assert "no way onward" in caplog.text


class TestInvertedSwitch:
    async def test_inverted_switch_gets_the_opposite_command(self):
        model = build_smart_model()
        model.configure_switch_wiring(
            "G", hub_id=1, port_name="SWITCH_A", inverted=True
        )
        d, model, _, _, sc = build_dispatcher(model)
        bg = [model.edges["BG"]]  # needs G on diverge

        await d._block_manager.set_switches_for_chain(bg, sc)

        sent = {
            (c.args[0], c.args[1], c.args[2])
            for c in sc.send_command_with_retry.await_args_list
        }
        assert (1, "SWITCH_A", 0) in sent  # diverge -> sent as straight

    async def test_normal_switch_is_unchanged(self):
        d, model, _, _, sc = build_dispatcher(build_smart_model())
        await d._block_manager.set_switches_for_chain([model.edges["BG"]], sc)
        sent = {
            (c.args[1], c.args[2]) for c in sc.send_command_with_retry.await_args_list
        }
        assert ("SWITCH_A", 1) in sent  # G is hub 4 in this wiring; diverge stays 1


class TestWatchdogAfterResume:
    async def test_a_train_parked_for_a_while_is_not_flagged_when_resumed(self):
        d, model, *_ = build_dispatcher(build_model(locate=False))
        model.mark_tag_seen("TRN-A", time.time() - 60)  # last read a minute ago

        await d.set_self_drive("TRN-A", True)

        assert model.is_moving("TRN-A")
        assert model.seconds_since_last_tag("TRN-A") < 1.0
