import unittest

from multiseat.planner import Action, Plan, SeatPlan, filter_plan


class LiveApplyTests(unittest.TestCase):
    def test_unchanged_seat_keeps_running(self):
        seat = SeatPlan("seat1", "x", "a", "temporary_guest", "weston", "desktop", True, "card1",
                        [], {}, [], {}, [], "multiseat-seat1", "", signature="s")
        start = Action("u", "start_unit", "seat1", "", {"unit": "multiseat-seat1"})
        plan = Plan("per_card", {"seat1": seat}, [start])
        state = {"mode": "per_card", "seats": {"seat1": {"signature": "s"}},
                 "units": ["multiseat-seat1"]}
        self.assertEqual(filter_plan(plan, state).actions, [])
