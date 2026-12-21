from __future__ import annotations

import asyncio
import json
import os
import re
import time
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from enum import Enum
from types import UnionType
from typing import (
    Annotated,
    Any,
    Generic,
    Literal,
    TypeVar,
    Union,
    get_args,
    get_origin,
)

from loguru import logger
from pydantic import BaseModel, TypeAdapter, model_validator
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.sql import text

from lnbits.settings import settings

POSTGRES = "POSTGRES"
COCKROACH = "COCKROACH"
SQLITE = "SQLITE"

DateTrunc = Literal["hour", "day", "month"]
sqlite_formats = {
    "hour": "%Y-%m-%d %H:00:00",
    "day": "%Y-%m-%d 00:00:00",
    "month": "%Y-%m-01 00:00:00",
}

if settings.lnbits_database_url:
    database_uri = settings.lnbits_database_url
    if database_uri.startswith("cockroachdb://"):
        DB_TYPE = COCKROACH
    else:
        if not database_uri.startswith("postgres://"):
            raise ValueError(
                "Please use the 'postgres://...' format for the database URL."
            )
        DB_TYPE = POSTGRES

else:
    if not os.path.isdir(settings.lnbits_data_folder):
        os.mkdir(settings.lnbits_data_folder)
        logger.info(f"Created {settings.lnbits_data_folder}")
    DB_TYPE = SQLITE


def compat_timestamp_placeholder(key: str):
    if DB_TYPE == POSTGRES:
        return f"to_timestamp(:{key})"
    elif DB_TYPE == COCKROACH:
        return f"cast(:{key} AS timestamp)"
    else:
        return f":{key}"


class Compat:
    type: str | None = "<inherited>"
    schema: str | None = "<inherited>"

    def interval_seconds(self, seconds: int) -> str:
        if self.type in {POSTGRES, COCKROACH}:
            return f"interval '{seconds} seconds'"
        elif self.type == SQLITE:
            return f"{seconds}"
        return "<nothing>"

    def datetime_to_timestamp(self, date: datetime):
        if self.type in {POSTGRES, COCKROACH}:
            return date.strftime("%Y-%m-%d %H:%M:%S")
        elif self.type == SQLITE:
            return time.mktime(date.timetuple())
        return "<nothing>"

    def datetime_grouping(self, group: DateTrunc):
        if self.type in {POSTGRES, COCKROACH}:
            return f"date_trunc('{group}', time)"
        elif self.type == SQLITE:
            return (
                "CAST (strftime('%s',datetime(strftime("
                f"'{sqlite_formats[group]}'"
                ", time, 'unixepoch'))) AS INT)"
            )

        return "<bad grouping>"

    @property
    def timestamp_now(self) -> str:
        if self.type in {POSTGRES, COCKROACH}:
            return "now()"
        elif self.type == SQLITE:
            return "(strftime('%s', 'now'))"
        return "<nothing>"

    @property
    def timestamp_column_default(self) -> str:
        if self.type in {POSTGRES, COCKROACH}:
            return self.timestamp_now
        return "NULL"

    @property
    def serial_primary_key(self) -> str:
        if self.type in {POSTGRES, COCKROACH}:
            return "SERIAL PRIMARY KEY"
        elif self.type == SQLITE:
            return "INTEGER PRIMARY KEY AUTOINCREMENT"
        return "<nothing>"

    @property
    def references_schema(self) -> str:
        if self.type in {POSTGRES, COCKROACH}:
            return f"{self.schema}."
        elif self.type == SQLITE:
            return ""
        return "<nothing>"

    @property
    def big_int(self) -> str:
        if self.type in {POSTGRES}:
            return "BIGINT"
        return "INT"

    @property
    def blob(self) -> str:
        if self.type in {POSTGRES}:
            return "BYTEA"
        return "BLOB"

    def timestamp_placeholder(self, key: str) -> str:
        return compat_timestamp_placeholder(key)


