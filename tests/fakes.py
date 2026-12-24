"""In-memory stand-ins for Firestore and auth, so endpoint tests run with no network and no database.

``fake_db()`` returns the real ``SafeFirestore`` guard around an in-memory client, so a write to a collection
that is not in ``WRITABLE_COLLECTIONS`` still fails exactly as it would in production.
"""

from __future__ import annotations

import itertools
import operator
from datetime import datetime, timezone
from typing import Any

from google.cloud.firestore_v1.transforms import Increment

from api.db import SafeFirestore

_ids = itertools.count(1)


def _merge(old: Any, new: Any) -> Any:
    """``set(merge=True)`` semantics: nested maps merge, ``Increment`` adds to the stored number."""
    if isinstance(new, Increment):
        return (old if isinstance(old, (int, float)) else 0) + new.value
    if isinstance(new, dict):
        base = dict(old) if isinstance(old, dict) else {}
        for key, value in new.items():
            base[key] = _merge(base.get(key), value)
        return base
    return new


class _Snap:
    def __init__(self, doc_id: str, data: dict[str, Any] | None, update_time: Any) -> None:
        self.id, self._data, self.update_time = doc_id, data, update_time
        self.exists = data is not None

    def to_dict(self) -> dict[str, Any] | None:
        return dict(self._data) if self._data is not None else None


class _Doc:
    def __init__(self, store: dict[str, dict[str, Any]], doc_id: str, collection: str = "") -> None:
        self._store, self.id = store, doc_id
        self.path = f"{collection}/{doc_id}"  # read by the SafeFirestore batch guard

    def get(self, timeout: Any = None, **_: Any) -> _Snap:
        return _Snap(self.id, self._store.get(self.id), datetime.now(timezone.utc))

    def create(self, data: dict[str, Any], timeout: Any = None, **_: Any) -> None:
        if self.id in self._store:
            raise RuntimeError("exists")
        self._store[self.id] = dict(data)

    def set(self, data: dict[str, Any], merge: bool = False, timeout: Any = None, **_: Any) -> None:
        self._store[self.id] = _merge(self._store.get(self.id, {}), data) if merge else _merge(None, data)

    def update(self, data: dict[str, Any], option: Any = None, timeout: Any = None, **_: Any) -> None:
        self._store[self.id] = {**self._store[self.id], **data}

    def delete(self, option: Any = None, timeout: Any = None, **_: Any) -> None:
        self._store.pop(self.id, None)


_OPS = {"==": operator.eq, ">=": operator.ge, "<": operator.lt}


class _Query:
    def __init__(self, store: dict[str, dict[str, Any]], filters: tuple[tuple[str, str, Any], ...] = (),
                 order: tuple[str, bool] | None = None, limit: int | None = None) -> None:
        self._store, self._filters, self._order, self._limit = store, filters, order, limit

    def where(self, filter: Any = None, **_: Any) -> "_Query":  # noqa: A002 - Firestore's own keyword
        return _Query(self._store, (*self._filters, (filter.field_path, filter.op_string, filter.value)),
                      self._order, self._limit)

    def order_by(self, field: str, direction: str = "ASCENDING") -> "_Query":
        return _Query(self._store, self._filters, (field, direction == "DESCENDING"), self._limit)

    def limit(self, count: int) -> "_Query":
        return _Query(self._store, self._filters, self._order, count)

    def stream(self, timeout: Any = None, **_: Any) -> list[_Snap]:
        out = []
        for doc_id, data in list(self._store.items()):
            if all(op in _OPS and field in data and _OPS[op](data[field], value) for field, op, value in self._filters):
                out.append(_Snap(doc_id, data, None))
        if self._order:
            field, descending = self._order
            out.sort(key=lambda snap: (snap.to_dict() or {}).get(field), reverse=descending)
        return out if self._limit is None else out[: self._limit]


class _Collection(_Query):
    def __init__(self, store: dict[str, dict[str, Any]], name: str = "") -> None:
        super().__init__(store)
        self._name = name

    def document(self, doc_id: str | None = None) -> _Doc:
        return _Doc(self._store, doc_id or f"auto{next(_ids)}", self._name)


class _Batch:
    """Writes are applied on commit, like a Firestore WriteBatch."""

    def __init__(self) -> None:
        self._ops: list[Any] = []

    def set(self, ref: _Doc, data: dict[str, Any], merge: bool = False, **_: Any) -> None:
        self._ops.append(lambda: ref.set(data, merge=merge))

    def create(self, ref: _Doc, data: dict[str, Any], **_: Any) -> None:
        self._ops.append(lambda: ref.create(data))

    def update(self, ref: _Doc, data: dict[str, Any], **_: Any) -> None:
        self._ops.append(lambda: ref.update(data))

    def delete(self, ref: _Doc, **_: Any) -> None:
        self._ops.append(lambda: ref.delete())

    def commit(self, timeout: Any = None, **_: Any) -> None:
        for op in self._ops:
            op()
        self._ops = []


class FakeClient:
    project = "test"

    def batch(self) -> _Batch:
        return _Batch()

    def __init__(self) -> None:
        self.data: dict[str, dict[str, dict[str, Any]]] = {}

    def collection(self, name: str) -> _Collection:
        return _Collection(self.data.setdefault(name, {}), name)

    def document(self, path: str) -> _Doc:
        name, doc_id = path.split("/", 1)
        return _Doc(self.data.setdefault(name, {}), doc_id, name)


def fake_db() -> tuple[SafeFirestore, FakeClient]:
    client = FakeClient()
    return SafeFirestore(client), client
