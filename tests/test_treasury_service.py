"""Treasury service — the separate payer. Proves it authorizes only what it should, with its own
key, and refuses tampered claims."""

from __future__ import annotations

import dataclasses
import os
import sys

import httpx
import pytest


def _finding(scanner, severity="high"):
    from momus.findings import Evidence, Finding, Outcome, Status
    f = Finding(target="oracles", target_kind="oracle", probe="p", category="authz",
                severity=severity, outcome=Outcome.FINDING.value, title="t", detail="d",
                evidence=Evidence("sha256-a", "sha256-b"), status=Status.RAW.value)
    return scanner.sign_finding(f)


def _confirm(vs, f):
    from momus.findings import Verdict, finding_digest
    return vs.sign_verdict(Verdict(f.finding_id, finding_digest(f), "confirmed", "replay", 0.95, "r", vs.pubkey[:6], subject_target=f.target, subject_probe=f.probe))


@pytest.fixture
def treasury_client(tmp_path, monkeypatch, local_http_opt_in):
    from momus.findings import FindingSigner
    ext = FindingSigner(str(tmp_path / "ext.key"))
    monkeypatch.setenv("TREASURY_KEY_PATH", str(tmp_path / "treasury.key"))
    monkeypatch.setenv("TREASURY_SCANNER_KEY_PATH", str(tmp_path / "tref.key"))
    monkeypatch.setenv("TREASURY_LEDGER_PATH", str(tmp_path / "ledger.jsonl"))
    monkeypatch.setenv("AIFACTORY_CRYPTO_ENABLED", "1")
    monkeypatch.setenv("AIFACTORY_PROD", "0")
    monkeypatch.setenv("MOMUS_EXTERNAL_VERIFIERS", ext.pubkey)
    import importlib
    from treasury import service as svc
    importlib.reload(svc)
    # The reload restores the real /proc/net/tcp paths that conftest replaced. On Linux the
    # kernel table then exists without the fake ASGI caller in it, and every payout route
    # answered "configure TREASURY_CLIENT_TOKEN"; on macOS there is no table, so it passed.
    monkeypatch.setattr(svc, "_PROC_NET_TCP", ())
    app = svc.build_app()
    # This fixture explicitly opts into keyless local TCP for payout behavior tests.
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
    return client, ext, str(tmp_path)


@pytest.mark.asyncio
async def test_momus_client_authenticates_and_holds_an_unconfirmed_refund(treasury_client, monkeypatch):
    from momus.bounty import TreasuryClient
    from momus.findings import FindingSigner

    client, _, keydir = treasury_client
    finding = _finding(FindingSigner(keydir + "/scanner.key"))
    monkeypatch.setenv("TREASURY_CLIENT_TOKEN", "test-token")
    monkeypatch.setenv("MOMUS_TREASURY_URL", "https://treasury.example")
    payer = TreasuryClient()
    real_client = httpx.AsyncClient
    requests = []

    def reply(request):
        requests.append((request.url.path, request.headers.get("x-treasury-client")))
        return httpx.Response(503)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(reply), **kwargs))
    async with client:
        assert (await payer.authorize(finding, [], deposit_posted_usd=25))["state"] == "refused"
        result = await payer.adjudicate_deposit(finding, [], deposit_posted_usd=25)
        assert result["ruling"] == "held" and result["forfeited_usd"] == result["refunded_usd"] == 0
        await TreasuryClient("https://other.example").adjudicate_deposit(finding, [], deposit_posted_usd=25)
    assert requests == [("/authorize", "test-token"), ("/deposit", "test-token"), ("/deposit", None)]


@pytest.mark.asyncio
async def test_invalid_amounts_leave_the_journals_untouched(treasury_client):
    client, _, _ = treasury_client
    async with client as c:
        for value in ("NaN", "1e999", -1, True):
            for path in ("/vault/fund", "/vault/reserve"):
                assert (await c.post(path, json={"amount_usd": value, "finding_id": "test"})).status_code == 400
            for path in ("/authorize", "/deposit", "/explain"):
                assert (await c.post(path, json={"finding": {}, "deposit_posted_usd": value})).status_code == 400
        assert (await c.get("/vault/journal")).json()["transactions"] == []
        assert (await c.get("/ledger")).json()["count"] == 0


@pytest.mark.asyncio
async def test_health_exposes_treasury_pubkey_only(treasury_client):
    client, _ext, _ = treasury_client
    async with client as c:
        body = (await c.get("/health")).json()
        assert body["service"] == "treasury"
        assert body["treasury_pubkey"]
        assert len(body["external_verifiers"]) == 1