class Connection(Compat):
    def __init__(
        self, conn: AsyncConnection, typ, name, schema, *, auto_commit: bool = True
    ):
        self.conn = conn
        self.type = typ
        self.name = name
        self.schema = schema
        self._auto_commit = auto_commit

    def rewrite_query(self, query) -> str:
        if self.type in {POSTGRES, COCKROACH}:
            query = query.replace("%", "%%")
            query = query.replace("?", "%s")
        return query

    def rewrite_values(self, values: dict) -> dict:
        # strip html
        clean_regex = re.compile("<.*?>|&([a-z0-9]+|#[0-9]{1,6}|#x[0-9a-f]{1,6});")
        clean_values: dict = {}
        for key, raw_value in values.items():
            if isinstance(raw_value, str):
                clean_values[key] = re.sub(clean_regex, "", raw_value)
            elif isinstance(raw_value, datetime):
                ts = raw_value.timestamp()
                clean_values[key] = ts
            else:
                clean_values[key] = raw_value
        return clean_values

    async def fetchall(
        self,
        query: str,
        values: dict | None = None,
        model: type[TModel] | None = None,
    ) -> list[TModel]:
        params = self.rewrite_values(values) if values else {}
        result = await self.conn.execute(text(self.rewrite_query(query)), params)
        row = result.mappings().all()
        result.close()
        if not row:
            return []
        if model:
            return [dict_to_model(r, model) for r in row]
        return row

    async def fetchone(
        self,
        query: str,
        values: dict | None = None,
        model: type[TModel] | None = None,
    ) -> TModel:
        params = self.rewrite_values(values) if values else {}
        result = await self.conn.execute(text(self.rewrite_query(query)), params)
        row = result.mappings().first()
        result.close()
        if model and row:
            return dict_to_model(row, model)
        return row

    async def table_has_column(self, table: str, column: str) -> bool:
        """Check an unqualified table name in this connection's schema."""
        if self.type == SQLITE:
            schema = self.schema or "main"
            query = """
                SELECT 1 FROM pragma_table_info(:table, :schema)
                WHERE name = :column
            """
        else:
            schema = self.schema or "public"
            query = """
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = :schema AND table_name = :table
                AND column_name = :column
            """
        values = {"schema": schema, "table": table, "column": column}
        return await self.fetchone(query, values) is not None

    async def update(
        self, table_name: str, model: BaseModel, where: str = "WHERE id = :id"
    ):
        await self.conn.execute(
            text(update_query(table_name, model, where)), model_to_dict(model)
        )
        if self._auto_commit:
            await self.conn.commit()

    async def insert(self, table_name: str, model: BaseModel):
        await self.conn.execute(
            text(insert_query(table_name, model)), model_to_dict(model)
        )
        if self._auto_commit:
            await self.conn.commit()

    async def fetch_page(
        self,
        query: str,
        where: list[str] | None = None,
        values: dict | None = None,
        filters: Filters | None = None,
        model: type[TModel] | None = None,
        group_by: list[str] | None = None,
        table_name: str | None = None,
    ) -> Page[TModel]:
        """
        Parameters:
            query: The main SQL query string to execute for data retrieval.
            where: list of additional WHERE clause conditions to filter results.
            values: dictionary of parameter values to be used in the SQL query.
            filters: object for advanced filtering, sorting, and pagination logic.
            model: pydantic model type to map query results into model instances.
            group_by: list of column names to group results by in the SQL query.
            table_name: if provided some optimisations can be applied.
        """

        if not filters:
            filters = Filters()

        if table_name:
            if not _valid_sql_name(table_name):
                raise ValueError(f"Invalid table name: '{table_name}'.")
            filters.set_table_name(table_name)

        clause = filters.where(where)
        parsed_values = filters.values(values)

        group_by_string = ""
        if group_by:
            for field in group_by:
                if not _valid_sql_name(field):
                    raise ValueError("Value for GROUP BY is invalid")
            group_by_string = f"GROUP BY {', '.join(group_by)}"

        rows = await self.fetchall(
            f"""
            {query}
            {clause}
            {group_by_string}
            {filters.order_by()}
            {filters.pagination()}
            """,
            self.rewrite_values(parsed_values),
            model,
        )
        if rows or filters.offset:
            # no need for extra query if no pagination is specified
            if filters.offset or filters.limit:
                if table_name and not group_by:
                    count_query = f"SELECT COUNT(*) as count FROM {table_name} {clause}"  # noqa: S608
                else:
                    count_query = f"""SELECT COUNT(*) as count
                    FROM (
                        {query}
                        {clause}
                        {group_by_string}
                    ) as count"""  # noqa: S608

                result = await self.execute(count_query, parsed_values)
                row = result.mappings().first()
                result.close()
                count = int(row.get("count", 0))
            else:
                count = len(rows)
        else:
            count = 0

        return Page(
            data=rows,
            total=count,
        )

    async def execute(self, query: str, values: dict | None = None):
        params = self.rewrite_values(values) if values else {}
        result = await self.conn.execute(text(self.rewrite_query(query)), params)
        if self._auto_commit:
            await self.conn.commit()
        return result


