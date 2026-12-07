"""Decide which null arguments of a generated tool reach the API.

A model passes null for two different reasons. Usually it means "I am not setting
this", and the field must stay out of the request: on an update endpoint a forwarded
null clears the stored value. For a few fields null is a value of its own: on
``set_knowledge_base_document_interviews`` it means "every interview", and the API
requires the field, so a dropped null is a 422 and the document can never be opened
again.

``NullArgs`` wraps the request director of every generated tool. It removes each
null argument before FastMCP sees it, except the ones the endpoint opts into with
``ToolMeta.null_body_args``; those reach the JSON body as an explicit null.

FastMCP's own rule changed under us, which is why the filter is ours: up to 4.1.6 its
``RequestDirector`` left every null out; from 4.1.7 (PR 5633, "preserve explicit null
in nullable JSON body properties") it forwards a null for any nullable body property.
That turned every stray null on an update tool into a cleared value. Owning the
decision here keeps the behaviour the same whatever FastMCP does by default.

Opting in is not the default because models often pass null for fields they mean to
skip. A field qualifies only when all three hold:

* the tool's description promises what null does;
* no other value reaches that state through the tool (a blank string often does);
* a stray null can be put right by sending the old value again.

The third keeps ``recording`` and ``candidate_expectations_json`` out although null is
their only off value: answers taken while proctoring is off are never recorded, and a
null rubric makes the next scored answer generate and store a new one.

Only top-level arguments are affected. A null inside an object, such as one language
in ``translations`` or one key in ``custom_fields``, reaches the API untouched.

``_director`` is a private attribute of FastMCP's ``OpenAPITool``, and its ``build()``
grows keyword arguments between releases (4.2.7 added ``client_cookies``). Keywords
are passed through unchanged. If an upgrade renames ``_director`` this wrapper stops
being called, and ``tests/test_null_body_args.py`` fails on the null sweep.
"""

from __future__ import annotations

import json
from typing import Any

import httpx2


class NullArgs:
    """Wraps a director: null arguments stay out of the request, except ``keep``."""

    def __init__(self, director: Any, keep: tuple[str, ...] = ()) -> None:
        self._director = director
        self._keep = keep

    def build(
        self,
        route: Any,
        flat_args: dict[str, Any],
        base_url: str = "http://localhost",
        **kwargs: Any,
    ) -> httpx2.Request:
        sent = {name: value for name, value in flat_args.items() if value is not None or name in self._keep}
        request = self._director.build(route, sent, base_url, **kwargs)
        nulls = {name: None for name in self._keep if name in sent and sent[name] is None}
        if not nulls:
            return request
        body = json.loads(request.content) if request.content else {}
        if all(name in body and body[name] is None for name in nulls):
            return request  # FastMCP already sent them (the property is nullable in the spec)
        # httpx sets these again for the new body; a stale content-length would truncate it.
        headers = {k: v for k, v in request.headers.items() if k.lower() not in {"content-length", "content-type"}}
        return httpx2.Request(request.method, request.url, headers=headers, json={**body, **nulls})
