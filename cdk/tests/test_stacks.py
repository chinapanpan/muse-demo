"""CDK assertions for the muse-demo isolation contract (docs/impl-spec.md §2, §5, §7)."""
import json
import re

from aws_cdk.assertions import Match

MEMORY_DATA_PLANE = {
    "createevent", "listevents", "getevent", "deleteevent", "listsessions", "listactors",
    "retrievememoryrecords", "listmemoryrecords", "getmemoryrecord", "deletememoryrecord",
    "batchcreatememoryrecords", "batchupdatememoryrecords", "batchdeletememoryrecords",
    "startmemoryextractionjob", "listmemoryextractionjobs",
}


def _walk(obj, key):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key:
                yield v
            yield from _walk(v, key)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v, key)


def _as_list(x):
    return x if isinstance(x, list) else [x]


def test_memory_namespaces_are_actor_scoped(templates):
    mems = templates["data"].find_resources("AWS::BedrockAgentCore::Memory")
    assert len(mems) == 1
    props = next(iter(mems.values()))["Properties"]
    assert props["EventExpiryDuration"] == 30
    namespaces = [ns for key in ("Namespaces", "NamespaceTemplates")
                  for lst in _walk(props["MemoryStrategies"], key) for ns in lst]
    assert len(namespaces) >= 3
    for ns in namespaces:
        assert ns.startswith("/u/{actorId}/"), ns


def _actions_of_role(template, role_logical_id):
    actions = []
    for res in template.find_resources("AWS::IAM::Policy").values():
        roles = json.dumps(res["Properties"].get("Roles", []))
        if role_logical_id in roles:
            for st in res["Properties"]["PolicyDocument"]["Statement"]:
                actions += _as_list(st["Action"])
    role = template.find_resources("AWS::IAM::Role")[role_logical_id]
    for pol in role["Properties"].get("Policies", []):
        for st in pol["PolicyDocument"]["Statement"]:
            actions += _as_list(st["Action"])
    return actions


def test_execution_role_has_no_memory_or_ddb_access(templates):
    t = templates["runtime"]
    runtime = next(iter(t.find_resources("AWS::BedrockAgentCore::Runtime").values()))
    role_id = runtime["Properties"]["RoleArn"]["Fn::GetAtt"][0]
    actions = _actions_of_role(t, role_id)
    assert actions, "execution role should have some permissions"
    for a in actions:
        svc, _, name = a.partition(":")
        assert not svc.lower().startswith("dynamodb"), a
        if svc.lower() == "bedrock-agentcore":
            assert "*" not in name, f"wildcard agentcore action on exec role: {a}"
            assert name.lower() not in MEMORY_DATA_PLANE, f"memory data-plane action on exec role: {a}"


def test_runtime_v2_x86_jwt_and_headers(templates):
    t = templates["runtime"]
    t.has_resource_properties("AWS::BedrockAgentCore::Runtime", {
        "PlatformVersion": "V2",
        "CpuConfigurations": [{"Architecture": "X86_64"}],
        "RequestHeaderConfiguration": {"RequestHeaderAllowlist": [
            "Authorization", "X-Amzn-Bedrock-AgentCore-Runtime-Custom-Id-Token"]},
        "AuthorizerConfiguration": {"CustomJWTAuthorizer": {"AllowedClients": Match.any_value()}},
        "EnvironmentVariables": Match.object_like({
            "MODEL_ID": "jp.anthropic.claude-sonnet-5-5", "KNOWLEDGE_BACKEND": "local"}),
    })


def test_bedrock_invoke_restricted_to_jp_claude(templates):
    t = templates["runtime"]
    for res in t.find_resources("AWS::IAM::Policy").values():
        for st in res["Properties"]["PolicyDocument"]["Statement"]:
            if any(a.startswith("bedrock:") for a in _as_list(st["Action"])):
                for r in _as_list(st["Resource"]):
                    s = json.dumps(r)
                    assert "jp.anthropic.claude-" in s or re.search(r"ap-northeast-[13]::foundation-model/anthropic\.claude-", s), s


