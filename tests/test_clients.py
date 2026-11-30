#
# Licensed under the Apache License, Version 2.0 (the "License");
# You may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0
#
# Authors:
# - Wen Guan, <wen.guan@cern.ch>, 2026

import logging

import pytest
import requests

from globusiri.clients import http as http_mod
from globusiri.clients.http import TokenSource
from globusiri.clients.https import GlobusHttpsClient
from globusiri.clients.iri import IriClient
from globusiri.config import PathMap
from globusiri.errors import LoginRequired, RemoteError, RequestRejected

from .conftest import FakeResponse, FakeSession, write_access


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    from globusiri.clients import https as https_mod
    from globusiri.clients import iri as iri_mod

    for mod in (http_mod, iri_mod, https_mod):
        monkeypatch.setattr(mod.time, "sleep", lambda s: None)


def make_iri(tmp_path, responses, debug=False, api_version="v1"):
    write_access(tmp_path / "iri.yaml")
    client = IriClient("https://api.example", TokenSource(tmp_path / "iri.yaml", label="IRI", fix="fix"),
                       resource_id="rid", debug=debug, api_version=api_version)
    client.session = FakeSession(responses)
    return client


def test_iri_retries_5xx_then_succeeds(tmp_path):
    c = make_iri(tmp_path, [FakeResponse(503), requests.ConnectionError("x"), FakeResponse(200, {"id": "J1"})])
    assert c.launch_job({"a": 1})["id"] == "J1"
    assert len(c.session.calls) == 3
    method, url, kw = c.session.calls[-1]
    assert method == "POST" and url == "https://api.example/api/v1/compute/job/rid"
    assert kw["headers"]["Authorization"] == "Bearer TOKEN-SECRET-123"


DONE = {"status": "completed", "result": {}}


@pytest.mark.parametrize("version,call,method,params,body", [
    ("v1", lambda c: c.stat("/p", dereference=True), "GET", {"path": "/p", "dereference": "true"}, None),
    ("v2", lambda c: c.stat("/p", dereference=True), "POST", None, {"path": "/p", "dereference": True}),
    ("v1", lambda c: c.ls("/p", show_hidden=True), "GET", {"path": "/p", "showHidden": "true"}, None),
    ("v2", lambda c: c.ls("/p", show_hidden=True), "POST", None, {"path": "/p", "showHidden": True}),
    ("v1", lambda c: c.rm("/p"), "DELETE", {"path": "/p"}, None),
    ("v2", lambda c: c.rm("/p"), "POST", None, {"path": "/p"}),
    ("v1", lambda c: c.chmod("/p", "0755"), "PUT", None, {"path": "/p", "mode": "0755"}),
    ("v2", lambda c: c.chmod("/p", "0755"), "POST", None, {"path": "/p", "mode": "0755"}),
    ("v1", lambda c: c.mkdir("/p", parents=True), "POST", None, {"path": "/p", "parent": True}),
    ("v2", lambda c: c.mkdir("/p", parents=True), "POST", None, {"path": "/p", "parent": True}),
])
def test_iri_filesystem_request_per_api_version(tmp_path, version, call, method, params, body):
    c = make_iri(tmp_path, [FakeResponse(200, DONE)], api_version=version)
    call(c)
    m, url, kw = c.session.calls[0]
    assert m == method and url.startswith(f"https://api.example/api/{version}/filesystem/") and url.endswith("/rid")
    assert kw.get("params") == params and kw.get("json") == body


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_iri_compute_urls_per_api_version(tmp_path, version):
    c = make_iri(tmp_path, [FakeResponse(200, {"id": "J1"}), FakeResponse(200, {"id": "J1"}),
                            FakeResponse(204)], api_version=version)
    c.launch_job({"a": 1})
    c.get_job("J1")
    c.cancel_job("J1")
    api = f"https://api.example/api/{version}/compute"
    assert [(m, u) for m, u, _ in c.session.calls] == [
        ("POST", f"{api}/job/rid"), ("GET", f"{api}/status/rid/J1"), ("DELETE", f"{api}/cancel/rid/J1")]


