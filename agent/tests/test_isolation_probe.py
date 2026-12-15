from botocore.exceptions import ClientError

from muse.isolation_probe import ProbeEnv, classify, run_probe

from conftest import ALICE, BOB, SID


def ce(code, status=403):
    return ClientError({"Error": {"Code": code, "Message": "nope"},
                        "ResponseMetadata": {"HTTPStatusCode": status}}, "Op")


def raiser(e):
    def f():
        raise e
    return f


def test_classify():
    assert classify(lambda: {"ok": 1})[0] == "allow"
    assert classify(raiser(ce("AccessDeniedException")))[0] == "deny"
    assert classify(raiser(ce("AccessDenied")))[0] == "deny"
    assert classify(raiser(ce("ResourceNotFoundException", 404)))[0] == "error"
    assert classify(raiser(ce("ValidationException", 400)))[0] == "error"
    assert classify(raiser(RuntimeError("no creds")))[0] == "error"


class Client:
    def __init__(self, behaviour, log):
        self.behaviour, self.log = behaviour, log

    def __getattr__(self, op):
        def call(**kw):
            self.log.append((op, kw))
            r = self.behaviour(op, kw)
            if isinstance(r, Exception):
                raise r
            return r
        return call


class Sess:
    def __init__(self, behaviour, log):
        self.behaviour, self.log = behaviour, log

    def client(self, svc, region_name=None):
        return Client(lambda op, kw: self.behaviour(svc, op, kw), self.log)


def user_behaviour(svc, op, kw):
    # emulate MuseUserDataRole: only own actor / own namespace / own PK
    if svc == "bedrock-agentcore" and op == "retrieve_memory_records":
        return {"memoryRecordSummaries": []} if kw["namespacePath"] == f"/u/{ALICE}/" else ce("AccessDeniedException")
    if svc == "bedrock-agentcore" and op == "create_event":
        return {} if kw["actorId"] == ALICE else ce("AccessDeniedException")
    if svc == "dynamodb":
        return {} if kw["Key"]["actor_id"]["S"] == ALICE else ce("AccessDeniedException", 400)
    return ce("Unexpected", 500)


def exec_behaviour(svc, op, kw):
    if svc == "s3":
        return {} if kw["Key"].startswith(f"workspace/{SID}/") else ce("AccessDenied")
    return ce("AccessDeniedException")


def env(log, user=user_behaviour, ex=exec_behaviour):
    return ProbeEnv("muse_memory-abc123XYZ", "MuseUserData", "bucket", ALICE, SID,
                    lambda: Sess(user, log), lambda: Sess(ex, log), "ap-northeast-1")


def test_probe_all_expected():
    log = []
    res = run_probe(env(log), BOB)
    checks = res["checks"]
    assert len(checks) == 7
    for c in checks:
        assert set(c) == {"name", "credential", "target", "expected", "result", "detail"}
        assert c["result"] == c["expected"], c
    assert {c["credential"] for c in checks} == {"user", "execution-role"}
    # create_event attempt must keep extraction off
    ce_call = [kw for op, kw in log if op == "create_event"][0]
    assert ce_call["actorId"] == BOB and ce_call["extractionMode"] == "SKIP"


def test_probe_reports_leak_as_allow():
    log = []
    res = run_probe(env(log, user=lambda s, o, k: {}), BOB)
    other = [c for c in res["checks"] if c["name"] == "memory.retrieve.other_actor"][0]
    assert other["result"] == "allow" and other["expected"] == "deny"


def test_probe_default_random_target():
    res = run_probe(env([]))
    assert res["target_actor_id"] and res["target_actor_id"] != ALICE


def test_probe_credential_failure_is_error_not_deny():
    def boom():
        raise RuntimeError("sts failed")
    e = ProbeEnv("m" * 12, "t", "b", ALICE, SID, boom, boom, "ap-northeast-1")
    res = run_probe(e, BOB)
    assert all(c["result"] == "error" for c in res["checks"])


def test_redact_account_and_arns():
    from muse.isolation_probe import redact

    msg = ("User: arn:aws:sts::123456789012:assumed-role/MuseUserDataRole-AbCdEf/sess is not authorized "
           "on resource: arn:aws:bedrock-agentcore:us-west-2:123456789012:memory/muse_memory-abc")
    out = redact("AccessDeniedException: " + msg)
    assert out.startswith("AccessDeniedException: ")
    assert "123456789012" not in out and "arn:" not in out
    assert "assumed-role/MuseUserDa…" in out
    assert redact("account 123456789012 x") == "account ************ x"
