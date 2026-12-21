"""Offline stand-ins for the host used by the model-router tests.

Nothing here talks to a network or a model. ``FakeAPI`` implements the PluginAPI 2.8 calls the router may use
(``register_model_router``, ``ask_model``, ``read_source`` and ``log``) the way the routing contract describes
them, enforces the manifest's grants and records every call. Any other attribute lookup is recorded in
``touched`` and fails, which proves the package reaches for nothing else: no stop state, settings, memory or
files. ``Script`` plays the evaluator model, and ``View`` reads a prompt back the way a careful model would see it.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, List, Optional

SCHEMA = "ouroboros.model_route/1"
GRANTS = ("model_router", "ask_model", "read_sources")
ROLES = ("system", "user", "assistant")
FAST, DEEP, OFFLINE = "opt_7f3a91", "opt_c20d5e", "opt_19b8e4"


class HostCallError(Exception):
    """What the host raises from ask_model and read_source: a message and a ``code``."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


class Raw:
    """A reply from ask_model that is returned as it is, to test odd shapes."""

    def __init__(self, value: Any) -> None:
        self.value = value


class FakeAPI:
    def __init__(self, *, referee: Optional[Callable[..., Any]] = None, sources: Optional[Dict[str, Dict[str, Any]]] = None,
                 grants: Any = GRANTS, bound: bool = True, page_chars: Optional[int] = None) -> None:
        self.referee = referee
        self.sources = dict(sources or {})
        self.grants = set(grants)
        self.bound = bound
        self.page_chars = page_chars
        self.routers: List[Dict[str, Any]] = []
        self.asks: List[Dict[str, Any]] = []
        self.read_attempts: List[Any] = []
        self.logs: List[Any] = []
        self.touched: List[str] = []
        self.log_fails = False

    # --- attributes the router must never use ---------------------------------------------------------
    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        self.__dict__.setdefault("touched", []).append(name)
        raise AttributeError(name)

    def _need(self, grant: str) -> None:
        if grant not in self.grants:
            raise HostCallError("not_permitted", "grant %s is not given" % grant)
        if not self.bound:
            raise HostCallError("unbound", "only bound handlers may call this")

    # --- PluginAPI 2.8 as the contract describes it ---------------------------------------------------
    def register_model_router(self, name: str, handler: Callable[..., Any], *, title: str, description: str = "",
                              timeout_sec: int = 30) -> None:
        if "model_router" not in self.grants:
            raise HostCallError("not_permitted", "grant model_router is not given")
        self.routers.append({"name": name, "handler": handler, "title": title, "description": description,
                             "timeout_sec": timeout_sec})

    def ask_model(self, messages: Any, *, max_tokens: Optional[int] = None, timeout_sec: Optional[float] = None) -> Dict[str, Any]:
        self._need("ask_model")
        if (not isinstance(messages, list) or not messages
                or any(not isinstance(m, dict) or set(m) != {"role", "content"} or m["role"] not in ROLES
                       or not isinstance(m["content"], str) for m in messages)):
            raise HostCallError("invalid", "each message is {role: system|user|assistant, content: text}")
        if max_tokens is not None and (isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens <= 0):
            raise HostCallError("invalid", "max_tokens is a positive integer or None")
        self.asks.append({"messages": messages, "max_tokens": max_tokens, "timeout_sec": timeout_sec})
        out = self.referee(messages, max_tokens) if self.referee else ""
        if isinstance(out, Raw):
            return out.value
        return {"text": out, "model": "stand-in", "truncated": False,
                "usage": {"input_tokens": 0, "output_tokens": 0, "cost_usd": None}}

    def read_source(self, ref: str, *, start: int = 0, limit: Optional[int] = None) -> Dict[str, Any]:
        self._need("read_sources")
        self.read_attempts.append((ref, start, limit))
        spec = self.sources.get(ref)
        if spec is None:
            raise HostCallError("not_found", "no such source in this invocation")
        if "error" in spec:
            raise spec["error"]
        if "raw" in spec:
            return spec["raw"](ref, start, limit)
        text = spec["text"]
        end = min(len(text), start + (limit or self.page_chars or len(text) or 1))
        page = {"ref": ref, "kind": spec["kind"], "author": spec["author"], "ts": spec["ts"], "text": text[start:end],
                "complete": end >= len(text), "next": None if end >= len(text) else end, "refs": list(spec["refs"])}
        page.update(spec["extra"])
        return page

    def log(self, level: str, message: str, **fields: Any) -> None:
        if self.log_fails:
            raise RuntimeError("the log is broken")
        self.logs.append((level, message, fields))

    # --- test helpers ---------------------------------------------------------------------------------
    def route(self, plugin: Any, request: Any) -> Any:
        """Register through the package entry point, then call the handler like the host does."""
        if not self.routers:
            plugin.register(self)
        return self.routers[0]["handler"](request)

    @property
    def read_refs(self) -> List[str]:
        return [attempt[0] for attempt in self.read_attempts]

    def prompts(self) -> List["View"]:
        return [View(ask["messages"]) for ask in self.asks]


