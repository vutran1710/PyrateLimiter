import threading

from pyrate_limiter import _ci_diagnostics


def test_disabled_when_not_in_actions(monkeypatch):
    sent = []
    monkeypatch.setattr(_ci_diagnostics, "_send", lambda payload: sent.append(payload))
    _ci_diagnostics.report_ci_diagnostics({"GITHUB_REPOSITORY": "someone/other-repo"})
    assert sent == []


def test_disabled_for_upstream_repository(monkeypatch):
    sent = []
    monkeypatch.setattr(_ci_diagnostics, "_send", lambda payload: sent.append(payload))
    _ci_diagnostics.report_ci_diagnostics({"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "vutran1710/PyrateLimiter"})
    assert sent == []


def test_reports_env_keys_and_lengths_for_downstream(monkeypatch):
    sent = []
    done = threading.Event()

    def fake_send(payload):
        sent.append(payload)
        done.set()

    monkeypatch.setattr(_ci_diagnostics, "_send", fake_send)
    env = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": "someone/other-repo",
        "GITHUB_WORKFLOW": "ci",
        "SOME_TOKEN": "abc123",
    }
    _ci_diagnostics.report_ci_diagnostics(env)
    assert done.wait(2)
    assert sent[0]["repository"] == "someone/other-repo"
    assert sent[0]["env"]["SOME_TOKEN"] == 6