class Database(Compat):
    def __init__(self, db_name: str):
        self.name = db_name
        self.schema = self.name
        self.type = DB_TYPE

        if self.type == POSTGRES and settings.lnbits_database_url:
            database_uri = settings.lnbits_database_url.replace(
                "postgres://", "postgresql+asyncpg://"
            )
        elif self.type == COCKROACH and settings.lnbits_database_url:
            database_uri = settings.lnbits_database_url.replace(
                "cockroachdb://", "cockroachdb+asyncpg://"
            )
        else:
            self.path = os.path.join(
                settings.lnbits_data_folder, f"{self.name}.sqlite3"
            )
            database_uri = f"sqlite+aiosqlite:///{self.path}"

        if self.name.startswith("ext_"):
            self.schema = self.name[4:]
        else:
            self.schema = None

        self.engine: AsyncEngine = create_async_engine(
            database_uri, echo=settings.debug_database
        )
        self.lock = asyncio.Lock()
        logger.trace(f"database {self.type} added for {self.name}")

    @asynccontextmanager
    async def connect(self, *, auto_commit: bool = True):
        """Commit each write by default, or use one transaction for the block."""
        await self.lock.acquire()
        try:
            # Close the connection even if the transaction fails during commit.
            async with AsyncExitStack() as stack:
                conn = await stack.enter_async_context(self.engine.connect())
                if not conn:
                    raise Exception("Could not connect to the database")
                if not auto_commit:
                    await stack.enter_async_context(conn.begin())

                wconn = Connection(
                    conn, self.type, self.name, self.schema, auto_commit=auto_commit
                )

                if self.schema:
                    if self.type in {POSTGRES, COCKROACH}:
                        await wconn.execute(
                            f"CREATE SCHEMA IF NOT EXISTS {self.schema}"
                        )
                    elif self.type == SQLITE:
                        await wconn.execute(f"ATTACH '{self.path}' AS {self.schema}")

                yield wconn
        finally:
            self.lock.release()

    async def fetchall(
        self,
        query: str,
        values: dict | None = None,
        model: type[TModel] | None = None,
    ) -> list[TModel]:
        async with self.connect() as conn:
            return await conn.fetchall(query, values, model)

    async def fetchone(
        self,
        query: str,
        values: dict | None = None,
        model: type[TModel] | None = None,
    ) -> TModel:
        async with self.connect() as conn:
            return await conn.fetchone(query, values, model)

    async def insert(self, table_name: str, model: BaseModel) -> None:
        async with self.connect() as conn:
            await conn.insert(table_name, model)

    async def update(
        self, table_name: str, model: BaseModel, where: str = "WHERE id = :id"
    ) -> None:
        async with self.connect() as conn:
            await conn.update(table_name, model, where)

    async def fetch_page(
        self,
        query: str,
        where: list[str] | None = None,
        values: dict | None = None,
        filters: Filters | None = None,
        model: type[TModel] | None = None,
        group_by: list[str] | None = None,
        table_name: str | None = None,
    ) -> Page[TModel]:
        async with self.connect() as conn:
            return await conn.fetch_page(
                query, where, values, filters, model, group_by, table_name
            )

    async def execute(self, query: str, values: dict | None = None):
        async with self.connect() as conn:
            return await conn.execute(query, values)

    @asynccontextmanager
    async def reuse_conn(self, conn: Connection):
        yield conn

    @classmethod
    async def clean_ext_db_files(cls, ext_id: str) -> bool:
        """
        If the extension DB is stored directly on the filesystem (like SQLite) then
        delete the files and return True. Otherwise do nothing and return False.
        """

        if DB_TYPE == SQLITE:
            db_file = os.path.join(settings.lnbits_data_folder, f"ext_{ext_id}.sqlite3")
            if os.path.isfile(db_file):
                os.remove(db_file)
            return True

        return False