@pytest.mark.asyncio
async def test_authorize_pays_valid_finding(treasury_client, tmp_path):
    client, ext, keydir = treasury_client
    from momus.findings import FindingSigner
    scanner = FindingSigner(keydir + "/scanner.key")
    v1 = FindingSigner(keydir + "/v1.key")
    f = _finding(scanner, "high")
    async with client as c:
        # treasury pubkey must differ from scanner pubkey
        h = (await c.get("/health")).json()
        assert h["treasury_pubkey"] != scanner.pubkey
        payload = {"finding": dataclasses.asdict(f),
                   "verdicts": [dataclasses.asdict(_confirm(ext, f)), dataclasses.asdict(_confirm(v1, f))],
                   "deposit_posted_usd": 25}

        # An UNFUNDED treasury must HOLD, not invent money — the vault is the balance.
        held = (await c.post("/authorize", json=payload)).json()
        assert held["state"] == "held", held["reasons"]
        assert "vault refused" in held["settlement"]["reason"]

        # Fund it and reserve this bounty's pool, then the same claim pays.
        assert (await c.post("/vault/fund", json={"amount_usd": 200.0})).json()["state"]["balance_usd"] == 200.0
        res = (await c.post("/vault/reserve",
                            json={"finding_id": f.finding_id, "amount_usd": 50.0})).json()
        assert res["reserved"] is True
        dec = (await c.post("/authorize", json=payload)).json()
        assert dec["state"] == "paid", dec["reasons"]
        assert dec["amount_usd"] == 50.0
        assert dec["signature"]["value"]  # signed by the treasury key
        # the money actually left the vault
        vs = (await c.get("/vault")).json()
        assert vs["balance_usd"] == 150.0 and vs["available_usd"] == 150.0


@pytest.mark.asyncio
async def test_authorize_refuses_tampered_finding(treasury_client, tmp_path):
    client, ext, keydir = treasury_client
    from momus.findings import FindingSigner
    scanner = FindingSigner(keydir + "/scanner.key")
    v1 = FindingSigner(keydir + "/v1.key")
    f = _finding(scanner, "high")
    bad = dataclasses.asdict(f)
    bad["severity"] = "critical"  # not re-signed
    async with client as c:
        payload = {"finding": bad,
                   "verdicts": [dataclasses.asdict(_confirm(ext, f)), dataclasses.asdict(_confirm(v1, f))],
                   "deposit_posted_usd": 100}
        dec = (await c.post("/authorize", json=payload)).json()
        assert dec["state"] == "refused"


@pytest.mark.asyncio
async def test_deposit_forfeit_endpoint(treasury_client, tmp_path):
    client, ext, keydir = treasury_client
    from momus.findings import FindingSigner, Verdict, finding_digest
    scanner = FindingSigner(keydir + "/scanner.key")
    v1 = FindingSigner(keydir + "/v1.key")
    f = _finding(scanner, "high")
    def refute(vs):
        return vs.sign_verdict(Verdict(f.finding_id, finding_digest(f), "refuted", "replay", 0.9, "r", vs.pubkey[:6], subject_target=f.target, subject_probe=f.probe))
    async with client as c:
        payload = {"finding": dataclasses.asdict(f),
                   "verdicts": [dataclasses.asdict(refute(ext)), dataclasses.asdict(refute(v1))],
                   "deposit_posted_usd": 25}
        rule = (await c.post("/deposit", json=payload)).json()
        assert rule["ruling"] == "forfeit"


@pytest.mark.asyncio
async def test_ledger_records_decisions(treasury_client, tmp_path):
    client, ext, keydir = treasury_client
    from momus.findings import FindingSigner
    scanner = FindingSigner(keydir + "/scanner.key")
    v1 = FindingSigner(keydir + "/v1.key")
    f = _finding(scanner, "high")
    async with client as c:
        payload = {"finding": dataclasses.asdict(f),
                   "verdicts": [dataclasses.asdict(_confirm(ext, f)), dataclasses.asdict(_confirm(v1, f))],
                   "deposit_posted_usd": 25}
        await c.post("/authorize", json=payload)
        led = (await c.get("/ledger")).json()
        assert led["count"] >= 1