def test_iri_download_v2_posts_json(tmp_path):
    c = make_iri(tmp_path, [FakeResponse(200, content=b"data", headers={"Content-Type": "application/octet-stream"})],
                 api_version="v2")
    c.download("/r/out.txt", tmp_path / "out.txt")
    m, url, kw = c.session.calls[0]
    assert (m, url) == ("POST", "https://api.example/api/v2/filesystem/download/rid")
    assert kw["json"] == {"path": "/r/out.txt"} and not kw.get("params")
    assert (tmp_path / "out.txt").read_bytes() == b"data"


def test_iri_unknown_api_version(tmp_path):
    from globusiri.errors import ConfigError

    with pytest.raises(ConfigError, match="api_version"):
        make_iri(tmp_path, [], api_version="v3")


def test_iri_4xx_retried_after_sleep_then_fails(tmp_path):
    # no quick resend for a 4xx, but the call is tried again after retry_sleep (3 attempts)
    c = make_iri(tmp_path, [FakeResponse(409, {"detail": "busy"})] * 3)
    with pytest.raises(RemoteError, match="failed 3 times") as err:
        c.get_job("J1")
    assert not isinstance(err.value, RequestRejected)
    assert len(c.session.calls) == 3


@pytest.mark.parametrize("status", [400, 405, 422, 501])
def test_iri_rejected_request_not_retried(tmp_path, status):
    c = make_iri(tmp_path, [FakeResponse(status, {"status": status, "detail": "bad"})])
    with pytest.raises(RequestRejected) as err:
        c.get_job("J1")
    assert err.value.status == status
    assert len(c.session.calls) == 1


SBATCH_REFUSALS = [
    "More resources requested than allowed for logical queue shared_milan_ss11 "
    "(1.0 requested core-equivalents > 0.5)",
    "Job cost estimated at 0.33 node hours, your balance is 0.00 node hours (Repo: 0.00 node hours). "
    "Cannot proceed",
]


@pytest.mark.parametrize("detail", SBATCH_REFUSALS)
def test_iri_submit_refused_by_sbatch_is_rejected(tmp_path, detail):
    c = make_iri(tmp_path, [FakeResponse(400, {"type": "about:blank", "status": 400, "title": "Bad Request",
                                               "detail": detail, "instance": "/api/v1/compute/job/rid"})])
    with pytest.raises(RequestRejected, match="Cannot proceed|logical queue"):
        c.launch_job({"a": 1})
    assert len(c.session.calls) == 1


@pytest.mark.parametrize("status", [404, 409])
def test_iri_submit_404_409_rejected(tmp_path, status):
    c = make_iri(tmp_path, [FakeResponse(status, {"detail": "no"})])
    with pytest.raises(RequestRejected):
        c.launch_job({"a": 1})
    assert len(c.session.calls) == 1


def test_iri_submit_sfapi_404_still_retried(tmp_path):
    c = make_iri(tmp_path, [FakeResponse(404, {"detail": SFAPI}), FakeResponse(200, {"id": "J1"})])
    assert c.launch_job({"a": 1})["id"] == "J1"
    assert len(c.session.calls) == 2


def test_iri_error_then_success(tmp_path):
    c = make_iri(tmp_path, [_task("t1"), FakeResponse(200, {"status": "failed", "result": "Internal error"}),
                            _task("t2"), FakeResponse(200, {"status": "completed", "result": {}})])
    assert c.mkdir("/w/r")["status"] == "completed"
    assert len(c.session.calls) == 4


@pytest.mark.parametrize("resp", [FakeResponse(404, {"detail": "not found"}), FakeResponse(501, {"detail": "no"})])
def test_iri_definite_answers_not_retried(tmp_path, resp):
    c = make_iri(tmp_path, [resp])
    with pytest.raises(RemoteError):
        c.stat("/x")
    assert len(c.session.calls) == 1


def test_iri_submit_not_retried_on_other_errors(tmp_path):
    # a lost reply may hide an accepted job: never resubmit (sfapi errors excepted)
    c = make_iri(tmp_path, [FakeResponse(400, {"detail": "bad"})])
    with pytest.raises(RemoteError):
        c.launch_job({"a": 1})
    assert len(c.session.calls) == 1


def test_iri_401_is_login_required(tmp_path):
    c = make_iri(tmp_path, [FakeResponse(401, {"detail": "no"})])
    with pytest.raises(LoginRequired):
        c.stat("/x")