def source(text: str, kind: str = "message", author: str = "Owner", ts: str = "2026-01-01T09:00:00Z", refs: Any = (),
           **extra: Any) -> Dict[str, Any]:
    """A source the fake host can page through. ``extra`` carries a kind's further fields (previous, more, gaps)."""
    return {"text": text, "kind": kind, "author": author, "ts": ts, "refs": list(refs), "extra": extra}


def failing(code: str) -> Dict[str, Any]:
    return {"error": HostCallError(code)}


def decision_source(question: str, answer: str, **meta: Any) -> Dict[str, Any]:
    return source(json.dumps({"question": question, "answer": answer}, ensure_ascii=False), kind="decision", **meta)


_ATTR = re.compile(r' (\w+)=("(?:[^"\\]|\\.)*"|true|false|null|-?[0-9][0-9.eE+-]*)')


class Block:
    def __init__(self, label: str, attrs: Dict[str, Any], body: str) -> None:
        self.label, self.attrs, self.body = label, attrs, body

    @property
    def handle(self) -> Optional[str]:
        return self.attrs.get("handle")


class View:
    """A parsed prompt: what a careful model sees as sealed blocks."""

    def __init__(self, messages: List[Dict[str, str]]) -> None:
        self.system = messages[0]["content"]
        self.user = messages[1]["content"]
        head = re.match(r"Block code for this request: ([0-9a-f]{16})\n", self.user)
        assert head, "the user message must open with the block code"
        self.code = head.group(1)
        pattern = re.compile(
            r"<<<%s ([A-Z_]+)((?: \w+=(?:\"(?:[^\"\\]|\\.)*\"|true|false|null|-?[0-9][0-9.eE+-]*))*)>>>\n(.*?)\n<<<%s END>>>"
            % (self.code, self.code), re.S)
        self.blocks = [Block(m.group(1), {k: json.loads(v) for k, v in _ATTR.findall(m.group(2))}, m.group(3))
                       for m in pattern.finditer(self.user)]
        tail = self.user.rsplit(f"<<<{self.code} END>>>", 1)[1]
        footer = re.match(r"\n\nRound (\d+) of (\d+)\.\n\nReadable handles: (.*?)\.\n", tail)
        assert footer, "the round and readable handles belong after the blocks"
        self.round, self.rounds = int(footer.group(1)), int(footer.group(2))
        listed = footer.group(3)
        self.readable = [] if listed == "none" else [h.strip() for h in listed.split(",")]

    def blocks_of(self, label: str) -> List[Block]:
        return [b for b in self.blocks if b.label == label]

    def find(self, fragment: str, label: Optional[str] = None) -> List[Block]:
        return [b for b in self.blocks if fragment in b.body and (label is None or b.label == label)]

    def text_of(self, *labels: str) -> str:
        return "\n".join(b.body for b in self.blocks if b.label in labels)

    def option(self, name: str) -> str:
        return next(b.attrs["handle"] for b in self.blocks_of("OPTION") if b.attrs["name"] == name)

    def handle_of(self, fragment: str, label: Optional[str] = None) -> str:
        found = [b for b in self.find(fragment, label) if b.handle]
        assert found, "no block with a handle contains %r" % fragment
        return found[0].handle  # type: ignore[return-value]

    def handles_named(self, name: str) -> List[str]:
        return [b.handle for b in self.blocks_of("ATTACHMENT") if b.attrs.get("name") == name]  # type: ignore[misc]

    def handle_for(self, label: str, index: int = 0) -> str:
        return self.blocks_of(label)[index].handle  # type: ignore[return-value]


