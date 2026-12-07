import os
from pathlib import Path
from pydantic import BaseModel, field_validator

class Study(BaseModel):
    pattern: str

    @field_validator("pattern")
    @classmethod
    def pattern_exists(cls, v: str) -> str:
        # same shape as the user's failure: expandvars leaves unset vars as literal text
        p = Path(os.path.expandvars(v)).resolve()
        p.read_text()  # FileNotFoundError when $DATA_ROOT is not set
        return v
