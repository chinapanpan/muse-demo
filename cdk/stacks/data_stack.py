"""DataStack: AgentCore Memory, DynamoDB MuseUserData, S3 workspace bucket, MuseUserDataRole (ABAC on actorId)."""
from aws_cdk import CfnJson, CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_bedrockagentcore as agentcore
from aws_cdk import aws_dynamodb as ddb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_s3 as s3
from constructs import Construct

from .constants import MEMORY_NAME, NAMESPACES, USER_TABLE_NAME

TAG = "${aws:PrincipalTag/actorId}"
OWN_TREE = f"/u/{TAG}/*"

EVENT_ACTIONS = [
    "bedrock-agentcore:CreateEvent",
    "bedrock-agentcore:ListEvents",
    "bedrock-agentcore:GetEvent",
    "bedrock-agentcore:DeleteEvent",
    "bedrock-agentcore:ListSessions",
]
RECORD_QUERY_ACTIONS = ["bedrock-agentcore:RetrieveMemoryRecords", "bedrock-agentcore:ListMemoryRecords"]
RECORD_ID_ACTIONS = [
    "bedrock-agentcore:GetMemoryRecord",
    "bedrock-agentcore:DeleteMemoryRecord",
    "bedrock-agentcore:BatchCreateMemoryRecords",
]
DDB_ACTIONS = [
    "dynamodb:GetItem", "dynamodb:BatchGetItem", "dynamodb:Query",
    "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem",
]


