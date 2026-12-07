from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Optimizer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Literal["adam", "sgd"]
    lr: float

    @field_validator("lr")
    @classmethod
    def lr_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("lr must be positive")
        return v


class MLPSurrogate(BaseModel):
    kind: Literal["mlp"]
    hidden: list[int]

    @field_validator("hidden")
    @classmethod
    def widths_ok(cls, v: list[int]) -> list[int]:
        assert all(w % 8 == 0 for w in v), "hidden widths must be multiples of 8"
        return v


class GPSurrogate(BaseModel):
    kind: Literal["gp"]
    kernel: str


class TrainConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_name: str = Field(alias="run-name")
    epochs: int
    batch_size: int
    optimizer: Optimizer
    surrogate: Annotated[Union[MLPSurrogate, GPSurrogate], Field(discriminator="kind")]
    inputs: list[str]

    @model_validator(mode="after")
    def batch_fits(self):
        if self.batch_size > 4096:
            raise ValueError("batch_size larger than 4096 will not fit on one GPU")
        if self.run_name == "boom":
            raise TypeError("validator bug: unexpected type")
        return self