class Script:
    """The evaluator stand-in. Step n answers call n; the last step repeats."""

    def __init__(self, *steps: Any) -> None:
        self.steps = list(steps)
        self.calls = 0

    def __call__(self, messages: List[Dict[str, str]], max_tokens: Optional[int]) -> Any:
        step = self.steps[min(self.calls, len(self.steps) - 1)]
        self.calls += 1
        out = step(View(messages)) if callable(step) else step
        if isinstance(out, BaseException):
            raise out
        if isinstance(out, (dict, list)):
            return json.dumps(out, ensure_ascii=False)
        return out


def choose(name: str, reason: str = "Fits the rules.") -> Callable[[View], Dict[str, Any]]:
    return lambda view: {"verdict": "choose", "option": view.option(name), "enough": True, "reason": reason}


def read(*pick: Any) -> Callable[[View], Dict[str, Any]]:
    """Ask to read. Each pick is a handle, or a function of the view that returns one."""
    return lambda view: {"verdict": "read", "read": [p(view) if callable(p) else p for p in pick],
                         "enough": False, "reason": "more is needed"}


ABSTAIN = {"verdict": "abstain", "enough": False, "reason": "The rules do not cover this."}


def make_work(**over: Any) -> Dict[str, Any]:
    work: Dict[str, Any] = {"text": "Please summarize this note.", "ts": "2026-01-01T10:00:00Z", "truncated": False,
                            "reply_to": None, "attachments": []}
    work.update(over)
    return work


def make_request(**over: Any) -> Dict[str, Any]:
    """A request shaped like the host's: the fields of the routing contract and of the source reader."""
    request: Dict[str, Any] = {
        "schema": SCHEMA,
        "rules": "Use Deep for long documents and careful analysis. Use Fast for everything else.",
        "room": {"kind": "chat", "name": "Main"},
        "model": {"name": "work-model", "context_tokens": None},
        "work": make_work(),
        "conversation": {"rows": [], "next": None},
        "decisions": [],
        "corrections": [],
        "memory": [],
        "memory_next": None,
        "gaps": [],
        "options": [
            {"id": FAST, "name": "Fast", "model": "model-a", "local": True, "available": True, "reason": ""},
            {"id": DEEP, "name": "Deep", "model": "model-b", "local": False, "available": True, "reason": ""},
            {"id": OFFLINE, "name": "Offline", "model": "model-c", "local": True, "available": False,
             "reason": "not downloaded"},
        ],
        "default": FAST,
    }
    request.update(over)
    return request


def row(ref: str, text: str, author: str = "Sam", ts: str = "2026-01-01T09:00:00Z", truncated: bool = False,
        **extra: Any) -> Dict[str, Any]:
    return {"ref": ref, "author": author, "ts": ts, "text": text, "truncated": truncated, **extra}


def decision(ref: str, question: str, answer: str, truncated: bool = False, ts: str = "2026-01-01T08:00:00Z") -> Dict[str, Any]:
    return {"ref": ref, "ts": ts, "question": question, "answer": answer, "truncated": truncated}


def attachment(ref: Optional[str], name: str, mime: str = "text/plain", size: int = 0) -> Dict[str, Any]:
    return {"ref": ref, "name": name, "mime": mime, "size": size}


def note(ref: str, title: str, summary: str, truncated: bool = False) -> Dict[str, Any]:
    return {"ref": ref, "title": title, "summary": summary, "truncated": truncated}
