"""Decorators for marking SQLModel methods as GraphQL queries and mutations."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Concatenate, ParamSpec, TypeVar, cast

# The decorated method's signature is preserved end-to-end: ``_C`` binds the
# method's first parameter (``cls`` — mypy binds it on the instance side inside a
# class body, so it must be the *class* type variable, not ``type[_C]``), ``_P``
# the remaining parameters, ``_R`` the return type. Returning
# ``classmethod[Any, _P, _R]`` makes the class-level attribute a callable that
# drops ``cls`` and keeps the real signature: ``(limit: int = 10) -> list[User]``.
#
# Runtime note: ``classmethod[...]`` is not subscriptable at runtime on any
# supported Python, so these annotations are string-only (``from __future__
# import annotations``) — do not call ``typing.get_type_hints()`` on them.
_C = TypeVar("_C")
_P = ParamSpec("_P")
_R = TypeVar("_R")


def query(func: Callable[Concatenate[_C, _P], _R], /) -> classmethod[Any, _P, _R]:
    """Mark a method as a GraphQL query.

    This decorator automatically converts the method to a classmethod.
    The method name is used **verbatim** as the GraphQL field name (no
    camelCase, no entity prefix); the field lives on the entity's
    ``{Entity}Query`` group type, which the root ``Query`` mounts as one
    field per entity. The description is taken from the method's docstring.

    Args:
        func: The method to decorate.

    Returns:
        A classmethod decorator.

    Example:
        ```python
        from sqlmodel import SQLModel
        from nexusx import query

        class User(SQLModel, table=True):
            id: int
            name: str

            @query
            async def get_all(cls, limit: int = 10) -> list['User']:
                \"\"\"Get all users with optional limit.\"\"\"
                return await fetch_users(limit)

            @query
            async def get_by_id(cls, id: int) -> Optional['User']:
                \"\"\"Get a user by ID.\"\"\"
                return await fetch_user(id)
        ```

    This generates the following GraphQL Schema:
        ```graphql
        type UserQuery {
            \"\"\"Get all users with optional limit.\"\"\"
            get_all(limit: Int): [User!]!
            \"\"\"Get a user by ID.\"\"\"
            get_by_id(id: Int!): User
        }

        type Query {
            User: UserQuery!
        }
        ```
    """
    raw = cast(Any, func)
    raw._graphql_query = True
    raw._graphql_query_description = func.__doc__.strip() if func.__doc__ else ""
    return cast("classmethod[Any, _P, _R]", classmethod(raw))


def mutation(func: Callable[Concatenate[_C, _P], _R], /) -> classmethod[Any, _P, _R]:
    """Mark a method as a GraphQL mutation.

    This decorator automatically converts the method to a classmethod.
    The method name is used **verbatim** as the GraphQL field name (no
    camelCase, no entity prefix); the field lives on the entity's
    ``{Entity}Mutation`` group type, which the root ``Mutation`` mounts as
    one field per entity. The description is taken from the method's docstring.

    Args:
        func: The method to decorate.

    Returns:
        A classmethod decorator.

    Example:
        ```python
        from sqlmodel import SQLModel
        from nexusx import mutation

        class User(SQLModel, table=True):
            id: int
            name: str
            email: str

            @mutation
            async def create(cls, name: str, email: str) -> 'User':
                \"\"\"Create a new user.\"\"\"
                return await create_user(name, email)

            @mutation
            async def update_email(cls, id: int, email: str) -> 'User':
                \"\"\"Update user's email.\"\"\"
                return await update_user_email(id, email)
        ```

    This generates the following GraphQL Schema:
        ```graphql
        type UserMutation {
            \"\"\"Create a new user.\"\"\"
            create(name: String!, email: String!): User!
            \"\"\"Update user's email.\"\"\"
            update_email(id: Int!, email: String!): User!
        }

        type Mutation {
            User: UserMutation!
        }
        ```
    """
    raw = cast(Any, func)
    raw._graphql_mutation = True
    raw._graphql_mutation_description = func.__doc__.strip() if func.__doc__ else ""
    return cast("classmethod[Any, _P, _R]", classmethod(raw))
