import unittest
from types import SimpleNamespace as NS

from multiseat import gpu
from multiseat.model import Device, Layout, Seat

CARDS = [NS(node="card0", boot_vga=True, connected=("a", "b")),
         NS(node="card1", boot_vga=False, connected=("c",))]


def layout(share):
    value = Layout.new("x")
    value.share_gpu = share
    value.seats.append(Seat("seat1", "Two"))
    value.devices = [Device(n, "Monitor", n, attrs={"card": c})
                     for n, c in (("a", "card0"), ("b", "card0"), ("c", "card1"))]
    return value


class GpuTests(unittest.TestCase):
    def test_own_gpu_leaves_desktop_alone(self):
        value = layout(False)
        self.assertEqual(gpu.give_gpu(value, "seat1", "card1"), "")
        gpu.configure(value, CARDS)
        self.assertFalse(value.seat("seat0").managed)
        self.assertEqual(value.seat("seat1").display_mode, "per_card")

    def test_shared_gpu_leases_both_seats(self):
        value = layout(True)
        self.assertEqual(gpu.give_gpu(value, "seat1", "card0"), "")
        gpu.configure(value, CARDS)
        self.assertTrue(value.seat("seat0").managed)
        self.assertEqual([s.display_mode for s in value.seats], ["lease", "lease"])

    def test_choice_survives_saving(self):
        self.assertIs(Layout.from_dict(layout(True).to_dict()).share_gpu, True)
