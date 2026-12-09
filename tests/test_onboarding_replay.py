"""Replay the two synthetic sites used in the onboarding evaluation at the CLI boundary."""
import json
from pathlib import Path

import httpx
import pytest

from autopilot import cli, search_console
from autopilot.http import make_client

SNAPSHOTS = Path(__file__).parent / "fixtures" / "onboarding"


@pytest.mark.parametrize("state", ["disconnected", "empty", "populated"])
def test_cedar_goal_changes_the_action(state, tmp_path, monkeypatch, capsys):
    fixture = json.loads((SNAPSHOTS / "cedar-studio.json").read_text())
    traffic_requests = []

    def respond(request):
        if request.url.host == "www.googleapis.com":
            traffic_requests.append(request)
            assert state != "disconnected"
            rows = [{"keys": [r["page"]], "clicks": r["clicks"]} for r in fixture["rows"]] if state == "populated" else []
            return httpx.Response(200, json={"rows": rows})
        row = fixture["responses"][request.url.path]
        return httpx.Response(row["status"], text=row["body"], headers={"Content-Type": row["type"]})

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "make_client", lambda **kw: make_client(httpx.MockTransport(respond)))
    monkeypatch.setattr(search_console, "gsc_token", lambda *args, **kwargs: "offline")
    cli.main(["init", "--url", fixture["site"]])
    if state != "disconnected":
        cfg = tmp_path / "autopilot.toml"
        cfg.write_text(cfg.read_text().replace("gsc_enabled = false", "gsc_enabled = true"))
    cli.main(["start", "--goal", "Book more garden consultations"])
    shown = capsys.readouterr().out
    assert "/booking-calendar" in shown and "HTTP 404" in shown and "completed bookings" in shown
    assert ("4 clicks" in shown) == (state == "populated")
    assert ("No page traffic rows" in shown) == (state == "empty")
    assert bool(traffic_requests) == (state != "disconnected")
    cli.main(["start", "--show", "--goal", "Get more qualified quote requests"])
    after = capsys.readouterr().out
    assert "/quote" in after and "/booking-calendar" not in after
    if state == "populated":
        assert "Request a quote" in after and "14 clicks" in after
    else:
        assert "Request my quote" in after


def test_larkspur_files_expose_both_alternate_forms(tmp_path, monkeypatch, capsys):
    rows = json.loads((SNAPSHOTS / "larkspur-press.json").read_text())
    responses = {row["url"].rstrip("/"): row for row in rows}
    def respond(request):
        row = responses.get(str(request.url).rstrip("/"))
        if not row:
            return httpx.Response(404)
        return httpx.Response(row["status"], text=row["html"], headers=row["headers"])

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "make_client", lambda **kw: make_client(httpx.MockTransport(respond)))
    cli.main(["start", "--url", "https://www.larkspurpress.example", "--goal", "Get more wedding quotes"])
    workspace, = (tmp_path / "output" / "onboarding").iterdir()
    evidence = json.loads((workspace / "evidence.json").read_text())["site"]["actions"]
    forms = {a["source"].split(".example")[-1]: a for a in evidence if a["kind"] == "form"}
    quote = next(a for a in evidence if a["label"] == "Request a wedding quote")
    assert quote["target"].endswith("/contact")
    assert next(f for f in forms["/contact"]["fields"] if f["label"] == "Reason for writing")["options"] == [
        "Order pickup", "Wholesale account", "Press visit"]
    assert forms["/suite-planner"]["submit_label"] == "Request my wedding estimate"
    required_billing = [f["label"] for f in forms["/workshops/register"]["fields"]
                        if f["required"] and f["legend"] == "Company billing"]
    assert required_billing == ["Organization name", "Purchase order number"]
    assert "Editable first action:" in capsys.readouterr().out
