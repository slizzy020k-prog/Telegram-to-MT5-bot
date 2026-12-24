"""Window tests in Simulation mode. Skipped where Tk or a display is unavailable."""

from __future__ import annotations

import time

import pytest

tkinter = pytest.importorskip("tkinter")
pytest.importorskip("customtkinter")

from dashboard.app import PAGES, DashboardApp  # noqa: E402
from dashboard.controller import CopierController  # noqa: E402
from dashboard.settings_store import SettingsStore  # noqa: E402


@pytest.fixture
def app(tmp_path):
    controller = CopierController(SettingsStore(tmp_path), simulation=True, refresh_seconds=0.05)
    asked = []
    try:
        window = DashboardApp(controller, confirm=lambda title, body: asked.append(title) or True, poll_ms=50)
    except tkinter.TclError as exc:
        controller.shutdown()
        pytest.skip(f"no display: {exc}")
    window.asked = asked
    yield window
    try:
        window.close()
        pump(window, 0.3)
    except tkinter.TclError:
        pass


def pump(window, seconds=0.4):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        window.update()
        time.sleep(0.02)


def settle(window):
    assert window.controller.wait_idle()
    pump(window)


def test_opens_stopped_and_navigates_every_page(app):
    pump(app)
    assert app.controller.get_dashboard_snapshot().engine == "ENGINE STOPPED"
    for page in PAGES:
        app.show_page(page)
        pump(app, 0.05)
        assert app.current_page == page


def test_simulate_pause_stop_and_log_display(app):
    app.simulate_button.invoke()
    settle(app)
    assert app.kpi["signals"][0].cget("text") == "1"
    assert "SIMULATION" in app.detail.cget("text")
    assert "SIMULATION" in app.console.text.get("1.0", "end")
    app.pause_button.invoke()
    settle(app)
    assert app.pause_button.cget("text") == "RESUME PARSING"
    app.stop_button.invoke()
    settle(app)
    assert "ENGINE STOPPED" in app.status_button.cget("text")


def test_channel_switch_and_log_filter_and_clear(app):
    pump(app)
    app.show_page("Channels & Groups")
    pump(app, 0.2)
    app.channel_switches["SIM-1"].invoke()
    settle(app)
    assert app.controller.get_dashboard_snapshot().channels[0].enabled is False
    app.log_view.search.set("no-such-text")
    pump(app, 0.1)
    assert app.log_view.text.get("1.0", "end").strip() == ""
    app.log_view.search.set("")
    pump(app, 0.1)
    assert "SIM-1" in app.log_view.text.get("1.0", "end")
    app.log_view.clear()
    assert app.log_view.text.get("1.0", "end").strip() == ""


def test_save_asks_for_confirmation(app):
    app.save(app.risk_vars)
    assert "Save settings" in app.asked


def test_market_watch_timeframes_and_instruments(app):
    pump(app)
    app.show_page("Market Watch")
    app.timeframe_buttons["H4"].invoke()
    app.instrument_buttons["DJ30"].invoke()
    assert app.controller.market.wait_idle()
    pump(app)
    snap = app.controller.get_market_snapshot()
    assert (snap.chart_key, snap.timeframe) == ("DJ30", "H4") and snap.candles
    app.chart_mode_button.invoke()
    app.zoom_in_button.invoke()
    app.chart.pan(20)
    assert app.chart.mode == "line" and app.chart.bars < 80 and app.chart.shift == 20
    app.latest_button.invoke()
    assert app.chart.shift == 0


def test_layout_fits_small_and_large_windows(app):
    for size in ((1000, 620), (1280, 800)):
        app._size = (int(size[0] * app.k), int(size[1] * app.k))
        for page in PAGES:
            app.current_page = ""
            app.show_page(page)
            x0, y0, x1, y1 = app.canvas.bbox("all")
            assert x1 <= size[0] * app.k + 30 and y1 <= size[1] * app.k + 30, (page, size)


def test_setup_screen_and_chart_controls(app, monkeypatch):
    shown = []
    monkeypatch.setattr("dashboard.app.messagebox.showerror", lambda title, text, **_: shown.append(text))
    app.show_page("Connection & Setup")
    pump(app, 0.3)
    assert [i.title for i in app.config_issues() if "API ID" in i.title]
    app.connect_telegram()  # Simulation: nothing is contacted
    settle(app)
    assert not app.controller.telegram.busy and "Simulation" in shown[0]
    app.show_page("Market Watch")
    pump(app, 0.3)
    app.full_button.invoke()
    pump(app, 0.2)
    assert app.fullscreen and app._chart_panel[2] > app.W - 20
    app.chart.scale(1)
    assert not app.chart.auto
    app.reset_button.invoke()
    assert app.chart.auto and app.chart.bars == 80
    app.show_page("Dashboard")
    assert not app.fullscreen


def test_lot_boxes_stay_in_step_with_the_saved_value(app):
    saved = [v.get() for v in app.lot_vars]
    app.lot_vars[1].set("0.05")
    assert app.risk_vars["BASE_LAYER_LOTS"].get() == f"[{saved[0]}, 0.05, {saved[2]}, {saved[3]}]"
    app.reload(app.risk_vars)
    assert [v.get() for v in app.lot_vars] == saved
