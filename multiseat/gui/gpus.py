"""Graphics panel: pick each seat's GPU and whether seats may share one."""
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import QCheckBox, QComboBox, QDockWidget, QFormLayout, QLabel, QWidget

from .. import gpu


def attach(window):
    dock = QDockWidget("Graphics", window)
    body = QWidget()
    form = QFormLayout(body)
    share = QCheckBox("Multiple seats on one GPU")
    share.setToolTip("Seats on the same GPU are leased from it. Sharing your own GPU replaces your desktop.")
    note = QLabel()
    note.setWordWrap(True)
    form.addRow(share)
    holder = QWidget()
    rows = QFormLayout(holder)
    form.addRow(holder)
    form.addRow(note)
    dock.setWidget(body)
    window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
    seen = [None]

    def toggle(on):
        window.layout.share_gpu = on
        window._touch()
        refresh(force=True)

    def choose(seat_id, box):
        problem = gpu.give_gpu(window.layout, seat_id, box.currentData())
        if not problem:
            window._touch()
        refresh(force=True)
        note.setText(problem)

    def refresh(force=False):
        layout, cards = window.layout, window.host.cards
        key = (gpu.sharing(layout, cards), [c.node for c in cards],
               [(s.id, s.name, gpu.seat_card(layout, cards, s.id)) for s in layout.seats])
        if key == seen[0] and not force:
            return
        seen[0] = key
        share.blockSignals(True)
        share.setChecked(key[0])
        share.blockSignals(False)
        while rows.rowCount():
            rows.removeRow(0)
        for seat_id, name, current in key[2]:
            box = QComboBox()
            for card in cards:
                box.addItem(f"{card.node} ({card.driver}, {len(card.connected)} screens)", card.node)
            box.setCurrentIndex(box.findData(current))
            box.setEnabled(seat_id != "seat0")  # follows your desktop's monitors
            box.activated.connect(lambda _=0, s=seat_id, b=box: choose(s, b))
            rows.addRow(name, box)

    share.toggled.connect(toggle)
    timer = QTimer(window)
    timer.timeout.connect(refresh)
    timer.start(1000)
    refresh()
