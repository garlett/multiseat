"""Which GPU each seat uses, and the settings that follow from that."""


def monitors(layout, seat_id):
    return [d for d in layout.devices_for(seat_id) if d.category == "monitor" and d.connected]


def seat_card(layout, cards, seat_id):
    """A seat's GPU is whatever its monitors are plugged into."""
    for device in monitors(layout, seat_id):
        if device.attrs.get("card"):
            return device.attrs["card"]
    if len(cards) == 1:
        return cards[0].node
    if seat_id == "seat0" and cards:
        return max(cards, key=lambda c: (c.boot_vga, len(c.connected))).node
    return ""


def sharing(layout, cards):
    return len(cards) == 1 if layout.share_gpu is None else layout.share_gpu


def configure(layout, cards):
    """Lease only the GPUs that host several seats; leave the rest one seat per GPU."""
    if not cards or (layout.share_gpu is None and len(cards) > 1):
        return  # untouched until the user chooses
    seats = layout.enabled_seats()
    where = {s.id: seat_card(layout, cards, s.id) for s in seats}
    used = list(where.values())
    for seat in seats:
        card = where[seat.id]
        shared = sharing(layout, cards) and bool(card) and used.count(card) > 1
        seat.display_mode = "lease" if shared else "per_card"
        if seat.id == "seat0":
            seat.managed = shared  # the normal desktop survives unless its GPU is shared
    layout.mode = "per_card"


def give_gpu(layout, seat_id, card):
    """Move a seat to a GPU by swapping monitors. Returns a problem, or ""."""
    if any(d.attrs.get("card") == card for d in monitors(layout, seat_id)):
        spare = None
    else:
        main = monitors(layout, "seat0")
        spare = next((d for d in main if d.attrs.get("card") == card), None)
        if spare is None or len(main) < 2:
            return f"No spare monitor on {card}. Plug one in or take one off another seat."
    for device in monitors(layout, seat_id):
        if device.attrs.get("card") != card:
            device.seat_id = "seat0"
    if spare is not None:
        spare.seat_id = seat_id
    return ""
