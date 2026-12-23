from pydantic import BaseModel, ConfigDict, Field
from decimal import Decimal


class Coordinates(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class OrderCreate(BaseModel):
    restaurant_id: str
    total: Decimal = Field(gt=0, le=100000, max_digits=10, decimal_places=2)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    delivery: Coordinates


class StatusChange(BaseModel):
    status: str


class LocationPing(Coordinates):
    heading: float | None = Field(default=None, ge=0, lt=360)


class SupportAsk(BaseModel):
    order_id: str = Field(pattern=(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                                  r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"))
    question: str = Field(min_length=3, max_length=1000)


class EvalActors(BaseModel):
    riders: int = Field(ge=0, le=500)
    restaurants: int = Field(ge=0, le=500)
    customers: int = Field(ge=0, le=500)
    near: Coordinates
    rider_capacity: int = Field(default=2, ge=1, le=20)


class OrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    status: str
    total: float