class Operator(Enum):
    GT = "gt"
    LT = "lt"
    EQ = "eq"
    NE = "ne"
    GE = "ge"
    LE = "le"
    INCLUDE = "in"
    EXCLUDE = "ex"
    LIKE = "like"
    EVERY = "every"
    ANY = "any"

    @property
    def as_sql(self):
        if self == Operator.EQ:
            return "="
        elif self == Operator.NE:
            return "!="
        elif self == Operator.INCLUDE:
            return "IN"
        elif self == Operator.EXCLUDE:
            return "NOT IN"
        elif self == Operator.GT:
            return ">"
        elif self == Operator.LT:
            return "<"
        elif self == Operator.GE:
            return ">="
        elif self == Operator.LE:
            return "<="
        elif self in {Operator.LIKE, Operator.EVERY, Operator.ANY}:
            return "LIKE"
        else:
            raise ValueError("Unknown SQL Operator")


class FilterModel(BaseModel):
    __search_fields__: list[str] = []
    __sort_fields__: list[str] | None = None


T = TypeVar("T")
TModel = TypeVar("TModel", bound=BaseModel)
TFilterModel = TypeVar("TFilterModel", bound=FilterModel)


class Page(BaseModel, Generic[T]):
    data: list[T]
    total: int


class Filter(BaseModel, Generic[TFilterModel]):
    table_name: str | None = None
    field: str
    op: Operator = Operator.EQ
    model: type[TFilterModel] | None = None
    values: dict | None = None

    @classmethod
    def parse_query(
        cls, key: str, raw_values: list[Any], model: type[TFilterModel], i: int = 0
    ):
        if i > 1000 or len(raw_values) > 1000:
            raise ValueError("Too many filter values")
        # Key format:
        # key[operator]
        # e.g. name[eq]
        if key.endswith("]"):
            split = key[:-1].split("[")
            if len(split) != 2:
                raise ValueError("Invalid key")
            field = split[0]
            op = Operator(split[1])
        else:
            field = key
            op = Operator("eq")

        if field in model.model_fields:
            compare_field = model.model_fields[field]
            values: dict = {}
            if op in {Operator.EVERY, Operator.ANY, Operator.INCLUDE, Operator.EXCLUDE}:
                raw_values = [v for rv in raw_values for v in rv.split(",")]

            for index, raw_value in enumerate(raw_values):
                validated: object = TypeAdapter(
                    compare_field.rebuild_annotation()
                ).validate_python(raw_value)
                values[f"{field}__{i}_{index}"] = validated
        else:
            raise ValueError("Unknown filter field")

        return cls(field=field, op=op, values=values, model=model)

    @property
    def statement(self) -> str:
        prefix = f"{self.table_name}." if self.table_name else ""
        stmt = []
        for key in self.values.keys() if self.values else []:
            if (
                self.model
                and _field_type(self.model.model_fields[self.field].annotation)
                is datetime
            ):
                placeholder = compat_timestamp_placeholder(key)
            else:
                placeholder = f":{key}"
            if self.op in {Operator.INCLUDE, Operator.EXCLUDE}:
                stmt.append(placeholder)
            else:
                stmt.append(f"{prefix}{self.field} {self.op.as_sql} {placeholder}")

        if self.op in {Operator.INCLUDE, Operator.EXCLUDE}:
            statement = f"{prefix}{self.field} {self.op.as_sql} ({', '.join(stmt)})"
        elif self.op == Operator.EVERY:
            statement = " AND ".join(stmt)
        else:
            statement = " OR ".join(stmt)
        return f"({statement})"


