"""Tests for dispatcher.block_manager."""

from unittest.mock import AsyncMock

from dispatcher.block_manager import BlockManager
from dispatcher.track_model import TrackModel


def build_model() -> TrackModel:
    """
    Real track topology with two trains registered:
      T1: D -> E -> I -> F -> G -> H  (starts at the DE_S block)
      T2: B -> D -> E -> I            (starts one hop from D, via BD)
    Both routes cross the shared DE_S block, giving a real bottleneck to
    contend over. Switch "F" (used by the CF edge) is wired for BLE.
    """
    model = TrackModel()
    model.configure_switch_wiring("F", hub_id=1, port_name="SWITCH_A")
    model.register_train("T1", hub_id=1, route=["D", "E", "I", "F", "G", "H"])
    model.register_train("T2", hub_id=2, route=["B", "D", "E", "I"])
    return model


class TestRequestEntry:
    async def test_grants_free_chain(self):
        model = build_model()
        bm = BlockManager(model)
        chain = [model.edges["DE_S"]]

        assert await bm.request_entry("T1", chain) is True
        assert model.is_block_free("BLK_DE_S") is False

    async def test_denies_occupied_block_and_queues(self):
        model = build_model()
        bm = BlockManager(model)
        chain = [model.edges["DE_S"]]

        await bm.request_entry("T1", chain)
        assert await bm.request_entry("T2", chain) is False

    async def test_same_train_re_requesting_held_chain_returns_true(self):
        model = build_model()
        bm = BlockManager(model)
        chain = [model.edges["DE_S"]]

        await bm.request_entry("T1", chain)
        assert await bm.request_entry("T1", chain) is True

    async def test_empty_chain_is_always_granted(self):
        model = build_model()
        bm = BlockManager(model)
        assert await bm.request_entry("T1", []) is True

    async def test_multi_edge_chain_is_all_or_nothing(self):
        model = build_model()
        bm = BlockManager(model)
        # T2 already holds DE_S; a chain that includes it must be denied whole.
        await bm.request_entry("T2", [model.edges["DE_S"]])

        chain = [model.edges["BD"], model.edges["DE_S"]]
        assert await bm.request_entry("T1", chain) is False
        # BD must not have been partially granted.
        assert model.is_block_free("BLK_BD") is True


class TestReset:
    async def test_reset_frees_blocks_and_clears_queues(self):
        model = build_model()
        bm = BlockManager(model)
        chain = model.next_block_chain_for_train("T1")
        await bm.request_entry("T1", chain)
        assert await bm.request_entry("T2", chain) is False

        bm.reset()

        assert all(model.is_block_free(e.block) for e in chain)
        assert await bm.request_entry("T2", chain) is True


class TestResolveContention:
    def test_closer_train_wins_farther_train_held(self):
        model = build_model()
        bm = BlockManager(model)
        edge = model.edges["DE_S"]  # from_switch == "D"

        # T1 starts at D (0 hops); T2 starts at B, one hop from D via BD.
        assert bm.resolve_contention("T1", "T2", edge) == "T2"

    def test_equal_hops_break_lexically(self):
        model = build_model()
        model.register_train("T3", hub_id=3, route=["D", "E", "I"])
        bm = BlockManager(model)
        edge = model.edges["DE_S"]  # both T1 and T3 start at D -> 0 hops each

        assert bm.resolve_contention("T1", "T3", edge) == "T3"

    def test_smart_drive_trains_use_find_route_based_hops(self):
        model = TrackModel()
        model.register_train("S1", hub_id=1, smart_drive=True, start_switch="D")
        model.register_train("S2", hub_id=2, smart_drive=True, start_switch="B")
        bm = BlockManager(model)
        edge = model.edges["DE_S"]  # from_switch == "D"

        # S1 is already at D (0 hops); S2 needs to reach D first (1 hop via BD).
        assert bm.resolve_contention("S1", "S2", edge) == "S2"


