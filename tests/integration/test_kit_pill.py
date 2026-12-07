from lab_control.app import load_stylesheet
from lab_control.ui.kit.layout import Card


def test_status_pill_fits_new_text_before_the_next_paint(qapp, qtbot):
    """A status that flips (已同步 ↔ 同步已暂停) must never paint clipped for a frame."""
    qapp.setStyleSheet(load_stylesheet())
    card = Card("设备参数")
    qtbot.addWidget(card)
    card.resize(300, 160)
    pill = card.add_status("已同步", "ok")
    card.show()
    qtbot.waitExposed(card)
    narrow = pill.width()
    pill.set("同步已暂停", "warn")
    # No event processing in between: the width is already right.
    assert pill.width() == pill.sizeHint().width() > narrow
    pill.set("已同步", "ok")
    assert pill.width() == pill.sizeHint().width() == narrow