class DataStack(Stack):
    def __init__(self, scope: Construct, cid: str, *, user_pool_id: str, web_client_id: str,
                 oidc_provider_arn: str, **kw) -> None:
        super().__init__(scope, cid, **kw)

        # ---------------- AgentCore Memory (one shared resource, partitioned by actorId) ----------------
        self.memory = agentcore.Memory(
            self, "Memory",
            memory_name=MEMORY_NAME,
            description="muse-demo personal memory; every namespace is under /u/{actorId}/",
            expiration_duration=Duration.days(30),  # short-term event retention
            memory_strategies=[
                agentcore.MemoryStrategy.using_semantic(strategy_name="facts", namespaces=[NAMESPACES["facts"]]),
                agentcore.MemoryStrategy.using_user_preference(
                    strategy_name="preferences", namespaces=[NAMESPACES["preferences"]]),
                # Reflection config is required; its namespace must be a prefix of the episodic namespace.
                agentcore.MemoryStrategy.using_episodic(
                    strategy_name="episodes", namespaces=[NAMESPACES["episodes"]],
                    reflection_configuration=agentcore.EpisodicReflectionConfiguration(
                        namespaces=[NAMESPACES["reflections"]])),
            ],
        )

        # ---------------- DynamoDB profile / goals ----------------
        self.table = ddb.Table(
            self, "UserData",
            table_name=USER_TABLE_NAME,
            partition_key=ddb.Attribute(name="actor_id", type=ddb.AttributeType.STRING),
            sort_key=ddb.Attribute(name="item", type=ddb.AttributeType.STRING),
            time_to_live_attribute="ttl",  # memory delete tombstones (tomb#<recordId>) expire after 7d
            billing_mode=ddb.BillingMode.PAY_PER_REQUEST,
            encryption=ddb.TableEncryption.AWS_MANAGED,
            point_in_time_recovery_specification=ddb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True),
            removal_policy=RemovalPolicy.DESTROY,
            resource_policy=self._table_resource_policy(),
        )

        # ---------------- S3 session workspace ----------------
        self.workspace_bucket = s3.Bucket(
            self, "Workspace",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            object_ownership=s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
            lifecycle_rules=[s3.LifecycleRule(prefix="workspace/", expiration=Duration.days(30))],
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
        )

        # ---------------- MuseUserDataRole (per-user credentials via Cognito ID token) ----------------
        aud_key = CfnJson(self, "OidcAudKey", value={
            f"cognito-idp.{self.region}.amazonaws.com/{user_pool_id}:aud": web_client_id,
        })
        principal = iam.WebIdentityPrincipal(
            oidc_provider_arn, conditions={"StringEquals": aud_key}
        ).with_session_tags()  # adds sts:TagSession (actorId tag comes from the signed https://aws.amazon.com/tags claim)

        self.user_data_role = iam.Role(
            self, "UserDataRole",
            description="muse-demo per-user data role; access scoped by session tag actorId",
            assumed_by=principal,
            max_session_duration=Duration.hours(1),
        )
        mem_arn = self.memory.memory_arn
        statements = [
            iam.PolicyStatement(
                sid="EventsOwnActorOnly", actions=EVENT_ACTIONS, resources=[mem_arn],
                conditions={"StringEquals": {"bedrock-agentcore:actorId": TAG}}),
            iam.PolicyStatement(
                sid="RecordQueryOwnTreeByPath", actions=RECORD_QUERY_ACTIONS, resources=[mem_arn],
                conditions={"StringLike": {"bedrock-agentcore:namespacePath": OWN_TREE}}),
            iam.PolicyStatement(
                sid="RecordQueryOwnTreeByNamespace", actions=RECORD_QUERY_ACTIONS, resources=[mem_arn],
                conditions={"StringLike": {"bedrock-agentcore:namespace": OWN_TREE}}),
            iam.PolicyStatement(
                sid="RecordByIdOwnNamespace", actions=RECORD_ID_ACTIONS, resources=[mem_arn],
                conditions={"StringLike": {"bedrock-agentcore:namespace": OWN_TREE}}),
            # ---- Deny guards: StringEquals/StringLike on an absent key is false, but make it explicit ----
            iam.PolicyStatement(
                sid="DenyNoActorTag", effect=iam.Effect.DENY, actions=["bedrock-agentcore:*", "dynamodb:*"],
                resources=["*"], conditions={"Null": {"aws:PrincipalTag/actorId": "true"}}),
            iam.PolicyStatement(
                sid="DenyEventsWithoutActorId", effect=iam.Effect.DENY, actions=EVENT_ACTIONS,
                resources=["*"], conditions={"Null": {"bedrock-agentcore:actorId": "true"}}),
            iam.PolicyStatement(
                sid="DenyRecordQueryWithoutScope", effect=iam.Effect.DENY, actions=RECORD_QUERY_ACTIONS,
                resources=["*"], conditions={"Null": {
                    "bedrock-agentcore:namespace": "true", "bedrock-agentcore:namespacePath": "true"}}),
            iam.PolicyStatement(
                sid="DenyRecordByIdWithoutNamespace", effect=iam.Effect.DENY, actions=RECORD_ID_ACTIONS,
                resources=["*"], conditions={"Null": {"bedrock-agentcore:namespace": "true"}}),
            iam.PolicyStatement(
                sid="DenyEnumerationAndAdmin", effect=iam.Effect.DENY,
                actions=["bedrock-agentcore:ListActors", "bedrock-agentcore:StartMemoryExtractionJob",
                         "bedrock-agentcore-control:*"],
                resources=["*"]),
            # ---- DynamoDB: only items whose partition key == own actorId ----
            iam.PolicyStatement(
                sid="DdbOwnItemsOnly", actions=DDB_ACTIONS, resources=[self.table.table_arn],
                conditions={"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": [TAG]}}),
            iam.PolicyStatement(
                sid="DenyDdbWithoutLeadingKey", effect=iam.Effect.DENY, actions=DDB_ACTIONS,
                resources=[self.table.table_arn], conditions={"Null": {"dynamodb:LeadingKeys": "true"}}),
        ]
        iam.Policy(self, "UserDataPolicy", roles=[self.user_data_role], statements=statements)

        CfnOutput(self, "MemoryId", value=self.memory.memory_id)
        CfnOutput(self, "MemoryArn", value=self.memory.memory_arn)
        CfnOutput(self, "UserTableName", value=self.table.table_name)
        CfnOutput(self, "WorkspaceBucketName", value=self.workspace_bucket.bucket_name)
        CfnOutput(self, "UserDataRoleArn", value=self.user_data_role.role_arn)

    def _table_resource_policy(self) -> iam.PolicyDocument:
        """Resource-side guardrails on MuseUserData (identity policy on MuseUserDataRole is the primary control).
        1) The Runtime execution role may never touch the table (it holds no user identity).
        2) Any principal carrying an actorId session tag may only use its own partition, and never Scan.
        Deny-only: same-account Allows come from identity policies; an explicit Deny here always wins."""
        acct, region = Stack.of(self).account, Stack.of(self).region
        table_arns = [f"arn:aws:dynamodb:{region}:{acct}:table/{USER_TABLE_NAME}",
                      f"arn:aws:dynamodb:{region}:{acct}:table/{USER_TABLE_NAME}/*"]
        exec_role_pattern = f"arn:aws:iam::{acct}:role/MuseRuntime-ExecutionRole*"
        exec_session_pattern = f"arn:aws:sts::{acct}:assumed-role/MuseRuntime-ExecutionRole*"
        anyone = [iam.AnyPrincipal()]
        return iam.PolicyDocument(statements=[
            iam.PolicyStatement(
                sid="DenyRuntimeExecutionRole", effect=iam.Effect.DENY, principals=anyone,
                actions=["dynamodb:*"], resources=table_arns,
                conditions={"ArnLike": {"aws:PrincipalArn": [exec_role_pattern, exec_session_pattern]}}),
            iam.PolicyStatement(
                sid="DenyOtherUsersPartitions", effect=iam.Effect.DENY, principals=anyone,
                actions=DDB_ACTIONS, resources=table_arns,
                conditions={"Null": {"aws:PrincipalTag/actorId": "false"},
                            "ForAnyValue:StringNotEquals": {"dynamodb:LeadingKeys": [TAG]}}),
            iam.PolicyStatement(
                sid="DenyScanForUserSessions", effect=iam.Effect.DENY, principals=anyone,
                actions=["dynamodb:Scan", "dynamodb:PartiQLSelect", "dynamodb:ExportTableToPointInTime"],
                resources=table_arns, conditions={"Null": {"aws:PrincipalTag/actorId": "false"}}),
        ])

