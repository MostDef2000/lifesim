"""Real SQLite coverage for the read-only location object projection."""

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from app.api.app import create_app
from app.db.models import Location, Organization, User, World, WorldObject
from tests.helpers import auth_client
from tests.visual_memory.conftest import vm_env

__all__ = ["vm_env"]


@pytest.fixture
def projection(vm_env):
    env = vm_env
    with env.factory() as session:
        shop = Organization(world_id=env.world_id, location_id=env.loc_a_id,
                            type="shop", name="Shop")
        foreign = World(id="foreign-world", seed=1, start_real="0", config_sha256="")
        session.add_all([shop, foreign])
        session.flush()
        foreign_location = Location(world_id=foreign.id, type="shop", name="Foreign shop")
        session.add(foreign_location)
        session.flush()
        stock = WorldObject(world_id=env.world_id, location_id=env.loc_a_id,
                            owner_organization_id=shop.id, object_type="bread",
                            quantity=7, object_metadata='{"name":"Shelf bread"}')
        placed = WorldObject(world_id=env.world_id, location_id=env.loc_a_id,
                             owner_character_id=env.observer_id, object_type="shed",
                             quantity=1, appearance_version=3,
                             object_metadata=json.dumps({"name": "  My shed  ", "internal": True}))
        # The shared fixture's coat is carried; isolate this case to the placed object.
        session.delete(session.get(WorldObject, env.owned_coat_id))
        session.add_all([stock, placed])
        session.commit()
        app = create_app(env.settings, env.factory)
        owner = auth_client(app, env.settings, session.get(User, env.owner_user_id))
        stranger = auth_client(app, env.settings, session.get(User, env.other_user_id))
        yield owner, stranger, TestClient(app), foreign_location.id, stock, placed


def test_location_object_projection_visibility_and_shape(vm_env, projection):
    owner, stranger, _, _, stock, placed = projection
    path = f"/locations/{vm_env.loc_a_id}/objects"
    # Given public, org-owned, self-owned and foreign carried items at this location,
    # each reader gets only the applicable visual projection.
    for client, expected in (
        (owner, [vm_env.crate_id, stock.id, placed.id]),
        (stranger, [vm_env.crate_id, stock.id]),
    ):
        response = client.get(path)
        assert response.status_code == 200, response.text
        rows = response.json()
        assert [row["id"] for row in rows] == expected
        # #489 D11 re-anchor: a live voyage-crate row additionally carries
        # the public offer_crate projection; every other row keeps the
        # exact six-key shape.
        base_keys = {
            "id", "location_id", "object_type", "name", "visual_instance_id",
            "appearance_version",
        }
        for row in rows:
            assert set(row) in (base_keys, base_keys | {"offer_crate"})
            if "offer_crate" in row:
                assert row["offer_crate"]["object_id"] == row["id"]
                assert set(row["offer_crate"]) == {
                    "object_id", "visual_instance_id", "day", "version",
                    "phase", "placement", "holder_id", "deadline", "state",
                }
        assert rows[1]["name"] == "Shelf bread"
        if client is owner:
            assert rows[-1] == {
                "id": placed.id, "location_id": vm_env.loc_a_id, "object_type": "shed",
                "name": "My shed", "visual_instance_id": placed.visual_instance_id,
                "appearance_version": 3,
            }


def test_location_objects_are_authenticated_world_scoped_and_read_only(vm_env, projection):
    owner, _, anon, foreign_id, _, _ = projection
    path = f"/locations/{vm_env.loc_a_id}/objects"
    assert anon.get(path).status_code == 401
    assert owner.get(f"/locations/{foreign_id}/objects").status_code == 404
    assert owner.post(path, json={}).status_code == 405

    queries = []

    def record(conn, cursor, statement, parameters, context, executemany):
        queries.append(statement)

    event.listen(vm_env.engine, "before_cursor_execute", record)
    try:
        assert owner.get(path).status_code == 200
    finally:
        event.remove(vm_env.engine, "before_cursor_execute", record)
    assert queries and all(sql.lstrip().upper().startswith("SELECT ") for sql in queries), queries
