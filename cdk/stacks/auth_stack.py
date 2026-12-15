"""AuthStack: Cognito user pool (admin-create only), web client (PKCE), Pre Token Generation V2, IAM OIDC provider."""
from pathlib import Path

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from constructs import Construct

LAMBDA_DIR = Path(__file__).resolve().parent.parent / "lambdas" / "pre_token"


class AuthStack(Stack):
    def __init__(self, scope: Construct, cid: str, *, domain_prefix: str, cf_domain: str | None, **kw) -> None:
        super().__init__(scope, cid, **kw)

        self.user_pool = cognito.UserPool(
            self, "UserPool",
            user_pool_name="muse-demo-users",
            self_sign_up_enabled=False,  # admin create only (scripts/create_demo_users.py)
            feature_plan=cognito.FeaturePlan.ESSENTIALS,
            sign_in_aliases=cognito.SignInAliases(email=True),
            auto_verify=cognito.AutoVerifiedAttrs(email=True),
            standard_attributes=cognito.StandardAttributes(email=cognito.StandardAttribute(required=True, mutable=True)),
            custom_attributes={"actor_id": cognito.StringAttribute(min_len=36, max_len=36, mutable=False)},
            password_policy=cognito.PasswordPolicy(
                min_length=12, require_digits=True, require_lowercase=True, require_uppercase=True, require_symbols=True,
            ),
            account_recovery=cognito.AccountRecovery.NONE,
            removal_policy=RemovalPolicy.DESTROY,
        )

        pre_token = lambda_.Function(
            self, "PreTokenGen",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="index.handler",
            code=lambda_.Code.from_asset(str(LAMBDA_DIR)),
            timeout=Duration.seconds(5),
            memory_size=128,
            log_group=logs.LogGroup(self, "PreTokenGenLogs", retention=logs.RetentionDays.ONE_MONTH,
                                    removal_policy=RemovalPolicy.DESTROY),
            description="muse-demo: add actorId session-tag claim (ID token) and actor_id (access token)",
        )
        self.user_pool.add_trigger(
            cognito.UserPoolOperation.PRE_TOKEN_GENERATION_CONFIG, pre_token, cognito.LambdaVersion.V2_0
        )

        self.domain = self.user_pool.add_domain(
            "Domain",
            cognito_domain=cognito.CognitoDomainOptions(domain_prefix=domain_prefix),
            managed_login_version=cognito.ManagedLoginVersion.NEWER_MANAGED_LOGIN,
        )

        # Callback needs the CloudFront domain, which only exists after WebStack is deployed.
        # Phase 1 uses a placeholder; deploy.sh re-deploys with -c / deployed-outputs.json cfDomain (see README).
        if cf_domain:
            callbacks, logouts = [f"https://{cf_domain}/oauth2/callback"], [f"https://{cf_domain}/"]
        else:
            callbacks, logouts = ["https://localhost/oauth2/callback"], ["https://localhost/"]

        self.web_client = self.user_pool.add_client(
            "WebClient",
            user_pool_client_name="web",
            generate_secret=False,
            auth_flows=cognito.AuthFlow(admin_user_password=True),  # + ALLOW_REFRESH_TOKEN_AUTH (always added by CDK)
            o_auth=cognito.OAuthSettings(
                flows=cognito.OAuthFlows(authorization_code_grant=True),
                scopes=[cognito.OAuthScope.OPENID, cognito.OAuthScope.EMAIL, cognito.OAuthScope.PROFILE],
                callback_urls=callbacks,
                logout_urls=logouts,
            ),
            supported_identity_providers=[cognito.UserPoolClientIdentityProvider.COGNITO],
            access_token_validity=Duration.minutes(15),
            id_token_validity=Duration.minutes(15),
            refresh_token_validity=Duration.days(1),
            prevent_user_existence_errors=True,
            enable_token_revocation=True,
            # custom:actor_id is immutable; clients may read but never write it.
            write_attributes=cognito.ClientAttributes().with_standard_attributes(email=True),
        )

        # Managed Login (v2) needs a branding style per client, otherwise the hosted pages show an error.
        cognito.CfnManagedLoginBranding(
            self, "ManagedLoginBranding",
            user_pool_id=self.user_pool.user_pool_id,
            client_id=self.web_client.user_pool_client_id,
            use_cognito_provided_values=True,
        )

        # IAM OIDC provider for the pool issuer -> AssumeRoleWithWebIdentity with Cognito-signed actorId tag.
        self.oidc_provider = iam.OidcProviderNative(
            self, "CognitoOidc",
            url=self.user_pool.user_pool_provider_url,
            client_ids=[self.web_client.user_pool_client_id],
        )

        self.cognito_domain_host = f"{domain_prefix}.auth.{self.region}.amazoncognito.com"
        self.discovery_url = f"{self.user_pool.user_pool_provider_url}/.well-known/openid-configuration"

        CfnOutput(self, "UserPoolId", value=self.user_pool.user_pool_id)
        CfnOutput(self, "WebClientId", value=self.web_client.user_pool_client_id)
        CfnOutput(self, "CognitoDomain", value=self.cognito_domain_host)
        CfnOutput(self, "IssuerUrl", value=self.user_pool.user_pool_provider_url)
        CfnOutput(self, "OidcProviderArn", value=self.oidc_provider.oidc_provider_arn)
