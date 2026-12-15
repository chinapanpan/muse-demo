"""WafStack (us-east-1): WebACL scope CLOUDFRONT with managed rules + per-IP rate limit."""
from aws_cdk import CfnOutput, Stack
from aws_cdk import aws_wafv2 as waf
from constructs import Construct


def _vis(name: str) -> waf.CfnWebACL.VisibilityConfigProperty:
    return waf.CfnWebACL.VisibilityConfigProperty(
        cloud_watch_metrics_enabled=True, metric_name=name, sampled_requests_enabled=True)


def _managed(name: str, priority: int) -> waf.CfnWebACL.RuleProperty:
    return waf.CfnWebACL.RuleProperty(
        name=name, priority=priority,
        override_action=waf.CfnWebACL.OverrideActionProperty(none={}),
        statement=waf.CfnWebACL.StatementProperty(
            managed_rule_group_statement=waf.CfnWebACL.ManagedRuleGroupStatementProperty(vendor_name="AWS", name=name)),
        visibility_config=_vis(name),
    )


class WafStack(Stack):
    def __init__(self, scope: Construct, cid: str, **kw) -> None:
        super().__init__(scope, cid, **kw)
        acl = waf.CfnWebACL(
            self, "WebAcl",
            name="muse-demo-cf",
            scope="CLOUDFRONT",
            default_action=waf.CfnWebACL.DefaultActionProperty(allow={}),
            visibility_config=_vis("muse-demo-cf"),
            rules=[
                waf.CfnWebACL.RuleProperty(
                    name="RateLimitPerIp", priority=0,
                    action=waf.CfnWebACL.RuleActionProperty(block={}),
                    statement=waf.CfnWebACL.StatementProperty(
                        rate_based_statement=waf.CfnWebACL.RateBasedStatementProperty(
                            limit=300, aggregate_key_type="IP", evaluation_window_sec=300)),
                    visibility_config=_vis("RateLimitPerIp"),
                ),
                _managed("AWSManagedRulesAmazonIpReputationList", 1),
                _managed("AWSManagedRulesKnownBadInputsRuleSet", 2),
                _managed("AWSManagedRulesCommonRuleSet", 3),
            ],
        )
        self.web_acl_arn = acl.attr_arn
        CfnOutput(self, "WebAclArn", value=acl.attr_arn)
