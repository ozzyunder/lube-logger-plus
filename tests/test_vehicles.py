import asyncio

import pytest
from fastapi import HTTPException

from fuelwise import app as A
from fuelwise.config import Config
from fuelwise.db import DB


class FakeLL:
    def __init__(self):
        self.vs = [{"id": 1, "year": 2013, "make": "Toyota", "model": "Prado"}]
        self.added = []

    async def vehicles(self):
        return list(self.vs)

    async def add_vehicle(self, v):
        self.added.append(v)
        self.vs.append({"id": 7, **v})
        return {"success": True}


def test_add_vehicle_creates_in_lubelogger_and_settings(tmp_path):
    A.S.db, A.S.cfg, A.S.cache, A.S.ll = DB(str(tmp_path / "t.db")), Config(timezone="Australia/Sydney"), {}, FakeLL()
    r = asyncio.run(A.add_vehicle(A.NewVehicleIn(year=2019, make="Mazda", model="CX-5", plate="abc12d",
                                                  fuel="petrol", tank_litres=58, consumption_guess=8.5)))
    assert r["id"] == 7 and A.S.ll.added[0]["fuelType"] == "Gasoline" and A.S.ll.added[0]["licensePlate"] == "ABC12D"
    s = A.vsettings(7)
    assert s["tank_litres"] == 58 and s["fuels"] == "U91,E10" and s["consumption_guess"] == 8.5 and s["mass_kg"] == 1500
    with pytest.raises(HTTPException):
        asyncio.run(A.add_vehicle(A.NewVehicleIn(year=2019, make="X", model="Y", fuel="lpg", tank_litres=50)))
