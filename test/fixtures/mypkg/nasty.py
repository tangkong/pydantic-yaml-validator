import os, time
from pydantic import BaseModel, field_validator

class Slow(BaseModel):
    x: int
    @field_validator("x")
    @classmethod
    def slow(cls, v):
        time.sleep(5)
        return v

class Crash(BaseModel):
    x: int
    @field_validator("x")
    @classmethod
    def crash(cls, v):
        os._exit(3)

class Noisy(BaseModel):
    x: int
    @field_validator("x")
    @classmethod
    def noisy(cls, v):
        print("debug print from user code")
        return v
