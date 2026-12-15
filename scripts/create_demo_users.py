#!/usr/bin/env python3
"""Create the demo users alice@example.com / bob@example.com (admin-create only; self sign-up is disabled).

Each user gets a random UUID custom:actor_id (immutable) and a generated password that is printed ONCE and
stored nowhere else. Existing users are left alone unless --reset-password is given (new password printed).
"""
import argparse
import secrets
import string
import uuid

import boto3

from stack_outputs import REGION, get_outputs, require

DEMO_USERS = ["alice@example.com", "bob@example.com"]


def gen_password(n: int = 20) -> str:
    alphabet = string.ascii_letters + string.digits + "!@#%^*-_=+"
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(n))
        if (any(c.islower() for c in pw) and any(c.isupper() for c in pw) and any(c.isdigit() for c in pw)
                and any(not c.isalnum() for c in pw)):
            return pw


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset-password", action="store_true", help="set a new password for existing users")
    ap.add_argument("--users", nargs="*", default=DEMO_USERS)
    args = ap.parse_args()

    (pool_id,) = require(get_outputs(), "UserPoolId")
    idp = boto3.client("cognito-idp", region_name=REGION)
    for email in args.users:
        try:
            u = idp.admin_get_user(UserPoolId=pool_id, Username=email)
            actor = next((a["Value"] for a in u["UserAttributes"] if a["Name"] == "custom:actor_id"), None)
            if not args.reset_password:
                print(f"{email}: exists (actor_id={actor}); use --reset-password to issue a new password")
                continue
        except idp.exceptions.UserNotFoundException:
            actor = str(uuid.uuid4())
            idp.admin_create_user(
                UserPoolId=pool_id, Username=email, MessageAction="SUPPRESS",
                UserAttributes=[
                    {"Name": "email", "Value": email},
                    {"Name": "email_verified", "Value": "true"},
                    {"Name": "custom:actor_id", "Value": actor},
                ],
            )
        pw = gen_password()
        idp.admin_set_user_password(UserPoolId=pool_id, Username=email, Password=pw, Permanent=True)
        print(f"{email}: actor_id={actor} password={pw}   <- shown once, not stored")


if __name__ == "__main__":
    main()
