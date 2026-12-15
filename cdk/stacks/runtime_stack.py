"""RuntimeStack: AgentCore Runtime (V2, X86_64, JWT authorizer) + least-privilege execution role.

The execution role has NO AgentCore Memory and NO DynamoDB permissions: personal data is only reachable with the
per-user credentials obtained via sts:AssumeRoleWithWebIdentity on MuseUserDataRole.
"""
from pathlib import Path

from aws_cdk import CfnOutput, Stack
from aws_cdk import aws_bedrockagentcore as agentcore
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_iam as iam
from constructs import Construct

from .constants import DEFAULT_MODEL_ID, ID_TOKEN_HEADER, JP_GEO_REGIONS, RUNTIME_NAME

AGENT_DIR = Path(__file__).resolve().parent.parent.parent / "agent"
SOURCE_SID = "${aws:AgentCoreRuntimeSourceSid}"


class RuntimeStack(Stack):
    def __init__(self, scope: Construct, cid: str, *, discovery_url: str, web_client_id: str, issuer_url: str,
                 memory_id: str, user_table_name: str, user_data_role_arn: str, workspace_bucket_name: str,
                 model_id: str = DEFAULT_MODEL_ID, google_provider_name: str = "", oauth_callback_url: str = "",
                 knowledge_backend: str = "local", aws_context_id: str = "", **kw) -> None:
        super().__init__(scope, cid, **kw)
        acct, region = self.account, self.region
        # Runtime ID = "<runtimeName>-<suffix>"; pattern avoids a role <-> runtime circular reference.
        runtime_arn_pattern = f"arn:aws:bedrock-agentcore:{region}:{acct}:runtime/{RUNTIME_NAME}-*"

        role = iam.Role(
            self, "ExecutionRole",
            description="muse-demo AgentCore Runtime execution role (no Memory/DynamoDB access)",
            assumed_by=iam.ServicePrincipal(
                "bedrock-agentcore.amazonaws.com",
                conditions={
                    "StringEquals": {"aws:SourceAccount": acct},
                    "ArnLike": {"aws:SourceArn": f"arn:aws:bedrock-agentcore:{region}:{acct}:*"},
                },
            ),
        )
        # Bedrock: only jp.anthropic.claude-* inference profiles + the foundation models they route to (JP geo).
        role.add_to_policy(iam.PolicyStatement(
            sid="BedrockJpInferenceProfiles",
            actions=["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
            resources=[f"arn:aws:bedrock:{region}:{acct}:inference-profile/jp.anthropic.claude-*"],
        ))
        role.add_to_policy(iam.PolicyStatement(
            sid="BedrockJpFoundationModels",
            actions=["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
            resources=[f"arn:aws:bedrock:{r}::foundation-model/anthropic.claude-*" for r in JP_GEO_REGIONS],
        ))
        # Logs / X-Ray / CloudWatch metrics / workload access token / ECR pull are granted by the Runtime L2.
        # AgentCore Identity (workload token + outbound OAuth 3LO for Google Docs). Not Memory.
        role.add_to_policy(iam.PolicyStatement(
            sid="AgentCoreIdentityOAuth",
            actions=[
                "bedrock-agentcore:GetResourceOauth2Token",
                "bedrock-agentcore:CompleteResourceTokenAuth",
            ],
            resources=[
                f"arn:aws:bedrock-agentcore:{region}:{acct}:workload-identity-directory/default",
                f"arn:aws:bedrock-agentcore:{region}:{acct}:workload-identity-directory/default/workload-identity/*",
                f"arn:aws:bedrock-agentcore:{region}:{acct}:token-vault/default",
                f"arn:aws:bedrock-agentcore:{region}:{acct}:token-vault/default/*",
            ],
        ))
        role.add_to_policy(iam.PolicyStatement(
            sid="AgentCoreIdentitySecrets", actions=["secretsmanager:GetSecretValue"],
            resources=[f"arn:aws:secretsmanager:{region}:{acct}:secret:bedrock-agentcore-identity!default/oauth2/*"],
        ))
        # Session workspace: each runtime session can only touch workspace/<its own runtimeSessionId>/
        bucket_arn = f"arn:aws:s3:::{workspace_bucket_name}"
        role.add_to_policy(iam.PolicyStatement(
            sid="WorkspaceOwnSessionObjects",
            actions=["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
            resources=[f"{bucket_arn}/workspace/{SOURCE_SID}/*"],
            conditions={"StringLike": {"aws:AgentCoreRuntimeSourceArn": runtime_arn_pattern}},
        ))
        role.add_to_policy(iam.PolicyStatement(
            sid="WorkspaceListOwnSessionPrefix",
            actions=["s3:ListBucket"],
            resources=[bucket_arn],
            conditions={
                "StringLike": {"s3:prefix": [f"workspace/{SOURCE_SID}/*", f"workspace/{SOURCE_SID}/"],
                               "aws:AgentCoreRuntimeSourceArn": runtime_arn_pattern},
            },
        ))

        self.runtime = agentcore.Runtime(
            self, "Runtime",
            runtime_name=RUNTIME_NAME,
            description="muse-demo Strands agent",
            agent_runtime_artifact=agentcore.AgentRuntimeArtifact.from_asset(
                str(AGENT_DIR), platform=ecr_assets.Platform.LINUX_AMD64,
                exclude=["tests", "**/__pycache__", ".venv", "*.pyc", ".pytest_cache"],
            ),
            platform_version=agentcore.PlatformVersion.V2,
            execution_role=role,
            network_configuration=agentcore.RuntimeNetworkConfiguration.using_public_network(),
            authorizer_configuration=agentcore.RuntimeAuthorizerConfiguration.using_jwt(
                discovery_url, allowed_clients=[web_client_id]),
            request_header_configuration=agentcore.RequestHeaderConfiguration(
                allowlisted_headers=["Authorization", ID_TOKEN_HEADER]),
            environment_variables={
                "AWS_REGION": region,
                "MEMORY_ID": memory_id,
                "USER_TABLE": user_table_name,
                "USER_DATA_ROLE_ARN": user_data_role_arn,
                "WORKSPACE_BUCKET": workspace_bucket_name,
                "MODEL_ID": model_id,
                "KNOWLEDGE_BACKEND": knowledge_backend,
                "AWS_CONTEXT_ID": aws_context_id,
                "GOOGLE_PROVIDER_NAME": google_provider_name,
                "OAUTH_CALLBACK_URL": oauth_callback_url,
                "COGNITO_ISSUER": issuer_url,
                "COGNITO_CLIENT_ID": web_client_id,
            },
        )
        cfn: agentcore.CfnRuntime = self.runtime.node.default_child  # type: ignore[assignment]
        # CDK 2.279.0 has no typed property yet; CFN supports CpuConfigurations (V2 only, replacement on change).
        cfn.add_property_override("CpuConfigurations", [{"Architecture": "X86_64"}])
        self.execution_role = role

        CfnOutput(self, "RuntimeArn", value=self.runtime.agent_runtime_arn)
        CfnOutput(self, "RuntimeId", value=self.runtime.agent_runtime_id)
        CfnOutput(self, "ExecutionRoleArn", value=role.role_arn)