def test_workspace_scoped_by_session_context_key(templates):
    t = templates["runtime"]
    found = False
    for res in t.find_resources("AWS::IAM::Policy").values():
        for st in res["Properties"]["PolicyDocument"]["Statement"]:
            if st.get("Sid") == "WorkspaceOwnSessionObjects":
                found = True
                assert "${aws:AgentCoreRuntimeSourceSid}" in json.dumps(st["Resource"])
                assert "aws:AgentCoreRuntimeSourceArn" in st["Condition"]["StringLike"]
    assert found


def test_user_data_role_trust_and_abac(templates):
    t = templates["data"]
    roles = t.find_resources("AWS::IAM::Role")
    role = next(r for r in roles.values()
                if "sts:AssumeRoleWithWebIdentity" in json.dumps(r["Properties"]["AssumeRolePolicyDocument"]))
    trust = role["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]
    assert set(trust["Action"]) == {"sts:AssumeRoleWithWebIdentity", "sts:TagSession"}
    assert "StringEquals" in trust["Condition"]  # aud == web client id (via CfnJson)
    assert role["Properties"]["MaxSessionDuration"] == 3600

    stmts = [st for p in t.find_resources("AWS::IAM::Policy").values()
             for st in p["Properties"]["PolicyDocument"]["Statement"]]
    by_sid = {st["Sid"]: st for st in stmts}
    assert by_sid["EventsOwnActorOnly"]["Condition"]["StringEquals"]["bedrock-agentcore:actorId"] == \
        "${aws:PrincipalTag/actorId}"
    assert by_sid["RecordQueryOwnTreeByPath"]["Condition"]["StringLike"]["bedrock-agentcore:namespacePath"] == \
        "/u/${aws:PrincipalTag/actorId}/*"
    assert by_sid["DenyEnumerationAndAdmin"]["Effect"] == "Deny"
    assert "bedrock-agentcore:ListActors" in by_sid["DenyEnumerationAndAdmin"]["Action"]
    assert any(st["Effect"] == "Deny" and "Null" in st.get("Condition", {}) for st in stmts)
    ddb = by_sid["DdbOwnItemsOnly"]["Condition"]["ForAllValues:StringEquals"]["dynamodb:LeadingKeys"]
    assert ddb == ["${aws:PrincipalTag/actorId}"]
    # The user role must never be able to list all actors.
    for st in stmts:
        if st["Effect"] == "Allow":
            assert "bedrock-agentcore:ListActors" not in _as_list(st["Action"])


def test_cognito_pool_and_client(templates):
    t = templates["auth"]
    t.has_resource_properties("AWS::Cognito::UserPool", {
        "AdminCreateUserConfig": {"AllowAdminCreateUserOnly": True},
        "UserPoolTier": "ESSENTIALS",
        "Schema": Match.array_with([Match.object_like({"Name": "actor_id", "Mutable": False})]),
        "LambdaConfig": {"PreTokenGenerationConfig": {"LambdaArn": Match.any_value(), "LambdaVersion": "V2_0"}},
    })
    t.has_resource_properties("AWS::Cognito::UserPoolClient", {
        "GenerateSecret": False,
        "AllowedOAuthFlows": ["code"],
        "ExplicitAuthFlows": Match.array_with(["ALLOW_ADMIN_USER_PASSWORD_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"]),
        "AccessTokenValidity": 15, "IdTokenValidity": 15,
    })
    t.resource_count_is("AWS::IAM::OIDCProvider", 1)


def test_waf_and_cloudfront(templates):
    w = templates["waf"]
    w.has_resource_properties("AWS::WAFv2::WebACL", {
        "Scope": "CLOUDFRONT",
        "Rules": Match.array_with([Match.object_like({"Statement": {"RateBasedStatement": Match.object_like(
            {"Limit": 300, "EvaluationWindowSec": 300, "AggregateKeyType": "IP"})}})]),
    })
    web = templates["web"]
    dist = next(iter(web.find_resources("AWS::CloudFront::Distribution").values()))["Properties"]["DistributionConfig"]
    assert dist["DefaultCacheBehavior"]["ViewerProtocolPolicy"] == "redirect-to-https"
    assert dist["DefaultCacheBehavior"]["LambdaFunctionAssociations"][0]["EventType"] == "viewer-request"
    api = next(b for b in dist["CacheBehaviors"] if b["PathPattern"] == "/api/*")
    assert api["LambdaFunctionAssociations"][0]["EventType"] == "viewer-request"
    assert api["OriginRequestPolicyId"] == "b689b0a8-53d0-40ab-baf2-68738e2966ac"  # AllViewerExceptHostHeader
    assert api["CachePolicyId"] == "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"  # CachingDisabled
    origin = next(o for o in dist["Origins"] if "CustomOriginConfig" in o)
    assert origin["DomainName"] == "bedrock-agentcore.ap-northeast-1.amazonaws.com"
    assert origin["CustomOriginConfig"]["OriginProtocolPolicy"] == "https-only"
    assert origin["CustomOriginConfig"]["OriginReadTimeout"] >= 60
    web.has_resource_properties("AWS::CloudFront::ResponseHeadersPolicy", {"ResponseHeadersPolicyConfig": {
        "SecurityHeadersConfig": Match.object_like({
            "FrameOptions": {"FrameOption": "DENY", "Override": True},
            "ContentSecurityPolicy": Match.object_like({"ContentSecurityPolicy": Match.string_like_regexp(
                "frame-ancestors 'none'")}),
        })}})
    web.has_resource_properties("AWS::S3::Bucket", {"PublicAccessBlockConfiguration": {
        "BlockPublicAcls": True, "BlockPublicPolicy": True, "IgnorePublicAcls": True, "RestrictPublicBuckets": True}})


def test_no_open_security_groups_or_function_urls(templates):
    for t in templates.values():
        assert not t.find_resources("AWS::Lambda::Url")
        for sg in t.find_resources("AWS::EC2::SecurityGroup").values():
            assert "0.0.0.0/0" not in json.dumps(sg["Properties"].get("SecurityGroupIngress", []))


def test_user_table_ttl_for_tombstones(templates):
    templates["data"].has_resource_properties("AWS::DynamoDB::Table", {
        "TimeToLiveSpecification": {"AttributeName": "ttl", "Enabled": True},
    })


def test_user_table_has_deny_only_resource_policy(templates):
    t = templates["data"] if isinstance(templates, dict) else templates
    tables = [r for r in t.to_json()["Resources"].values() if r["Type"] == "AWS::DynamoDB::Table"]
    pol = tables[0]["Properties"]["ResourcePolicy"]["PolicyDocument"]
    sids = {s["Sid"]: s for s in pol["Statement"]}
    assert set(sids) == {"DenyRuntimeExecutionRole", "DenyOtherUsersPartitions", "DenyScanForUserSessions"}
    assert all(s["Effect"] == "Deny" for s in pol["Statement"])
    assert "dynamodb:Scan" in sids["DenyScanForUserSessions"]["Action"]


def test_google_3lo_env_points_at_static_return_page():
    """OAUTH_CALLBACK_URL must be an existing S3 object behind the edge (web/oauth-callback.html)."""
    import aws_cdk as cdk
    from aws_cdk.assertions import Template
    from stacks.app_builder import ROOT, build

    app = cdk.App(context={"cfDomain": "d1.cloudfront.net", "googleProviderName": "muse-google"})
    t = Template.from_stack(build(app, outputs={}, write_edge=False)["runtime"])
    t.has_resource_properties("AWS::BedrockAgentCore::Runtime", {
        "EnvironmentVariables": Match.object_like({
            "GOOGLE_PROVIDER_NAME": "muse-google",
            "OAUTH_CALLBACK_URL": "https://d1.cloudfront.net/oauth-callback.html"}),
    })
    assert (ROOT / "web" / "oauth-callback.html").is_file()