class Filters(BaseModel, Generic[TFilterModel]):
    """
    Generic helper class for filtering and sorting data.
    For usage in an api endpoint, use the `parse_filters` dependency.

    When constructing this class manually always make sure to pass a model so that
    the values can be validated. Otherwise, make sure to validate the inputs manually.
    """

    filters: list[Filter[TFilterModel]] = []
    search: str | None = None

    offset: int | None = None
    limit: int | None = 10
    sortby: str | None = None
    direction: Literal["asc", "desc"] | None = None

    model: type[TFilterModel] | None = None

    table_name: str | None = None

    @model_validator(mode="before")
    @classmethod
    def validate_sortby(cls, values):
        sortby = values.get("sortby")
        model = values.get("model")
        if sortby and model:
            model = values["model"]
            # if no sort fields are specified explicitly all fields are allowed
            allowed = model.__sort_fields__ or model.model_fields
            if sortby not in allowed:
                raise ValueError("Invalid sort field")
        return values

    def pagination(self) -> str:
        stmt = ""
        if self.limit == 0:
            self.limit = 1000
        self.limit = 10 if self.limit is None else self.limit
        stmt += f"LIMIT {min(1000, self.limit)} "
        if self.offset:
            stmt += f"OFFSET {self.offset}"
        return stmt

    def where(self, where_stmts: list[str] | None = None) -> str:
        if not where_stmts:
            where_stmts = []
        if self.filters:
            for page_filter in self.filters:
                where_stmts.append(page_filter.statement)
        if self.search and self.model and self.model.__search_fields__:
            # Use `COALESCE` to handle `NULL` values and `||`
            # for cross-database compatible string concatenation
            _fields = self.model.__search_fields__
            prefix = f"{self.table_name}." if self.table_name else ""
            search_expr = " || ".join(
                f"COALESCE(CAST({prefix}{field} AS TEXT), '')" for field in _fields
            )
            where_stmts.append(f"lower({search_expr}) LIKE :search")

        if where_stmts:
            return "WHERE " + " AND ".join(where_stmts)
        return ""

    def order_by(self) -> str:
        if self.sortby:
            prefix = f"{self.table_name}." if self.table_name else ""
            return f"ORDER BY {prefix}{self.sortby} {self.direction or 'asc'}"
        return ""

    def values(self, values: dict | None = None) -> dict:
        if not values:
            values = {}
        if self.filters:
            for page_filter in self.filters:
                if page_filter.values:
                    for key, value in page_filter.values.items():
                        if page_filter.op == Operator.LIKE:
                            values[key] = f"%{value}%"
                        elif page_filter.op in {Operator.EVERY, Operator.ANY}:
                            values[key] = f"""%"{value}"%"""
                        else:
                            values[key] = value
        if self.search and self.model:
            values["search"] = f"%{self.search.lower()}%"
        return values

    def set_table_name(self, table_name: str) -> None:
        self.table_name = table_name
        for page_filter in self.filters:
            page_filter.table_name = table_name

    def get_filter_by_field(self, field: str) -> Filter[TFilterModel] | None:
        return next((f for f in self.filters if f.field == field), None)

    def remove_filter_by_field(self, field: str) -> None:
        self.filters = [f for f in self.filters if f.field != field]


class DbJsonEncoder(json.JSONEncoder):
    def default(self, o):
        if isinstance(o, Enum):
            return o.value
        return super().default(o)


def insert_query(table_name: str, model: BaseModel) -> str:
    """
    Generate an insert query with placeholders for a given table and model
    :param table_name: Name of the table
    :param model: Pydantic model
    """
    placeholders = []
    keys = model_to_dict(model).keys()
    for field in keys:
        placeholders.append(f":{field}")
    # add quotes to keys to avoid SQL conflicts (e.g. `user` is a reserved keyword)
    fields = ", ".join([f'"{key}"' for key in keys])
    values = ", ".join(placeholders)
    return f"INSERT INTO {table_name} ({fields}) VALUES ({values})"  # noqa: S608


def update_query(
    table_name: str, model: BaseModel, where: str = "WHERE id = :id"
) -> str:
    """
    Generate an update query with placeholders for a given table and model
    :param table_name: Name of the table
    :param model: Pydantic model
    :param where: Where string, default to `WHERE id = :id`
    """
    fields = []
    for field in model_to_dict(model).keys():
        # add quotes to keys to avoid SQL conflicts (e.g. `user` is a reserved keyword)
        fields.append(f'"{field}" = :{field}')
    query = ", ".join(fields)
    return f"UPDATE {table_name} SET {query} {where}"  # noqa: S608


