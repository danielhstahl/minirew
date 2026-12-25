"""The plot payload: ``GET /api/sessions/{id}/plots/{job}`` and the array work behind it.

The console draws its own curves (``/ui``), and what it draws has to be *the measurement*,
not a resampling artefact of the API.  So the assertions here are about the two things that
could silently mislead someone looking for a broken speaker:

* **decimation keeps the extremes** - a one-bin notch, a one-sample IR spike and the first
  and last sample of the curve all survive shrinking to a display budget;
* **the IR arrives as a dB envelope** with its peak at 0 dB and a floor that is a number a
  browser can plot.

Plus the route itself: token-guarded, 404 for a job that never measured, 400 for a
smoothing that run did not record, and the QC row it ships alongside the arrays.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
from fastapi.testclient import TestClient

from conftest import bearer
from minirew.server.plots import PLOT_POINTS, decimate, ir_envelope
from minirew.session import Job, MeasurementStore

AUTH = bearer()


def measure(client: TestClient, **body: Any) -> dict[str, Any]:
    """Start a session on the fake world and wait for it to finish (no gate, short sweeps)."""
    response = client.post("/api/sessions", headers=AUTH, json=body)
    assert response.status_code == 202, response.text
    record = response.json()
    client.app.state.hub.wait(record["session_id"], timeout=90)  # type: ignore[attr-defined]
    return record


class TestDecimate:
    def test_a_short_curve_comes_back_untouched(self) -> None:
        x = np.linspace(20.0, 20000.0, 50)
        y = np.sin(x)
        out_x, out_y = decimate(x, y, 900)
        assert np.array_equal(out_x, x) and np.array_equal(out_y, y)

    def test_a_narrow_notch_survives(self) -> None:
        """The whole point: every-Nth decimation would step straight over this."""
        x = np.arange(20_000, dtype=float)
        y = np.zeros_like(x)
        y[12_345] = -40.0  # one bin down 40 dB: a room mode, or a driver with a rattling cone
        out_x, out_y = decimate(x, y, 200)
        assert out_y.min() == -40.0
        assert 12_345 in {int(v) for v in out_x}

    def test_peaks_survive_too_and_the_ends_are_exact(self) -> None:
        x = np.arange(5_000, dtype=float)
        y = np.sin(x / 50.0) * 6.0
        out_x, out_y = decimate(x, y, 100)
        assert math.isclose(out_y.max(), y.max(), rel_tol=1e-9)
        assert math.isclose(out_y.min(), y.min(), rel_tol=1e-9)
        assert out_x[0] == 0 and out_x[-1] == x[-1]

    def test_the_point_budget_is_not_exceeded(self) -> None:
        x = np.logspace(1, 4.4, 9_601)
        y = np.random.default_rng(0).normal(size=x.size)
        out_x, out_y = decimate(x, y, PLOT_POINTS)
        assert out_x.size <= PLOT_POINTS
        assert np.all(np.diff(out_x) > 0)
        assert out_x.size == out_y.size

    def test_an_empty_curve_is_empty_not_an_exception(self) -> None:
        out_x, out_y = decimate(np.zeros(0), np.zeros(0))
        assert out_x.size == 0 and out_y.size == 0


class TestIrEnvelope:
    def test_the_peak_is_the_zero_and_the_floor_is_plotable(self) -> None:
        h = np.zeros(4_800)
        h[1_000] = 1.0
        t_ms, db = ir_envelope(h, 48_000, 400)
        assert max(db) == 0.0
        assert db.min() >= -120.0
        assert db.size == t_ms.size
        # the 0 dB bin sits where the spike is (20.8 ms of a 100 ms window)
        assert abs(float(t_ms[int(np.argmax(db))]) - 20.8) < 0.5

    def test_time_is_in_ms_and_covers_the_window(self) -> None:
        h = np.random.default_rng(1).normal(size=9_600)
        t_ms, db = ir_envelope(h, 48_000, 300)
        assert t_ms[0] > 0 and abs(t_ms[-1] - 200.0) < 1.0
        assert np.all(np.diff(t_ms) > 0)

    def test_a_silence_and_a_short_input_do_not_crash(self) -> None:
        t_ms, db = ir_envelope(np.zeros(10), 48_000, 300)
        assert db.size == t_ms.size and max(db) >= -120.0
        assert ir_envelope(np.zeros(0), 48_000)[0].size == 0
        assert ir_envelope(np.zeros(10), 0)[0].size == 0


class TestPlotRoute:
    def test_a_measured_job_returns_both_curves_and_the_qc_row(self, client: TestClient) -> None:
        record = measure(client, channels=["L"], positions=["mlp"])
        response = client.get(f"/api/sessions/{record['session_id']}/plots/L@mlp", headers=AUTH)
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["job"] == "L@mlp"
        assert payload["channel"] == "L" and payload["position"] == "mlp"
        magnitude = payload["magnitude"]
        assert magnitude["points"] == len(magnitude["freqs"]) == len(magnitude["db"])
        assert magnitude["band_hz"][0] < magnitude["band_hz"][1]
        assert magnitude["points"] <= PLOT_POINTS
        ir = payload["ir"]
        assert ir["samples"] > 0 and ir["length_ms"] > 0
        assert max(ir["db"]) == 0.0 and len(ir["db"]) == len(ir["t_ms"])
        # the fake room is clean and loud, so the readout should agree
        assert payload["qc"]["verdict"] == "ok"
        assert payload["qc"]["peak_dbfs"] < -10.0
        assert payload["smoothing"] in payload["smoothis"]
        assert [row["path"] for row in payload["artifacts"]] == [
            "l-mlp/fr.csv",
            "l-mlp/fr_1-6.csv",
            "l-mlp/ir.npz",
            "l-mlp/meta.json",
        ]
        assert all(row["url"].startswith("/api/sessions/") for row in payload["artifacts"])

    def test_the_smoothing_can_be_asked_for_or_turned_off(self, client: TestClient) -> None:
        record = measure(client, channels=["L"], positions=["mlp"])
        url = f"/api/sessions/{record['session_id']}/plots/L@mlp"
        assert client.get(url + "?smoothing=1/6", headers=AUTH).json()["smoothing"] == "1/6"
        raw = client.get(url + "?smoothing=none", headers=AUTH).json()
        assert raw["smoothing"] is None
        assert raw["magnitude"]["points"] >= 1

    def test_a_smoothing_the_run_never_recorded_is_refused_with_the_ones_it_did(
        self, client: TestClient
    ) -> None:
        record = measure(client, channels=["L"], positions=["mlp"])
        response = client.get(
            f"/api/sessions/{record['session_id']}/plots/L@mlp?smoothing=1/24", headers=AUTH
        )
        assert response.status_code == 400
        assert "1/6" in response.json()["error"]["details"]["known"]

    def test_a_job_that_never_measured_is_a_404_that_explains_itself(
        self, client: TestClient
    ) -> None:
        record = measure(client, channels=["L"], positions=["mlp"])
        response = client.get(f"/api/sessions/{record['session_id']}/plots/R@mlp", headers=AUTH)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"

    def test_an_unknown_session_is_a_404(self, client: TestClient) -> None:
        response = client.get("/api/sessions/run-nope/plots/L@mlp", headers=AUTH)
        assert response.status_code == 404

    def test_the_route_is_token_guarded(self, client: TestClient) -> None:
        record = measure(client, channels=["L"], positions=["mlp"])
        anonymous = client.get(f"/api/sessions/{record['session_id']}/plots/L@mlp")
        assert anonymous.status_code == 401
        assert anonymous.json()["error"]["code"] == "unauthorized"

    def test_the_point_budget_can_be_traded_for_payload_size(self, client: TestClient) -> None:
        record = measure(client, channels=["L"], positions=["mlp"])
        small = client.get(
            f"/api/sessions/{record['session_id']}/plots/L@mlp?points=16", headers=AUTH
        ).json()
        assert small["magnitude"]["points"] <= 32 and small["ir"] is not None
        assert (
            client.get(
                f"/api/sessions/{record['session_id']}/plots/L@mlp?points=4", headers=AUTH
            ).status_code
            == 422
        )

    def test_the_payload_is_the_same_measurement_the_store_holds(
        self, client: TestClient, api_root: Any
    ) -> None:
        """The endpoint draws from the run directory, not from a parallel in-memory copy."""
        record = measure(client, channels=["L"], positions=["mlp"])
        store = MeasurementStore.open(api_root, record["session_id"])
        stored = store.load_measurement(Job("L", "mlp"))
        payload = client.get(
            f"/api/sessions/{record['session_id']}/plots/L@mlp?smoothing=none", headers=AUTH
        ).json()
        assert payload["magnitude"]["band_hz"][1] == float(stored.transfer.freqs[-1])
        assert payload["ir"]["samples"] == int(stored.ir.h.size)
        assert payload["qc"]["spl_db"] == round(stored.spl.spl_db, 2)
