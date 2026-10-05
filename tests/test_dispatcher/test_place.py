"""Tests for placing a train on a known edge (no blind creeping)."""

import pytest

from dispatcher.dispatcher import DispatcherBusyError
from dispatcher.mqtt_bridge import TagEvent
from dispatcher.track_model import TrackModel
from tests.test_dispatcher.test_dispatcher import (
    TRN_A_HUB,
    TRN_B_HUB,
    build_dispatcher,
    build_settings,
)

ROUTE = ["B", "D", "E", "I", "K"]
WIRING = ["D", "E", "F", "G", "H", "I", "K"]


def build_model() -> TrackModel:
    """TRN-A on a fixed loop, TRN-B smart-drive, both starting unlocalised."""
    model = TrackModel()
    for i, sw in enumerate(WIRING, start=1):
        model.configure_switch_wiring(sw, hub_id=i, port_name="SWITCH_A")
    model.register_train("TRN-A", TRN_A_HUB, route=ROUTE, locate_on_start=True)
    model.register_train("TRN-B", TRN_B_HUB, smart_drive=True, locate_on_start=True)
    return model


class TestModelPlacement:
    def test_fixed_route_train_is_placed_facing_along_its_route(self):
        model = build_model()
        edge = model.place_train("TRN-A", "DE_S", "E", 1.0)

        assert edge.id == "DE_S"
        assert model.is_localised("TRN-A")
        assert model.train_position["TRN-A"] == "E"
        assert [e.id for e in model.next_block_chain_for_train("TRN-A")] == ["EI"]

    def test_fixed_route_train_cannot_face_against_its_route(self):
        model = build_model()
        with pytest.raises(ValueError, match="can't face"):
            model.place_train("TRN-A", "DE_S", "D", 1.0)
        assert not model.is_localised("TRN-A")

    def test_fixed_route_train_cannot_be_placed_off_its_route(self):
        model = build_model()
        with pytest.raises(ValueError, match="not on TRN-A's route"):
            model.place_train("TRN-A", "AH", "H", 1.0)

    def test_switch_must_be_an_end_of_the_edge(self):
        model = build_model()
        with pytest.raises(ValueError, match="not an end of edge"):
            model.place_train("TRN-A", "DE_S", "K", 1.0)

    def test_unknown_edge_and_train_are_rejected(self):
        model = build_model()
        with pytest.raises(ValueError, match="Unknown edge"):
            model.place_train("TRN-A", "XX", "E", 1.0)
        with pytest.raises(ValueError, match="Unknown train"):
            model.place_train("NOPE", "DE_S", "E", 1.0)

    def test_smart_drive_train_can_face_either_end(self):
        model = build_model()
        model.place_train("TRN-B", "BK", "B", 1.0)
        assert model.train_position["TRN-B"] == "B"
        assert [e.id for e in model.next_block_chain_for_train("TRN-B")] == ["BD"]

    def test_placement_clears_an_in_progress_locate(self):
        model = build_model()
        model.locate_read("TRN-B", 5, 1.0)  # one ambiguous read so far
        model.place_train("TRN-B", "BK", "B", 2.0)
        assert model._train_locate_hyps.get("TRN-B") is None
        assert model.is_localised("TRN-B")


class TestDispatcherPlacement:
    async def test_placing_claims_the_block_and_does_not_move_the_train(self):
        d, model, _, tc, _ = build_dispatcher(build_model())

        await d.place_train("TRN-A", "DE_S", "E")

        assert d._block_manager.holder_of("BLK_DE_S") == "TRN-A"
        assert not model.is_moving("TRN-A")
        tc.handle_command.assert_not_awaited()

    async def test_enabling_a_placed_train_advances_it_from_its_edge(self):
        d, model, _, tc, _ = build_dispatcher(
            build_model(), build_settings(dispatcher_cruise_power=60)
        )
        await d.place_train("TRN-A", "DE_S", "E")

        await d.set_self_drive("TRN-A", True)

        assert model.is_moving("TRN-A")
        assert (TRN_A_HUB, 60) in [c.args for c in tc.handle_command.await_args_list]
        assert d._block_manager.holder_of("BLK_EI") == "TRN-A"  # next chain granted
        # only its own edge is held, not everything around switch E
        assert d._block_manager.holder_of("BLK_DE_D") is None

    async def test_placing_on_a_block_another_train_holds_is_refused(self):
        d, model, *_ = build_dispatcher(build_model())
        await d.place_train("TRN-A", "DE_S", "E")

        with pytest.raises(DispatcherBusyError, match="held by TRN-A"):
            await d.place_train("TRN-B", "DE_S", "E")

        assert not model.is_localised("TRN-B")

    async def test_a_moving_train_cannot_be_placed(self):
        d, model, *_ = build_dispatcher(build_model())
        await d.place_train("TRN-A", "DE_S", "E")
        await d.set_self_drive("TRN-A", True)

        with pytest.raises(DispatcherBusyError, match="moving"):
            await d.place_train("TRN-A", "EI", "I")

    async def test_invalid_placement_raises_value_error_and_changes_nothing(self):
        d, model, *_ = build_dispatcher(build_model())
        with pytest.raises(ValueError):
            await d.place_train("TRN-A", "DE_S", "D")  # against its route
        assert d._block_manager.holder_of("BLK_DE_S") is None

    async def test_replacing_a_train_releases_its_old_blocks(self):
        d, model, *_ = build_dispatcher(build_model())
        await d.place_train("TRN-A", "DE_S", "E")

        await d.place_train("TRN-A", "EI", "I")

        assert d._block_manager.holder_of("BLK_DE_S") is None
        assert d._block_manager.holder_of("BLK_EI") == "TRN-A"

    async def test_two_placed_trains_share_the_loop_without_overlap(self):
        d, model, *_ = build_dispatcher(build_model())
        await d.place_train("TRN-A", "DE_S", "E")  # holds switches D and E
        await d.place_train("TRN-B", "BK", "B")

        await d.set_self_drive("TRN-A", True)
        await d.set_self_drive("TRN-B", True)  # no locate: nobody is paused

        assert d._locating_train is None
        assert not d._emergency
        assert model.is_moving("TRN-A")
        # BD passes through switch D, which TRN-A still holds: TRN-B waits
        assert not model.is_moving("TRN-B")
        assert d._block_manager.switch_holder("D") == "TRN-A"

    async def test_a_waiting_train_goes_once_the_other_releases_the_junction(self):
        d, model, *_ = build_dispatcher(build_model())
        await d.place_train("TRN-A", "DE_S", "E")
        await d.place_train("TRN-B", "BK", "B")
        await d.set_self_drive("TRN-A", True)
        await d.set_self_drive("TRN-B", True)
        assert not model.is_moving("TRN-B")

        await d.set_self_drive("TRN-A", False)  # A leaves the layout

        assert model.is_moving("TRN-B")

    async def test_placing_next_to_a_held_switch_is_refused(self):
        d, model, *_ = build_dispatcher(build_model())
        await d.place_train("TRN-A", "DE_S", "E")  # holds D and E

        with pytest.raises(DispatcherBusyError, match="held by TRN-A"):
            await d.place_train("TRN-B", "BD", "D")  # BD touches D

    async def test_placed_train_reads_tags_like_a_located_one(self):
        d, model, *_ = build_dispatcher(build_model())
        await d.place_train("TRN-A", "DE_S", "E")
        await d.set_self_drive("TRN-A", True)

        await d._handle_tag_event(TagEvent("TRN-A", "10", 1.0))  # EI confirmed

        assert not d._emergency
        assert model.train_position["TRN-A"] == "I"


