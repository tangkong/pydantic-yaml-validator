"""Model covering the shapes type highlighting, hover and go-to-definition have to walk."""
import enum
from typing import Literal, Optional, Union

from pydantic import BaseModel, Field


class Color(enum.Enum):
    red = "red"
    blue = "blue"


class Tagged(BaseModel):
    tag: str = ""


class Inner(Tagged):
    """A nested model."""

    flag: bool
    note: Optional[str] = None


class A(BaseModel):
    x: int
    a_only: str


class B(BaseModel):
    x: str
    b_only: float


class Typed(BaseModel):
    name: str
    count: int = Field(ge=0, description="How many.")
    ratio: float
    version: str  # YAML reads `1` as an int, but the model says str
    either: Union[int, str]
    maybe: Optional[float] = None
    color: Color
    mode: Literal["fast", "slow"]
    pair: tuple[int, str]
    weights: dict[str, float]
    inner: Inner
    items: list[Inner]
    text: str
    anything: object = None
    ab: Optional[Union[A, B]] = None


class Modes(BaseModel):
    modes: list[Optional[Literal["fast", "slow"]]]