def test_the_vault_is_attached_when_the_sandbox_rail_can_be_reached(monkeypatch, tmp_path):
    """Regression. The vault used to be attached only when the tier IS UNI, so a BASE tier that
    fell back to the sandbox paid with no balance behind it — a simulated treasury paying for ever,
    which is the exact failure the vault exists to prevent."""
    from momus.settlement import SettlementMode

    monkeypatch.setenv("TREASURY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TREASURY_VAULT_PATH", str(tmp_path / "vault.jsonl"))
    monkeypatch.setenv("AIFACTORY_CRYPTO_ENABLED", "1")
    monkeypatch.setenv("MOMUS_BOUNTY_ONCHAIN", "1")
    monkeypatch.setenv("MOMUS_SETTLEMENT", "base")
    monkeypatch.setenv("MOMUS_BOUNTY_SPLITTER", "0x" + "cd" * 20)
    monkeypatch.setenv("MOMUS_REWARD_FALLBACK", "sandbox")

    from momus.settlement import SettlementBackend
    from momus.vault import UniVault

    settlement = SettlementBackend.from_env(crypto_enabled=True)
    assert settlement.mode is SettlementMode.BASE          # a real tier…
    vault = UniVault(str(tmp_path / "vault.jsonl"))
    from momus.settlement import FALLBACK_SANDBOX

    reaches = (settlement.mode is SettlementMode.UNI
               or settlement.fallback == FALLBACK_SANDBOX)
    assert reaches, "a BASE tier with the sandbox fallback still reaches the sandbox rail"

    # …and with the vault attached, the fallback must be REFUSED when the balance is empty.
    settlement.vault = vault
    d = settlement.settle_share(finding_id="mom-1", role="finder", recipient="0xr",
                                amount_usd=50.0)
    assert d.settled is False and "refused" in d.reason


def test_a_held_fallback_leaves_the_vault_off(monkeypatch, tmp_path):
    """The other direction: with the stalling fallback the sandbox rail is unreachable, so a vault
    would never be consulted and attaching one would be misleading."""
    monkeypatch.setenv("AIFACTORY_CRYPTO_ENABLED", "1")
    monkeypatch.setenv("MOMUS_BOUNTY_ONCHAIN", "1")
    monkeypatch.setenv("MOMUS_SETTLEMENT", "base")
    monkeypatch.setenv("MOMUS_BOUNTY_SPLITTER", "0x" + "cd" * 20)
    monkeypatch.setenv("MOMUS_REWARD_FALLBACK", "held")

    from momus.settlement import FALLBACK_SANDBOX, SettlementBackend, SettlementMode

    s = SettlementBackend.from_env(crypto_enabled=True)
    assert s.mode is SettlementMode.BASE and s.fallback != FALLBACK_SANDBOX
    assert not (s.mode is SettlementMode.UNI or s.fallback == FALLBACK_SANDBOX)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "peer, base_url, headers",
    [
        ("93.184.216.34", "http://localhost", {}),  # another machine: the service binds 0.0.0.0
        ("127.0.0.1", "http://treasury.example", {}),  # a rebinding name
        ("127.0.0.1", "http://localhost", {"X-Forwarded-For": "93.184.216.34"}),  # via a local proxy
        ("127.0.0.1", "http://localhost", {"Origin": "https://evil.example"}),  # a page in a browser
    ],
)
async def test_tokenless_payout_routes_refuse_all_but_this_machine(treasury_client, peer, base_url, headers):
    _client, _ext, _ = treasury_client
    from treasury import service as svc
    app = svc.build_app()
    transport = httpx.ASGITransport(app=app, client=(peer, 40000))
    async with httpx.AsyncClient(transport=transport, base_url=base_url, headers=headers) as c:
        assert (await c.post("/vault/fund", json={"amount_usd": 200.0})).status_code == 403
        assert (await c.post("/vault/top-up")).status_code == 403
        assert (await c.post("/authorize", json={"finding": {}, "verdicts": []})).status_code == 403
        assert (await c.get("/vault")).json()["balance_usd"] == 0.0


_TABLE_HEADER = ("  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt"
                 "   uid  timeout inode\n")


def _socket_table(tmp_path, caller: str, server: str, uid):
    """A /proc/net/tcp holding the server's end of the connection (ours) and the caller's end
    owned by `uid`, or no caller's end when uid is None. Endpoints in the kernel's format."""
    row = "   {n}: {a} {b} 01 00000000:00000000 00:00000000 00000000  {u}        0 {n}00 1 0 20 4 30 10 -1\n"
    lines = [_TABLE_HEADER, row.format(n=1, a=server, b=caller, u=os.geteuid())]
    if uid is not None:
        lines.append(row.format(n=2, a=caller, b=server, u=uid))
    path = tmp_path / "tcp"
    path.write_text("".join(lines))
    return (str(path),)


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(os, "geteuid") or sys.byteorder != "little", reason="POSIX table")
@pytest.mark.parametrize("owner,opt_in,want", [
    ("self", False, 403), ("self", True, 200), ("other", True, 403), ("absent", True, 403),
])
async def test_tokenless_payout_requires_explicit_tcp_trust_and_matching_owner(
    treasury_client, monkeypatch, tmp_path, owner, opt_in, want
):
    _client, _ext, _ = treasury_client
    from treasury import service as svc

    monkeypatch.setenv("TREASURY_LOCAL_RELAY", "1" if opt_in else "0")
    uid = {"self": os.geteuid(), "other": os.geteuid() + 1, "absent": None}[owner]
    monkeypatch.setattr(svc, "_PROC_NET_TCP", _socket_table(tmp_path, "0100007F:9C40", "0100007F:0050", uid))
    app = svc.build_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
        status = (await c.post("/vault/fund", json={"amount_usd": 200.0})).status_code
    assert status == want


