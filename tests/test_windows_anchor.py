"""Windows pill placement above focused text fields and the bottom-centred fallback."""
from awake_voice.typer.windows.anchor import field_ok, place_above, place_fallback

WORK = (0, 0, 3440, 1400)


def test_above_composer_left_aligned_same_width():
    composer = (1338, 1278, 2073, 1373)
    x, y, w = place_above(composer, WORK)
    assert (x, w) == (1338, 735)
    assert y + 40 == 1278 - 14            # bottom edge 14 px above the composer top


def test_small_window_composer_at_bottom_covers_at_most_own_height():
    win = (2600, 900, 3200, 1400)         # small chat window, composer at its very bottom
    composer = (2612, 1330, 3188, 1392)
    x, y, w = place_above(composer, WORK)
    covered = composer[1] - y             # chat area above the composer that the pill (+gap) overlaps
    assert covered <= 40 + 14 and y >= win[1]
    assert 2612 <= x and x + w <= 3200 + 1


def test_narrow_field_gets_min_width_and_stays_on_screen():
    x, y, w = place_above((3300, 600, 3420, 630), WORK)
    assert w == 360 and x + w <= WORK[2] - 8


def test_field_at_top_goes_below_not_offscreen():
    x, y, w = place_above((100, 10, 900, 40), WORK)
    assert y == 40 + 14


def test_fallback_is_bottom_centre_of_window_never_top():
    x, y, w = place_fallback((1248, 46, 2951, 1493), WORK)
    assert abs((x + w // 2) - (1248 + 2951) // 2) <= 1
    assert y > 1000


def test_field_ok_rejects_whole_window_and_outside():
    win = (0, 0, 1000, 800)
    assert field_ok((10, 700, 990, 780), win, 50004) == (True, '')
    assert field_ok((0, 0, 1000, 800), win, 50030)[1] == 'whole_window'
    assert field_ok((1200, 10, 1500, 40), win, 50004)[1] == 'outside_window'
    assert field_ok((10, 10, 20, 12), win, 50004)[1] == 'empty_rect'
