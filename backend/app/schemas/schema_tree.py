from typing import Optional

from pydantic import Field

from app.plugin_system.core_data_schemas import SchemaTreeCreate
from app.validators import EscapedStr


class SchemaTreeCreateRequest(SchemaTreeCreate):
    # Core-only request field for POST /schemas/from-tree: the SDK DTO
    # SchemaTreeCreate (plugin API 1.0.0) stays unchanged, so plugins keep the
    # name-derived key generator. Blank means "derive it from the name".
    keygen: Optional[EscapedStr] = Field(default=None, max_length=100)