def test_iri_waits_for_async_task(tmp_path, monkeypatch):
    from globusiri.clients import iri as iri_mod

    monkeypatch.setattr(iri_mod.time, "sleep", lambda s: None)
    c = make_iri(tmp_path, [FakeResponse(200, {"task_id": "t", "task_uri": "https://api.example/task/t"}),
                            FakeResponse(200, {"status": "running"}),
                            FakeResponse(200, {"status": "completed", "result": {"ok": 1}})])
    assert c.mkdir("/w/r", parents=True)["status"] == "completed"
    assert c.session.calls[0][2]["json"] == {"path": "/w/r", "parent": True}


def test_iri_debug_redacts_token(tmp_path, caplog):
    c = make_iri(tmp_path, [FakeResponse(200, {})], debug=True)
    with caplog.at_level(logging.DEBUG, logger="globusiri"):
        c.get_job("J1")
    assert "TOKEN-SECRET-123" not in caplog.text
    assert "<redacted>" in caplog.text


def test_expired_token_is_login_required(tmp_path):
    write_access(tmp_path / "t.yaml", expires_at=1)
    with pytest.raises(LoginRequired, match="expired"):
        TokenSource(tmp_path / "t.yaml", label="X", fix="globusiri x refresh").token()


def test_token_source_reloads_on_change(tmp_path):
    import os

    p = tmp_path / "t.yaml"
    write_access(p, access_token="A")
    src = TokenSource(p, label="X", fix="f")
    assert src.token() == "A"
    write_access(p, access_token="B")
    os.utime(p, (os.path.getatime(p), os.path.getmtime(p) + 10))
    assert src.token() == "B"


def test_https_put_get_with_path_map(tmp_path):
    write_access(tmp_path / "h.yaml", https_server="https://g.example/")
    c = GlobusHttpsClient(TokenSource(tmp_path / "h.yaml", label="H", fix="f"), PathMap({"/lus/eagle/projects": "/"}))
    c.session = FakeSession([FakeResponse(200), FakeResponse(200, content=b"hello")])
    f = tmp_path / "up.txt"
    f.write_text("data")
    c.put(f, "/lus/eagle/projects/P/jobs/r1/executable_batch")
    method, url, kw = c.session.calls[0]
    assert (method, url) == ("PUT", "https://g.example/P/jobs/r1/executable_batch")
    assert kw["body_bytes"] == b"data"
    c.get("/lus/eagle/projects/P/jobs/r1/o.txt", tmp_path / "out" / "o.txt")
    assert (tmp_path / "out" / "o.txt").read_bytes() == b"hello"
    assert c.session.calls[1][1] == "https://g.example/P/jobs/r1/o.txt"


def test_https_403_is_login_required(tmp_path):
    write_access(tmp_path / "h.yaml", https_server="https://g.example")
    c = GlobusHttpsClient(TokenSource(tmp_path / "h.yaml", label="H", fix="f"), PathMap())
    c.session = FakeSession([FakeResponse(403, text="denied")])
    with pytest.raises(LoginRequired):
        c.get("/x", tmp_path / "x")


def test_iri_rm_waits_for_task(tmp_path, monkeypatch):
    from globusiri.clients import iri as iri_mod

    monkeypatch.setattr(iri_mod.time, "sleep", lambda s: None)
    c = make_iri(tmp_path, [FakeResponse(200, {"task_id": "T1", "task_uri": "https://api.example/task/T1"}),
                            FakeResponse(200, {"status": "completed", "result": None})])
    assert c.rm("/a/b")["status"] == "completed"
    method, url = c.session.calls[0][:2]
    assert method == "DELETE" and url == "https://api.example/api/v1/filesystem/rm/rid"
    assert c.session.calls[0][2]["params"] == {"path": "/a/b"}


SFAPI = "Exception: Error: 404: Unable to get sfapi data: 403"


def _task(tid):
    return FakeResponse(200, {"task_id": tid, "task_uri": f"https://api.example/task/{tid}"})


