import time

import app
import basicswap_pusher as bp
import haveno_book as hb


def test_alert_means_halt():
    assert hb.alert_means_halt("PSA: Trading was halted immediately")
    assert hb.alert_means_halt("Trading suspended until the next release")
    assert hb.alert_means_halt("Trading is halted until it is re-enabled in the next release")
    assert hb.alert_means_halt("Trading halted. It will be re-enabled soon.")
    assert not hb.alert_means_halt("PSA:\nv1.15.0-reto has been released and can be downloaded from https://RetoSwap.com and GitHub release page.\n"
                                   "v1.15.0-reto is a mandatory update with many security fixes and re-enables trading after it was halted.\n"
                                   "The update has special instructions for some users please check full release notes.")
    assert not hb.alert_means_halt("New release available")
    assert not hb.alert_means_halt("")
    assert not hb.alert_means_halt(None)


def test_paused_sources_only_when_fresh_and_halted():
    app.HAVENO_NETWORK.update(at=time.time(), halted=True)
    assert app.paused_sources() == ["Haveno"]
    app.HAVENO_NETWORK.update(at=time.time() - 3600, halted=True)
    assert app.paused_sources() == []
    app.HAVENO_NETWORK.update(at=time.time(), halted=False)
    assert app.paused_sources() == []


def test_pusher_alert_never_raises_and_is_rate_limited(monkeypatch):
    sent = []
    monkeypatch.setattr(bp, "HAVENO_GRPC", "127.0.0.1:1")
    monkeypatch.setattr(bp, "HAVENO_API_PASSWORD", "x")
    monkeypatch.setattr(hb, "fetch_alert", lambda *a, **k: {"message": "Trading halted", "version": "", "is_update_info": False})
    monkeypatch.setattr(bp, "post_snapshot", lambda c, e, snap, label, detail: sent.append(snap) or True)
    bp.HAVENO_ALERT_STATE.update(at=None, last=None)
    bp.push_haveno_alert_once(None, "http://x")
    bp.push_haveno_alert_once(None, "http://x")  # inside the minute: skipped
    assert sent == [{"note": "network_status", "halted": True, "update_version": ""}]
    monkeypatch.setattr(hb, "fetch_alert", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    bp.HAVENO_ALERT_STATE.update(at=None)
    bp.push_haveno_alert_once(None, "http://x")  # must not raise
    assert len(sent) == 1
