import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("JSII_RUNTIME_PACKAGE_CACHE", "disabled")
os.environ.setdefault("CDK_DEFAULT_ACCOUNT", "111122223333")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(scope="session")
def stacks():
    import aws_cdk as cdk
    from stacks.app_builder import build

    app = cdk.App()
    return build(app, outputs={}, write_edge=False)


@pytest.fixture(scope="session")
def templates(stacks):
    from aws_cdk.assertions import Template

    return {k: Template.from_stack(v) for k, v in stacks.items() if k != "edge_config"}
