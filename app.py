#!/usr/bin/env python3
import os

import aws_cdk as cdk

import sys

from cobraya.cobraya_stack import CobraYaStack, TitularFaltante, titular_obligatorio


app = cdk.App()
try:
    titular_obligatorio(app)  # sin titular no se sintetiza ni se despliega
except TitularFaltante as e:
    sys.exit(f"ERROR: {e}")
CobraYaStack(
    app, "CobraYaStack",
    # Cuenta: la de tus credenciales de AWS. Región: siempre us-east-2 (Ohio).
    env=cdk.Environment(account=os.getenv("CDK_DEFAULT_ACCOUNT"), region="us-east-2"),
)

app.synth()