class TestReleaseAndRequeue:
    async def test_release_frees_the_blocks(self):
        model = build_model()
        bm = BlockManager(model)
        chain = [model.edges["DE_S"]]

        await bm.request_entry("T1", chain)
        await bm.release("T1", chain)

        assert model.is_block_free("BLK_DE_S") is True

    async def test_release_returns_the_only_queued_train(self):
        model = build_model()
        bm = BlockManager(model)
        chain = [model.edges["DE_S"]]

        await bm.request_entry("T1", chain)
        await bm.request_entry("T2", chain)

        assert await bm.release("T1", chain) == ["T2"]

    async def test_release_with_no_queue_returns_empty(self):
        model = build_model()
        bm = BlockManager(model)
        chain = [model.edges["DE_S"]]

        await bm.request_entry("T1", chain)
        assert await bm.release("T1", chain) == []

    async def test_release_picks_closer_train_among_multiple_queued(self):
        model = build_model()
        model.register_train("T3", hub_id=3, route=["K", "B", "D", "E"])  # 2 hops to D
        bm = BlockManager(model)
        chain = [model.edges["DE_S"]]  # from_switch == "D"

        await bm.request_entry("T1", chain)  # holder (irrelevant once holding)
        await bm.request_entry("T2", chain)  # queued, 1 hop from D -> closer
        await bm.request_entry("T3", chain)  # queued, 2 hops from D -> farther

        assert await bm.release("T1", chain) == ["T2"]

    async def test_release_multi_edge_chain_returns_all_retries(self):
        model = build_model()
        bm = BlockManager(model)
        chain = [model.edges["BD"], model.edges["DE_S"]]

        await bm.request_entry("T1", chain)
        await bm.request_entry("T2", [model.edges["DE_S"]])  # queued on DE_S only

        retries = await bm.release("T1", chain)
        assert retries == ["T2"]
        assert model.is_block_free("BLK_BD") is True
        assert model.is_block_free("BLK_DE_S") is True


class TestSetSwitchesForChain:
    async def test_all_switches_succeed(self):
        model = build_model()
        bm = BlockManager(model)
        chain = [model.edges["CF"]]  # requires switch F -> DIVERGE
        switch_controller = AsyncMock()
        switch_controller.send_command_with_retry = AsyncMock(return_value=True)

        result = await bm.set_switches_for_chain(chain, switch_controller)

        assert result is True
        switch_controller.send_command_with_retry.assert_awaited_once_with(
            1, "SWITCH_A", 1
        )

    async def test_switch_failure_denies_chain(self):
        model = build_model()
        bm = BlockManager(model)
        chain = [model.edges["CF"]]
        switch_controller = AsyncMock()
        switch_controller.send_command_with_retry = AsyncMock(return_value=False)

        result = await bm.set_switches_for_chain(chain, switch_controller)

        assert result is False

    async def test_unwired_motorized_switch_denies_chain(self):
        model = TrackModel()  # switch "F" never wired
        model.register_train("T1", hub_id=1, route=["C", "F", "G"])
        bm = BlockManager(model)
        chain = [model.edges["CF"]]
        switch_controller = AsyncMock()

        result = await bm.set_switches_for_chain(chain, switch_controller)

        assert result is False
        switch_controller.send_command_with_retry.assert_not_awaited()

    async def test_manual_switches_are_not_actuated(self):
        model = build_model()
        bm = BlockManager(model)
        chain = [model.edges["AC"]]  # A and C are both manual switches
        switch_controller = AsyncMock()

        result = await bm.set_switches_for_chain(chain, switch_controller)

        assert result is True
        switch_controller.send_command_with_retry.assert_not_awaited()