async def test_tokenless_payout_routes_refused_where_the_socket_owner_cannot_be_read(treasury_client, monkeypatch):
    # Vulnetix GCVE-110-VULN-PYPI-2026-000642: without /proc/net/tcp (macOS, Windows) every
    # loopback caller passed. It is refused now, unless the operator opts in.
    from treasury import service as svc

    monkeypatch.setattr(svc, "_PROC_NET_TCP", ())
    monkeypatch.delenv("TREASURY_LOCAL_UNVERIFIED", raising=False)
    monkeypatch.delenv("TREASURY_LOCAL_RELAY", raising=False)
    app = svc.build_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
        async def fund_status():
            return (await c.post("/vault/fund", json={"amount_usd": 200.0})).status_code
        assert await fund_status() == 403
        monkeypatch.setenv("TREASURY_LOCAL_UNVERIFIED", "1")
        assert await fund_status() == 403
        monkeypatch.setenv("TREASURY_LOCAL_RELAY", "1")
        monkeypatch.delenv("TREASURY_LOCAL_UNVERIFIED")
        assert await fund_status() == 403
        monkeypatch.setenv("TREASURY_LOCAL_UNVERIFIED", "1")
        assert await fund_status() == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("production,token,supplied,want", [
    (False, "operator-secret", "", 403),
    (False, "operator-secret", "wrong-secret", 403),
    (False, "operator-secret", "operator-secret", 200),
    (True, "", "", 503),
    (True, "operator-secret", "operator-secret", 200),
])
async def test_token_and_production_take_precedence_over_local_opt_ins(
    treasury_client, monkeypatch, production, token, supplied, want
):
    from treasury import service as svc

    monkeypatch.setenv("AIFACTORY_PROD", "1" if production else "0")
    monkeypatch.setenv("TREASURY_CLIENT_TOKEN", token)
    monkeypatch.setenv("TREASURY_LOCAL_RELAY", "1")
    monkeypatch.setenv("TREASURY_LOCAL_UNVERIFIED", "1")
    app = svc.build_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as c:
        response = await c.post("/vault/fund", json={"amount_usd": 200.0},
                                headers={"X-Treasury-Client": supplied})
    assert response.status_code == want


@pytest.mark.asyncio
async def test_explain_is_a_dry_run_and_authorize_still_pays(treasury_client, tmp_path):
    """Audit 2026-11-11, satellites-6: /explain called the settling authorize, so it paid the bounty
    and the caller's /authorize was then refused as a duplicate. And a gate-approved share now
    reserves what it needs from a funded vault: no manual /vault/reserve."""
    client, ext, keydir = treasury_client
    from momus.findings import FindingSigner
    scanner = FindingSigner(keydir + "/scanner.key")
    v1 = FindingSigner(keydir + "/v1.key")
    f = _finding(scanner, "high")
    payload = {"finding": dataclasses.asdict(f),
               "verdicts": [dataclasses.asdict(_confirm(ext, f)), dataclasses.asdict(_confirm(v1, f))],
               "deposit_posted_usd": 25}
    async with client as c:
        assert (await c.post("/vault/fund", json={"amount_usd": 200.0})).status_code == 200
        explained = (await c.post("/explain", json=payload)).json()
        assert explained["dry_run"] is True and explained["decision"]["state"] != "paid"
        assert (await c.get("/vault")).json()["balance_usd"] == 200.0
        dec = (await c.post("/authorize", json=payload)).json()
        assert dec["state"] == "paid", dec["reasons"]
        vs = (await c.get("/vault")).json()
        assert vs["balance_usd"] == 150.0 and vs["reserved_usd"] == 0.0


@pytest.mark.asyncio
async def test_no_cross_origin_access_unless_origins_are_named(treasury_client, monkeypatch):
    client, _, _ = treasury_client
    r = await client.get("/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in {k.lower() for k in r.headers}

    monkeypatch.setenv("TREASURY_CORS_ORIGINS", "https://momus.modelmarket.dev")
    from treasury import service as svc
    app = svc.build_app()
    c2 = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
    ok = await c2.get("/health", headers={"Origin": "https://momus.modelmarket.dev"})
    assert ok.headers.get("access-control-allow-origin") == "https://momus.modelmarket.dev"
    bad = await c2.get("/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in {k.lower() for k in bad.headers}
