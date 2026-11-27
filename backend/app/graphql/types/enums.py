import strawberry
from enum import Enum


@strawberry.enum
class AttributeTypeDataType(Enum):
    DOUBLE = "DOUBLE"
    INTEGER = "INTEGER"
    BOOLEAN = "BOOLEAN"
    TEXT = "TEXT"
    DATETIME = "DATETIME"
    JSON = "JSON"
    STATUS = "STATUS"
    VERSION = "VERSION"
    GROUP = "GROUP"
    USER = "USER"
    JIRA = "JIRA"
    CONFLUENCE = "CONFLUENCE"
    REFERENCE = "REFERENCE"
    SELECT = "SELECT"
    URL = "URL"
    EMAIL = "EMAIL"
    TEXTAREA = "TEXTAREA"


@strawberry.enum
class StatusCategory(Enum):
    ACTIVE = "ACTIVE"
    PENDING = "PENDING"
    INACTIVE = "INACTIVE"


@strawberry.enum
class SortDirection(Enum):
    """Direction of one internal-GraphQL sort key (QRY-02).

    Upper case, like every other enum in this module, so the generated SDL
    sits next to the existing enums without a casing exception. The resolver
    lower-cases ``.value`` before handing it to ``resolve_sort``, which is the
    same ``asc``/``desc`` spelling REST uses.
    """

    ASC = "ASC"
    DESC = "DESC"