class TestClaimAvailable:
    async def test_claims_free_blocks_and_reports_held_ones(self):
        model = TrackModel()
        manager = BlockManager(model)
        bd, de_s = model.edges["BD"], model.edges["DE_S"]
        assert await manager.request_entry("B", [de_s])

        far_edge = model.edges["IK"]  # touches neither of B's switches (D, E)

        unavailable = await manager.claim_available("A", [far_edge, de_s])

        assert unavailable == [de_s]
        assert model.blocks["BLK_IK"].occupied_by == "A"
        assert model.blocks["BLK_DE_S"].occupied_by == "B"

    async def test_an_edge_touching_a_held_switch_is_unavailable_too(self):
        model = TrackModel()
        manager = BlockManager(model)
        bd, de_s = model.edges["BD"], model.edges["DE_S"]
        assert await manager.request_entry("B", [de_s])  # B owns switches D and E

        unavailable = await manager.claim_available("A", [bd])  # BD touches D

        assert unavailable == [bd]
        assert model.blocks["BLK_BD"].occupied_by is None

    async def test_does_not_queue_on_a_held_block(self):
        model = TrackModel()
        manager = BlockManager(model)
        de_s = model.edges["DE_S"]
        assert await manager.request_entry("B", [de_s])

        await manager.claim_available("A", [de_s])

        assert await manager.release("B", [de_s]) == []


class TestSwitchLocks:
    async def test_a_chain_through_a_switch_another_train_holds_is_denied(self):
        model = TrackModel()
        manager = BlockManager(model)
        assert await manager.request_entry("A", [model.edges["DE_S"]])  # D, E

        assert not await manager.request_entry("B", [model.edges["BD"]])  # B, D

        assert manager.switch_holder("D") == "A"

    async def test_two_trains_on_edges_sharing_no_switch_are_both_granted(self):
        model = TrackModel()
        manager = BlockManager(model)
        assert await manager.request_entry("A", [model.edges["DE_S"]])
        assert await manager.request_entry("B", [model.edges["IK"]])

    async def test_an_approach_from_a_different_edge_is_denied(self):
        """The 2026-10-05 crash: A held EI (so switch I); B came in along FI."""
        model = TrackModel()
        manager = BlockManager(model)
        assert await manager.request_entry("A", [model.edges["EI"]])  # E, I

        assert not await manager.request_entry(
            "B", [model.edges["FI"], model.edges["IK"]]
        )

    async def test_releasing_the_blocks_frees_the_switch_and_wakes_the_waiter(self):
        model = TrackModel()
        manager = BlockManager(model)
        de_s, bd = model.edges["DE_S"], model.edges["BD"]
        await manager.request_entry("A", [de_s])
        assert not await manager.request_entry("B", [bd])

        retries = await manager.release("A", [de_s])

        assert manager.switch_holder("D") is None
        assert retries == ["B"]
        assert await manager.request_entry("B", [bd])

    async def test_a_switch_stays_held_while_the_train_holds_any_edge_touching_it(self):
        model = TrackModel()
        manager = BlockManager(model)
        bd, de_s = model.edges["BD"], model.edges["DE_S"]
        await manager.request_entry("A", [bd, de_s])

        await manager.release("A", [bd])  # BD gone, DE_S (touching D) still held

        assert manager.switch_holder("D") == "A"
        assert manager.switch_holder("B") is None  # only BD touched B

    async def test_a_train_may_pass_through_its_own_switches(self):
        model = TrackModel()
        manager = BlockManager(model)
        await manager.request_entry("A", [model.edges["BD"]])
        assert await manager.request_entry("A", [model.edges["DE_S"]])

    async def test_release_all_and_reset_free_every_switch(self):
        model = TrackModel()
        manager = BlockManager(model)
        await manager.request_entry("A", [model.edges["DE_S"]])
        await manager.release_all("A")
        assert manager.switch_holder("D") is None and manager.switch_holder("E") is None

        await manager.request_entry("B", [model.edges["EI"]])
        manager.reset()
        assert manager.switch_holder("I") is None

    async def test_edge_conflict_reports_the_holding_train(self):
        model = TrackModel()
        manager = BlockManager(model)
        await manager.request_entry("A", [model.edges["DE_S"]])
        assert manager.edge_conflict("B", model.edges["BD"]) == "A"  # via switch D
        assert manager.edge_conflict("A", model.edges["BD"]) is None
        assert manager.edge_conflict("B", model.edges["IK"]) is None
