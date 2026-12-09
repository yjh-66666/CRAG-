"""Multi-tenant system data (accounts, databases, usage) backed by MySQL.

Every MySQL statement in the project lives in :mod:`dataengineer.tenant.store`.
Functions that act on behalf of a user take ``user_id`` as their first argument
and always include it in the ``WHERE`` clause, so a caller can never read or
write another tenant's row by only passing a row id.
"""
