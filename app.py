#!/usr/bin/env python3
import os

import aws_cdk as cdk

from cobraya.cobraya_stack import CobraYaStack


app = cdk.App()
CobraYaStack(
    app, "CobraYaStack",
    # Cuenta: la de tus credenciales de AWS. Región: siempre us-east-2 (Ohio).
    env=cdk.Environment(account=os.getenv("CDK_DEFAULT_ACCOUNT"), region="us-east-2"),
)

app.synth()
