"""NVIDIA NIM chat-completions and the small MCP client Atticus needs for user integrations.

The API key is supplied at call time and is never persisted by this module.
"""
import hashlib
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request


ENDPOINT = "https://integrate.api.nvidia.com/v1/chat/completions"
FAST_MODEL = "nvidia/nemotron-3.5-lightning-30b-a3b"
VISION_MODEL = "z-ai/glm-5.3-flash"
DEFAULT_MODEL = FAST_MODEL
PROTOCOL_VERSION = "2025-03-26"
CHAT_REQUEST_TIMEOUT_SECONDS = 25
CHAT_TOTAL_TIMEOUT_SECONDS = 75
CHAT_MAX_TOOL_ROUNDS = 8
CHAT_MAX_TOKENS = 768


class NIMTimeoutError(TimeoutError):
    """NVIDIA NIM did not finish a response before the interactive deadline."""


def is_timeout_error(error):
    """Recognize timeouts wrapped by urllib without matching unrelated failures."""
    current = error
    seen = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (TimeoutError, socket.timeout)):
            return True
        current = getattr(current, "reason", None)
    return "timed out" in str(error).lower() or "response limit" in str(error).lower()


def _content_type(response):
    headers = getattr(response, "headers", None)
    if headers is not None:
        if hasattr(headers, "get_content_type"):
            return headers.get_content_type().lower()
        return str(headers.get("Content-Type", "")).split(";", 1)[0].strip().lower()
    return str(response.getheader("Content-Type", "")).split(";", 1)[0].strip().lower()


def _response_socket(response):
    return getattr(getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None), "settimeout", None)


def _readline(response, deadline):
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise NIMTimeoutError("NVIDIA NIM exceeded the response time limit.")
        setter = _response_socket(response)
        if setter:
            setter(remaining)
    try:
        line = response.readline()
    except (TimeoutError, socket.timeout) as error:
        raise NIMTimeoutError("NVIDIA NIM exceeded the response time limit.") from error
    if deadline is not None and time.monotonic() >= deadline:
        raise NIMTimeoutError("NVIDIA NIM exceeded the response time limit.")
    return line


def _stream_message(response, on_delta=None, *, deadline=None):
    """Assemble OpenAI-compatible SSE deltas without exposing private reasoning to the UI."""
    content, reasoning, calls, usage = [], [], {}, {}
    while True:
        line = _readline(response, deadline)
        if not line:
            break
        line = line.decode("utf-8", "replace").rstrip("\r\n") if isinstance(line, bytes) else line.rstrip("\r\n")
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload:
            continue
        if payload == "[DONE]":
            break
        try:
            event = json.loads(payload)
        except ValueError:
            continue
        if isinstance(event.get("error"), dict):
            raise RuntimeError(event["error"].get("message") or "NVIDIA NIM stream failed.")
        if isinstance(event.get("usage"), dict):
            usage = event["usage"]
        for choice in event.get("choices") or []:
            delta = choice.get("delta") or choice.get("message") or {}
            text = delta.get("content")
            if isinstance(text, str):
                content.append(text)
                if on_delta and text:
                    on_delta(text)
            thought = delta.get("reasoning_content")
            if isinstance(thought, str):
                reasoning.append(thought)
            for item in delta.get("tool_calls") or []:
                index = item.get("index", 0)
                call = calls.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                if item.get("id"):
                    call["id"] += item["id"]
                if item.get("type"):
                    call["type"] = item["type"]
                fn = item.get("function") or {}
                if isinstance(fn.get("name"), str):
                    call["function"]["name"] += fn["name"]
                args = fn.get("arguments")
                if isinstance(args, str):
                    call["function"]["arguments"] += args
                elif isinstance(args, dict):
                    call["function"]["arguments"] += json.dumps(args, ensure_ascii=False)
    message = {"role": "assistant", "content": "".join(content) or None}
    if calls:
        message["tool_calls"] = [calls[i] for i in sorted(calls)]
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    return message, usage


