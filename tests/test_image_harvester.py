"""GPU-Queue ist Pflicht fuer Bildproduktion."""
from __future__ import annotations

from pathlib import Path

import image_harvester as IH


def test_render_queued_faellt_ohne_queue_nicht_auf_direkt_zurueck(
    monkeypatch, tmp_path: Path
):
    monkeypatch.setenv("WB_RENDER_CLOUD", "1")
    monkeypatch.delenv("WB_RENDER_QUEUE", raising=False)
    called = {"cloud": False}

    def fake_render_cloud(*_args, **_kwargs):
        called["cloud"] = True
        return True

    monkeypatch.setattr(IH, "render_cloud", fake_render_cloud)
    ok = IH.render_queued("house", tmp_path / "x.png", 384, 4, 1)
    assert ok is False
    assert called["cloud"] is False


def test_render_queued_faellt_bei_submit_fehler_nicht_auf_cloud_zurueck(
    monkeypatch, tmp_path: Path
):
    monkeypatch.setenv("WB_RENDER_CLOUD", "1")
    monkeypatch.setenv("WB_RENDER_QUEUE", "1")
    called = {"cloud": False}

    def fake_render_cloud(*_args, **_kwargs):
        called["cloud"] = True
        return True

    monkeypatch.setattr(IH, "_gpuq_submit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(IH, "render_cloud", fake_render_cloud)
    ok = IH.render_queued("house", tmp_path / "x.png", 384, 4, 1)
    assert ok is False
    assert called["cloud"] is False