class TestBindingPlan:
    async def test_granting_a_chain_records_the_pre_set_plan(self):
        d, model, *_ = build_dispatcher(build_model())
        await d.place_train("TRN-B", "BK", "B")

        await d.set_self_drive("TRN-B", True)  # grants BD, pre-sets what follows

        planned = d._planned_chain["TRN-B"]
        assert [e.id for e in planned] == [
            e.id for e in model.lookahead_chain("TRN-B", 1)
        ]

    async def test_a_planned_chain_overrides_a_fresh_choice(self):
        d, model, *_ = build_dispatcher(build_model())
        await d.place_train("TRN-B", "EI", "I")
        fresh = model.next_block_chain_for_train("TRN-B")
        plan = [model.edges["IK"], model.edges["BK"]]
        assert [e.id for e in fresh] != ["IK", "BK"]  # would otherwise differ
        d._planned_chain["TRN-B"] = plan
        await d.set_self_drive("TRN-B", True)

        assert d._block_manager.holder_of("BLK_IK") == "TRN-B"
        assert d._block_manager.holder_of("BLK_BK") == "TRN-B"
        assert d._block_manager.holder_of("BLK_FI") is None

    async def test_a_waiting_train_keeps_its_plan_when_a_block_is_busy(self):
        d, model, _, tc, _ = build_dispatcher(build_model())
        await d.place_train("TRN-A", "BK", "B")  # holds BK, switches B and K
        await d.place_train("TRN-B", "EI", "I")  # holds EI, switches E and I
        d._planned_chain["TRN-B"] = [model.edges["IK"], model.edges["BK"]]

        await d.set_self_drive("TRN-B", True)

        assert not model.is_moving("TRN-B")  # waits for BK / switch K
        assert [e.id for e in d._planned_chain["TRN-B"]] == [
            "IK",
            "BK",
        ]  # not re-decided

    async def test_an_illegal_plan_is_dropped_for_the_fresh_choice(self):
        d, model, *_ = build_dispatcher(build_model())
        await d.place_train("TRN-B", "EI", "I")
        d._planned_chain["TRN-B"] = [model.edges["DE_S"]]  # not from switch I

        await d.set_self_drive("TRN-B", True)

        assert (
            "TRN-B" not in d._planned_chain or d._planned_chain["TRN-B"][0].id != "DE_S"
        )
        assert model.is_moving("TRN-B")

    async def test_fixed_route_trains_ignore_plans(self):
        d, model, *_ = build_dispatcher(build_model())
        await d.place_train("TRN-A", "DE_S", "E")
        d._planned_chain["TRN-A"] = [model.edges["EI"], model.edges["IK"]]
        chain = [model.edges["EI"]]
        assert d._bound_chain("TRN-A", chain) is chain


class TestJunctionCrash:
    async def test_a_train_cannot_drive_through_a_switch_another_train_waits_at(self):
        """
        2026-10-05: TRN-B stopped at switch I (it had just read tag 10 on EI) and
        TRN-A, granted FI -> IK, drove through I into it.
        """
        model = build_model()
        model.register_train("TRN-C", "AA:AA", smart_drive=True, locate_on_start=True)
        d, model, *_ = build_dispatcher(model)
        await d.place_train("TRN-B", "EI", "I")  # nose at the junction
        await d.place_train("TRN-C", "FG", "F")  # next chain FI, IK ... through I

        await d.set_self_drive("TRN-C", True)

        assert not model.is_moving("TRN-C")
        assert d._block_manager.switch_holder("I") == "TRN-B"
