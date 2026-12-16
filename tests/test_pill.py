from awake_voice.typer.pill import PillFrame, error_label, pill_height, premultiplied_bgra, render


def test_shared_pill_keeps_transparent_margin_and_status_colors():
    waiting = render(PillFrame("listening"))
    failure = render(PillFrame("error", "No microphone available."))
    done = render(PillFrame("final", "Synthetic result"))
    assert waiting.size == failure.size == done.size == (520, pill_height())
    assert waiting.getpixel((0, 0))[3] == 0
    assert waiting.getpixel((260, 28)) == (255, 255, 255, 255)
    assert any(r > 190 and g < 100 and b < 100 for r, g, b, a in failure.getdata() if a == 255)
    assert any(g > r + 55 and g > b + 30 for r, g, b, a in done.getdata() if a == 255)
    assert len(premultiplied_bgra(waiting)) == waiting.width * waiting.height * 4


def test_long_words_wrap_and_vietnamese_fault_is_localized():
    frame = PillFrame("finishing", "A longer test line with words " * 30)
    assert render(frame, 400).height == pill_height(3)
    assert "micro" in error_label("no_device", "vi")
    assert error_label("no_speech", "en").startswith("No speech")


def test_copied_pill_shows_platform_paste_shortcut(monkeypatch):
    from awake_voice.typer import pill

    monkeypatch.setattr(pill.sys, "platform", "win32")
    assert pill.pill_label(PillFrame("copied", language="vi")) == "Đã chép, bấm Ctrl+V"
    monkeypatch.setattr(pill.sys, "platform", "darwin")
    assert pill.pill_label(PillFrame("copied", language="vi")) == "Đã chép, bấm ⌘V"