def complete(api_key, messages, tools=(), model=DEFAULT_MODEL, timeout=45, on_delta=None,
             max_tokens=1024, reasoning_budget=256, thinking=None):
    """One streaming NVIDIA NIM completion; returns the assembled assistant message and usage."""
    model = model or DEFAULT_MODEL
    body = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.4 if model == FAST_MODEL else 0.2,
        "stream": True,
    }
    if model == FAST_MODEL:
        body["top_p"] = 0.95
        if reasoning_budget is not None and thinking is not False:
            body["reasoning_budget"] = reasoning_budget
        if thinking is not None:
            body["chat_template_kwargs"] = {"enable_thinking": bool(thinking)}
    else:
        body["reasoning_effort"] = "low"
        body["chat_template_kwargs"] = {"clear_thinking": True}
    if tools:
        body["tools"] = list(tools)
        body["tool_choice"] = "auto"
    request = urllib.request.Request(
        ENDPOINT,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream, application/json",
        },
        method="POST",
    )
    try:
        deadline = time.monotonic() + max(1.0, float(timeout))
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if _content_type(response) == "text/event-stream":
                return _stream_message(response, on_delta, deadline=deadline)
            if deadline - time.monotonic() <= 0:
                raise NIMTimeoutError("NVIDIA NIM exceeded the response time limit.")
            setter = _response_socket(response)
            if setter:
                setter(deadline - time.monotonic())
            result = json.loads(response.read().decode("utf-8"))
            if time.monotonic() >= deadline:
                raise NIMTimeoutError("NVIDIA NIM exceeded the response time limit.")
    except (TimeoutError, socket.timeout) as error:
        if isinstance(error, NIMTimeoutError):
            raise
        raise NIMTimeoutError("NVIDIA NIM exceeded the response time limit.") from error
    except urllib.error.URLError as error:
        if is_timeout_error(error):
            raise NIMTimeoutError("NVIDIA NIM exceeded the response time limit.") from error
        raise
    choices = result.get("choices") or []
    if not choices or not isinstance(choices[0].get("message"), dict):
        raise RuntimeError("NVIDIA NIM returned no assistant message.")
    message = choices[0]["message"]
    if on_delta and isinstance(message.get("content"), str):
        on_delta(message["content"])
    return message, result.get("usage") or {}


def check_connection(api_key, model=DEFAULT_MODEL, timeout=25):
    # The key check should not inherit the user's selected model's cold start or reasoning delay.
    # Keep `model` for older callers, but use Fast with thinking disabled for a quick API check.
    message, _ = complete(
        api_key,
        [{"role": "user", "content": "Reply with exactly: NVIDIA NIM is connected."}],
        model=FAST_MODEL,
        timeout=timeout,
        max_tokens=64,
        reasoning_budget=None,
        thinking=False,
    )
    return (message.get("content") or "").strip()[:500] or "NVIDIA NIM replied without text."


def _function_name(value):
    name = "".join(c if c.isalnum() or c in "_-" else "_" for c in value)
    if not name or not (name[0].isalpha() or name[0] == "_"):
        name = "mcp_" + name
    if len(name) > 64:
        suffix = hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
        name = name[:55] + "_" + suffix
    return name


def _input_schema(tool):
    schema = tool.get("inputSchema")
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return {"type": "object", "properties": {}}
    return schema


def _event(response, timeout=45):
    """Read one server-sent event from a live response."""
    sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
    if sock:
        sock.settimeout(timeout)
    event, data = "", []
    while True:
        line = response.readline()
        if not line:
            if event or data:
                break
            return "", ""
        line = line.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            if event or data:
                break
            continue
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].strip())
    return event, "\n".join(data)


def _event_json(response, expected_id=None):
    while True:
        _, payload = _event(response)
        if not payload:
            return None
        try:
            result = json.loads(payload)
        except ValueError:
            continue
        if expected_id is None or result.get("id") == expected_id or "error" in result:
            return result


