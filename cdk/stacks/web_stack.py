"""WebStack: private S3 static site (OAC) + CloudFront (+WAF, security headers) + Lambda@Edge auth on all behaviors.

/        -> S3 (web/ + generated config.js)
/api/*   -> AgentCore Runtime HTTPS endpoint (edge rewrites /api/invoke -> /runtimes/<arn>/invocations)
/oauth2/callback, /logout -> answered by the edge function itself (default behavior)
"""
import json
from pathlib import Path

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_cloudfront as cf
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3_deployment as s3d
from constructs import Construct

ROOT = Path(__file__).resolve().parent.parent.parent
EDGE_DIST = ROOT / "edge" / "dist"
WEB_DIR = ROOT / "web"

CSP = "default-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'"


class WebStack(Stack):
    def __init__(self, scope: Construct, cid: str, *, web_acl_arn: str, agentcore_host: str, **kw) -> None:
        super().__init__(scope, cid, **kw)

        site_bucket = s3.Bucket(
            self, "SiteBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            object_ownership=s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
        )

        # Lambda@Edge: no env vars allowed -> config.json is baked into the asset by app.py at synth time.
        edge_fn = cf.experimental.EdgeFunction(
            self, "EdgeAuth",
            runtime=lambda_.Runtime.NODEJS_20_X,
            handler="index.handler",
            code=lambda_.Code.from_asset(str(EDGE_DIST)),
            memory_size=128,
            timeout=Duration.seconds(5),  # viewer-request max
            description="muse-demo viewer-request auth (Cognito PKCE, token cookies, AgentCore proxy)",
        )
        edge_lambdas = [cf.EdgeLambda(function_version=edge_fn.current_version,
                                      event_type=cf.LambdaEdgeEventType.VIEWER_REQUEST)]

        headers_policy = cf.ResponseHeadersPolicy(
            self, "SecurityHeaders",
            comment="muse-demo security headers",
            security_headers_behavior=cf.ResponseSecurityHeadersBehavior(
                content_security_policy=cf.ResponseHeadersContentSecurityPolicy(
                    content_security_policy=CSP, override=True),
                content_type_options=cf.ResponseHeadersContentTypeOptions(override=True),
                frame_options=cf.ResponseHeadersFrameOptions(frame_option=cf.HeadersFrameOption.DENY, override=True),
                referrer_policy=cf.ResponseHeadersReferrerPolicy(
                    referrer_policy=cf.HeadersReferrerPolicy.STRICT_ORIGIN_WHEN_CROSS_ORIGIN, override=True),
                strict_transport_security=cf.ResponseHeadersStrictTransportSecurity(
                    access_control_max_age=Duration.days(365), include_subdomains=True, override=True),
            ),
        )

        agent_origin = origins.HttpOrigin(
            agentcore_host,
            protocol_policy=cf.OriginProtocolPolicy.HTTPS_ONLY,
            origin_ssl_protocols=[cf.OriginSslPolicy.TLS_V1_2],
            read_timeout=Duration.seconds(60),     # SSE: max without a quota increase
            keepalive_timeout=Duration.seconds(60),
        )

        self.distribution = cf.Distribution(
            self, "Distribution",
            comment="muse-demo",
            default_root_object="index.html",
            minimum_protocol_version=cf.SecurityPolicyProtocol.TLS_V1_2_2021,
            http_version=cf.HttpVersion.HTTP2_AND_3,
            price_class=cf.PriceClass.PRICE_CLASS_200,
            web_acl_id=web_acl_arn,
            default_behavior=cf.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(site_bucket),
                viewer_protocol_policy=cf.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                allowed_methods=cf.AllowedMethods.ALLOW_GET_HEAD,
                cache_policy=cf.CachePolicy.CACHING_OPTIMIZED,
                response_headers_policy=headers_policy,
                edge_lambdas=edge_lambdas,
            ),
            additional_behaviors={
                "/api/*": cf.BehaviorOptions(
                    origin=agent_origin,
                    viewer_protocol_policy=cf.ViewerProtocolPolicy.HTTPS_ONLY,
                    allowed_methods=cf.AllowedMethods.ALLOW_ALL,  # edge function rejects everything but POST
                    cache_policy=cf.CachePolicy.CACHING_DISABLED,
                    origin_request_policy=cf.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
                    response_headers_policy=headers_policy,
                    compress=False,  # keep SSE unbuffered
                    edge_lambdas=edge_lambdas,
                ),
            },
        )

        # Non-secret browser config (same-origin API; tokens never reach JS).
        config_js = "// Generated by cdk (WebStack). Do not put secrets here.\nwindow.MUSE_CONFIG = " + json.dumps(
            {"apiPath": "/api/invoke", "logoutPath": "/logout", "mock": False}) + ";\n"
        sources = [s3d.Source.data("config.js", config_js)]
        if WEB_DIR.is_dir():
            sources.insert(0, s3d.Source.asset(str(WEB_DIR), exclude=["config.js", "config.example.js",
                                                                       "screenshots", "screenshots/*", "*.md"]))
        s3d.BucketDeployment(
            self, "DeploySite",
            destination_bucket=site_bucket,
            sources=sources,
            distribution=self.distribution,
            distribution_paths=["/*"],
            prune=True,
            memory_limit=256,
            # no-cache = always revalidate (ETag); without it browsers heuristically cache app.js and keep
            # running an old frontend for a while after each deploy
            cache_control=[s3d.CacheControl.no_cache()],
        )

        CfnOutput(self, "DistributionDomainName", value=self.distribution.distribution_domain_name)
        CfnOutput(self, "DistributionId", value=self.distribution.distribution_id)
        CfnOutput(self, "SiteUrl", value=f"https://{self.distribution.distribution_domain_name}/")
        CfnOutput(self, "SiteBucketName", value=site_bucket.bucket_name)