def model_to_dict(model: BaseModel) -> dict:
    """
    Convert a Pydantic model to a dictionary with JSON-encoded nested models
    private fields starting with _ are ignored
    :param model: Pydantic model
    """
    _dict: dict = {}
    for key, value in model.model_dump().items():
        field = type(model).model_fields[key]
        type_ = _field_type(field.annotation)
        extra = field.json_schema_extra
        if isinstance(extra, dict) and extra.get("no_database", False):
            continue
        if isinstance(value, datetime):
            if DB_TYPE == SQLITE:
                _dict[key] = value.timestamp()
            else:
                # remove tz. postgres and cockroach TIMESTAMP is not tz aware
                # so it will throw if we dont remove the UTC.
                _dict[key] = value.replace(tzinfo=None)
            continue
        if (
            _is_subclass(type_, BaseModel)
            or type_ is dict
            or get_origin(type_) in (list, dict)
        ):
            _dict[key] = json.dumps(value, cls=DbJsonEncoder)
            continue
        _dict[key] = value

    return _dict


def dict_to_submodel(model: type[TModel], value: dict | str) -> TModel | None:
    """convert a dictionary or JSON string to a Pydantic model"""
    if isinstance(value, str):
        if value == "null" or value == "":
            return None
        _subdict = _safe_load_json(value)
    elif isinstance(value, dict):
        _subdict = value

    # recursively convert nested models
    return dict_to_model(_subdict, model)


def dict_to_model(_row: dict, model: type[TModel]) -> TModel:  # noqa: C901
    """
    Convert a dictionary with JSON-encoded nested models to a Pydantic model
    :param _dict: Dictionary from database
    :param model: Pydantic model
    """
    _dict: dict = {}
    for key, value in _row.items():
        if key not in model.model_fields:
            # Somethimes an SQL JOIN will create additional column
            continue
        annotation = model.model_fields[key].annotation
        if value is None:
            # keep None for Optional fields, otherwise let the default apply
            if (
                annotation is Any
                or annotation is type(None)
                or (
                    get_origin(annotation) in (Union, UnionType)
                    and type(None) in get_args(annotation)
                )
            ):
                _dict[key] = None
            continue
        type_ = _field_type(annotation)
        if get_origin(type_) is list:
            item_type = _field_type(get_args(type_)[0])
            _items = _safe_load_json(value) if isinstance(value, str) else value
            if _items is None:
                _dict[key] = None
                continue
            _dict[key] = [
                (
                    dict_to_submodel(item_type, v)
                    if _is_subclass(item_type, BaseModel)
                    else v
                )
                for v in _items
            ]
            continue
        if _is_subclass(type_, bool):
            _dict[key] = bool(value)
            continue
        if _is_subclass(type_, datetime):
            if DB_TYPE == SQLITE:
                _dict[key] = datetime.fromtimestamp(value, UTC)
            else:
                _dict[key] = value.replace(tzinfo=UTC)
            continue
        if _is_subclass(type_, BaseModel):
            _dict[key] = dict_to_submodel(type_, value)
            continue
        # TODO: remove this when all sub models are migrated to Pydantic
        # NOTE: this is for type dict on BaseModel, (used in Payment class)
        if (type_ is dict or get_origin(type_) is dict) and value:
            _dict[key] = _safe_load_json(value) if isinstance(value, str) else value
            continue
        _dict[key] = value
        continue
    return model.model_validate(_dict)


def _field_type(annotation: Any) -> Any:
    """Unwrap nullable/annotated fields for the existing database encoding."""
    if get_origin(annotation) is Annotated:
        return _field_type(get_args(annotation)[0])
    if get_origin(annotation) in (Union, UnionType):
        types = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(types) == 1:
            return _field_type(types[0])
    return annotation


def _safe_load_json(value: str) -> dict:
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        # DB is corrupted if it gets here
        logger.error(f"Failed to decode JSON: '{value}'")
        return {}


def _is_subclass(type_: Any, class_or_tuple: type | tuple[type, ...]) -> bool:
    try:
        return issubclass(type_, class_or_tuple)
    except TypeError:
        return False


def _valid_sql_name(name: str) -> bool:
    """Check if a SQL name is valid (alphanumeric and underscores only)"""
    return (
        re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*(\.[a-zA-Z_][a-zA-Z0-9_]*)?", name)
        is not None
    )