class MCPClient:
    """A user-configured streamable-HTTP or legacy SSE MCP server."""

    def __init__(self, name, config, timeout=20):
        self.name = name
        self.config = config or {}
        self.url = str(self.config.get("url") or "")
        self.timeout = timeout
        self.headers = dict(self.config.get("headers") or {})
        self.kind = self.config.get("type", "http")
        self.session_id = ""
        self.protocol_version = PROTOCOL_VERSION
        self.message_url = self.url
        self.events = None
        self.next_id = 1

    def _open_sse(self):
        headers = {**self.headers, "Accept": "text/event-stream"}
        response = urllib.request.urlopen(
            urllib.request.Request(self.url, headers=headers), timeout=self.timeout
        )
        self.events = response
        for _ in range(100):
            event, data = _event(response, self.timeout)
            if event == "endpoint" and data:
                self.message_url = urllib.parse.urljoin(self.url, data)
                return
        raise RuntimeError("MCP server did not provide a message endpoint.")

    def _send(self, method, params=None, notification=False):
        request_id = None if notification else self.next_id
        if request_id is not None:
            self.next_id += 1
        payload = {"jsonrpc": "2.0", "method": method}
        if request_id is not None:
            payload["id"] = request_id
        if params is not None:
            payload["params"] = params
        headers = {
            **self.headers,
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        headers["MCP-Protocol-Version"] = self.protocol_version
        request = urllib.request.Request(
            self.message_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            response = urllib.request.urlopen(request, timeout=self.timeout)
        except urllib.error.HTTPError:
            raise
        self.session_id = response.headers.get("Mcp-Session-Id", self.session_id)
        content_type = response.headers.get("Content-Type", "").lower()
        if notification:
            response.close()
            return None
        if "text/event-stream" in content_type:
            result = _event_json(response, request_id)
        else:
            raw = response.read()
            response.close()
            result = json.loads(raw.decode("utf-8")) if raw.strip() else None
        if result is None and self.events is not None:
            result = _event_json(self.events, request_id)
        if isinstance(result, dict) and result.get("error"):
            error = result["error"]
            raise RuntimeError(str(error.get("message") or error)[:500])
        return result

    def connect(self):
        if not self.url:
            raise RuntimeError("MCP server has no address.")
        if self.kind == "sse":
            self._open_sse()
        initialized = self._send(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "atticus", "version": "1"},
            },
        )
        result = initialized.get("result") if isinstance(initialized, dict) else None
        if not isinstance(result, dict):
            raise RuntimeError("MCP server did not finish initialization.")
        self.protocol_version = result.get("protocolVersion") or PROTOCOL_VERSION
        self._send("notifications/initialized", notification=True)
        rows = []
        cursor = None
        for _ in range(20):
            params = {"cursor": cursor} if cursor else None
            listed = self._send("tools/list", params)
            page = listed.get("result", {}) if isinstance(listed, dict) else {}
            rows.extend(page.get("tools") or [])
            cursor = page.get("nextCursor")
            if not cursor:
                break
        return rows

    def call(self, name, arguments):
        result = self._send(
            "tools/call", {"name": name, "arguments": arguments or {}}
        )
        return result.get("result", {}) if isinstance(result, dict) else {}

    def close(self):
        if self.events:
            try:
                self.events.close()
            except Exception:
                pass
        if self.session_id and self.kind != "sse":
            try:
                request = urllib.request.Request(
                    self.url,
                    headers={**self.headers, "Mcp-Session-Id": self.session_id},
                    method="DELETE",
                )
                urllib.request.urlopen(request, timeout=3).close()
            except Exception:
                pass


def discover_mcp(servers):
    """Return clients, NIM function schemas, name mappings and connection errors."""
    clients, tools, mapping, errors = {}, [], {}, {}
    for server, config in (servers or {}).items():
        client = MCPClient(server, config)
        try:
            definitions = client.connect()
        except Exception as error:
            client.close()
            errors[server] = str(error)[:300]
            continue
        clients[server] = client
        for definition in definitions:
            tool_name = str(definition.get("name") or "")
            if not tool_name:
                continue
            original = f"mcp__{server}__{tool_name}"
            function_name = _function_name(original)
            mapping[function_name] = (server, tool_name)
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": function_name,
                        "description": str(definition.get("description") or "")[:4000],
                        "parameters": _input_schema(definition),
                    },
                }
            )
    return clients, tools, mapping, errors


def result_text(result):
    """Flatten MCP content into the text result a chat-completions tool role accepts."""
    if not isinstance(result, dict):
        return str(result)
    parts = []
    for item in result.get("content") or []:
        if isinstance(item, dict):
            if item.get("text"):
                parts.append(str(item["text"]))
            elif item.get("type") == "image":
                parts.append("[The integration returned an image.]")
            else:
                parts.append(json.dumps(item, ensure_ascii=False))
        else:
            parts.append(str(item))
    structured = result.get("structuredContent")
    if structured is not None:
        parts.append(json.dumps(structured, ensure_ascii=False))
    return "\n".join(parts)[:30000] or ("MCP tool failed." if result.get("isError") else "Done.")