def test_iri_sfapi_task_failure_is_retried(tmp_path, monkeypatch):
    from globusiri.clients import iri as iri_mod

    sleeps = []
    monkeypatch.setattr(iri_mod.time, "sleep", sleeps.append)
    c = make_iri(tmp_path, [_task("t1"), FakeResponse(200, {"status": "failed", "result": SFAPI}),
                            _task("t2"), FakeResponse(200, {"status": "failed", "result": SFAPI}),
                            _task("t3"), FakeResponse(200, {"status": "completed", "result": {"output": {}}})])
    assert c.stat("/x")["status"] == "completed"
    assert [m for m, _, _ in c.session.calls].count("GET") == 6   # the stat was sent 3 times
    assert sleeps == [c.sfapi_retry_sleep] * 2


def test_iri_sfapi_gives_up_after_retries(tmp_path, monkeypatch):
    from globusiri.clients import iri as iri_mod

    monkeypatch.setattr(iri_mod.time, "sleep", lambda s: None)
    c = make_iri(tmp_path, [FakeResponse(403, {"detail": SFAPI})] * 3)
    with pytest.raises(iri_mod.SfapiUnavailable, match="failed 3 times in a row") as err:
        c.get_job("J1")
    assert not isinstance(err.value, LoginRequired)   # an HTTP 403 here is not a token problem
    assert isinstance(err.value, RemoteError) and err.value.status == 403
    assert len(c.session.calls) == 3


def test_iri_missing_path_task_not_retried(tmp_path):
    from globusiri.clients import iri as iri_mod

    c = make_iri(tmp_path, [_task("t1"), FakeResponse(200, {"status": "failed",
                                                             "result": "No such file or directory"})])
    with pytest.raises(RemoteError, match="No such file") as err:
        c.ls("/missing")
    assert not isinstance(err.value, iri_mod.SfapiUnavailable)
    assert len(c.session.calls) == 2


def test_iri_upload_retry_reopens_file(tmp_path, monkeypatch):
    from globusiri.clients import iri as iri_mod

    monkeypatch.setattr(iri_mod.time, "sleep", lambda s: None)
    src = tmp_path / "job.sh"
    src.write_text("#!/bin/bash\n")
    c = make_iri(tmp_path, [FakeResponse(404, {"detail": SFAPI}), FakeResponse(200, {"ok": True})])
    assert c.upload(src, "/w/job.sh") == {"ok": True}
    assert len(c.session.calls) == 2


GLOBUS_404 = ("GlobusError: v=1 c=INTERNAL_ERROR\nglobus_xio: Unable to open file /x/result.txt\n"
              "globus_xio: System error in open: No such file or directory")


def make_https(tmp_path, responses, **kw):
    write_access(tmp_path / "https.yaml", https_server="https://g.example")
    c = GlobusHttpsClient(TokenSource(tmp_path / "https.yaml", label="HTTPS", fix="fix"), PathMap(), **kw)
    c.session = FakeSession(responses)
    return c


def test_https_get_retries_404_until_file_appears(tmp_path):
    c = make_https(tmp_path, [FakeResponse(404, text=GLOBUS_404), FakeResponse(200, content=b"done")])
    c.get("/x/result.txt", tmp_path / "out" / "result.txt")
    assert (tmp_path / "out" / "result.txt").read_bytes() == b"done"
    assert len(c.session.calls) == 2


def test_https_get_gives_up_after_retries(tmp_path):
    c = make_https(tmp_path, [FakeResponse(404, text=GLOBUS_404)] * 2, retry_attempts=2)
    with pytest.raises(RemoteError, match="failed 2 tries"):
        c.get("/x/result.txt", tmp_path / "result.txt")
    assert len(c.session.calls) == 2


def test_https_token_errors_not_retried(tmp_path):
    c = make_https(tmp_path, [FakeResponse(401, text="expired")])
    with pytest.raises(LoginRequired):
        c.get("/x/result.txt", tmp_path / "result.txt")
    assert len(c.session.calls) == 1


def test_https_get_single_try(tmp_path):
    c = make_https(tmp_path, [FakeResponse(404, text=GLOBUS_404)] * 3, retry_attempts=3)
    with pytest.raises(RemoteError) as err:
        c.get("/x/result.txt", tmp_path / "result.txt", attempts=1)
    assert "tries" not in str(err.value)
    assert len(c.session.calls) == 1
