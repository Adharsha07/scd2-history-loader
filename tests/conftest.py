import pytest

from scd2.schema import connect


@pytest.fixture
def conn():
    c = connect()
    yield c
    c.close()


def row(cid, ts, name="Asha Okafor", email="asha@example.com", city="Austin", tier="gold", op="U"):
    return {"customer_id": str(cid), "name": name, "email": email, "city": city,
            "tier": tier, "updated_at": ts, "op": op}
