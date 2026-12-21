"""What is counted, what is only assumed, and what is never credited to the model."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from fde_lab.observe.value import NOT_COMPUTED, Assumptions, allocate, usage

from .conftest import NOW

WINDOW = timedelta(days=14)
MINUTES = (Decimal(10), Decimal(30))


def report(world, **assumptions):
    return usage(world.store, world.telemetry, NOW, WINDOW, Assumptions(**assumptions))


class TestAllocate:
    def test_the_shares_add_up_to_the_cent(self):
        shares = allocate(Decimal("100.00"), {"a": 1, "b": 1, "c": 1})
        assert shares == {"a": Decimal("33.34"), "b": Decimal("33.33"), "c": Decimal("33.33")}
        for cents in range(0, 200):
            total = Decimal(cents) / 100
            assert sum(allocate(total, {"a": 409, "b": 373, "c": 418}).values()) == total

    def test_the_largest_remainder_gets_the_cent(self):
        assert allocate(Decimal("0.10"), {"a": 1, "b": 2}) == {
            "a": Decimal("0.03"),
            "b": Decimal("0.07"),
        }

    def test_nothing_to_share_by(self):
        assert set(allocate(Decimal("5"), {"a": 0, "b": 0}).values()) == {Decimal("0.00")}


class TestWhatTheModelIsCreditedWith:
    def test_only_an_approval_by_rule_after_a_used_answer(self, world):
        world.handled("north-model")
        world.submit("north-record", "NO_AUTH_NEEDED")
        world.call("north-record", model_called=False)
        world.handled("north-person", cost=20_000)
        world.decide("north-person", "approve")
        world.submit("north-unmeasured")
        world.submit("north-failed")
        world.call("north-failed", "timeout")
        tenant = report(world)["tenants"]["north"]
        assert tenant["requests"] == 5
        assert tenant["approved_because_the_model_read_the_note"] == 1
        assert tenant["finished_by_rule_without_the_model"] == 3
        assert tenant["for_a_person"] == 1

    def test_a_retry_costs_twice_and_saves_once(self, world):
        world.submit("north-1")
        world.call("north-1", "timeout", seconds=30.0)
        world.call("north-1", seconds=0.5)
        result = report(world, minutes_per_review=MINUTES)
        tenant = result["tenants"]["north"]
        assert (tenant["model_calls"], tenant["model_seconds"]) == (2, 30.5)
        assert tenant["approved_because_the_model_read_the_note"] == 1
        assert result["time_saved"]["hours"]["north"] == ["0.2", "0.5"]

    def test_what_is_outside_the_window_is_left_out(self, world):
        world.submit("north-1", ago=timedelta(days=15))
        world.call("north-1", ago=timedelta(days=15))
        tenant = report(world)["tenants"]["north"]
        assert (tenant["requests"], tenant["model_calls"]) == (0, 0)


class TestAssumptions:
    def test_without_them_no_hours_and_no_money(self, world):
        world.handled("north-1")
        result = report(world)
        assert (result["time_saved"], result["cost"]) == (NOT_COMPUTED, NOT_COMPUTED)

    def test_with_them_the_report_repeats_them(self, world):
        world.handled("north-1")
        result = report(world, minutes_per_review=MINUTES, host_cost_per_hour=Decimal("1.20"))
        assert result["time_saved"]["assumed_minutes_per_review"] == ["10", "30"]
        assert result["cost"]["assumed_host_cost_per_hour"] == "1.20"

    @pytest.mark.parametrize(
        "bad",
        [
            {"minutes_per_review": (Decimal(30), Decimal(10))},
            {"minutes_per_review": (Decimal(0), Decimal(10))},
            {"host_cost_per_hour": Decimal(0)},
            {"host_cost_per_hour": Decimal(-1)},
        ],
    )
    def test_nonsense_is_refused(self, bad):
        with pytest.raises(ValueError):
            Assumptions(**bad)


class TestCost:
    def test_the_idle_host_is_paid_for(self, world):
        for i in range(3):
            world.handled(f"north-{i}")
        world.handled("coast-1")
        cost = report(world, host_cost_per_hour=Decimal("1.00"))["cost"]
        assert cost["total"] == "336.00"  # 14 days of 24 hours
        assert cost["by_tenant"] == {"north": "252.00", "coast": "84.00", "central": "0.00"}
        assert cost["per_request"] == "84.0000"
        assert cost["host_busy_share"] == pytest.approx(2.0 / (14 * 86400), abs=1e-6)
        assert cost["busy_time_only"] == "0.0006"

    def test_no_requests_is_not_a_free_service(self, world):
        cost = report(world, host_cost_per_hour=Decimal("1.00"))["cost"]
        assert (cost["total"], cost["per_request"]) == ("336.00", NOT_COMPUTED)
        assert cost["by_tenant"] == NOT_COMPUTED


class TestTokens:
    def test_calls_without_a_count_are_reported_beside_the_sum(self, world):
        world.call("north-1", prompt_count=400, eval_count=30)
        world.call("north-2", eval_count=20)
        world.call("north-3", "timeout")
        tenant = report(world)["tenants"]["north"]
        assert tenant["prompt_tokens"] == {"counted": 400, "calls_not_measured": 2}
        assert tenant["output_tokens"] == {"counted": 50, "calls_not_measured": 1}

    def test_no_counts_at_all_is_none_and_not_zero(self, world):
        world.call("north-1")
        tenant = report(world)["tenants"]["north"]
        assert tenant["prompt_tokens"] == {"counted": None, "calls_not_measured": 1}
