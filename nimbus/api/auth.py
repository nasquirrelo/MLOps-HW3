
import os
import secrets

from fastapi import Header, HTTPException

from nimbus.storage.db import connect


def get_identity(
    authorization: str | None = Header(default=None),
):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail="Authorization required",
        )

    token = authorization[7:]
    user_id = None

    for name in ["alice", "anton", "olga", "boris"]:
        expected = os.environ.get(f"TOKEN_{name.upper()}")
        if expected and secrets.compare_digest(
            token.encode(), expected.encode()
        ):
            user_id = name
            break

    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid token",
        )

    with connect() as conn:
        identity = conn.execute(
            """
            SELECT user_id, tenant_id, role
            FROM domain.identities
            WHERE user_id = %s
            """,
            (user_id,),
        ).fetchone()

    if identity is None:
        raise HTTPException(
            status_code=401,
            detail="Unknown user",
        )

    return identity
