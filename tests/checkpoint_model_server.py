"""An HTTP server that answers the Messages and Responses APIs with a fixed script, so the real Claude Code and Codex can be
driven without an account.

``WRITE <path> <word>`` in a prompt makes it call the Write tool; everything else is answered with ``Done.``
"""
from __future__ import annotations

import asyncio
import json
import re
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from aiohttp import web


def _text(content: Any) -> str:
    return content if isinstance(content, str) else "\n".join(b.get("text", "") for b in content if b.get("type") == "text")


@contextmanager
def model_server() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """``(base URL, every request body received)``."""
    requests: list[dict[str, Any]] = []

    async def messages(request: web.Request) -> web.StreamResponse:
        body = await request.json()
        requests.append(body)
        # Everything since the model last spoke: the program may add its own messages after the prompt.
        since = body["messages"]
        for index in range(len(since) - 1, -1, -1):
            if since[index]["role"] == "assistant":
                since = since[index + 1:]
                break
        blocks = [b for m in since if isinstance(m["content"], list) for b in m["content"]]
        results = any(b.get("type") == "tool_result" for b in blocks)
        can_write = any(t.get("name") == "Write" for t in body.get("tools", []))
        found = re.search(r"WRITE (\S+) (\S+)", "\n".join(_text(m["content"]) for m in since)) if can_write and not results else None
        block: dict[str, Any] = {"type": "text", "text": "Done."}
        if found:
            block = {"type": "tool_use", "id": "toolu_" + uuid.uuid4().hex, "name": "Write",
                     "input": {"file_path": found[1], "content": found[2] + "\n"}}
        stop = "tool_use" if found else "end_turn"
        message = {"id": "msg_" + uuid.uuid4().hex, "type": "message", "role": "assistant", "model": body["model"],
                   "content": [], "stop_reason": None, "stop_sequence": None,
                   "usage": {"input_tokens": 1, "output_tokens": 1}}
        if not body.get("stream"):
            return web.json_response({**message, "content": [block], "stop_reason": stop})
        answer = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await answer.prepare(request)

        async def event(name: str, **data: Any) -> None:
            await answer.write(f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n".encode())

        await event("message_start", message=message)
        if found:
            await event("content_block_start", index=0, content_block={**block, "input": {}})
            await event("content_block_delta", index=0,
                        delta={"type": "input_json_delta", "partial_json": json.dumps(block["input"])})
        else:
            await event("content_block_start", index=0, content_block={"type": "text", "text": ""})
            await event("content_block_delta", index=0, delta={"type": "text_delta", "text": block["text"]})
        await event("content_block_stop", index=0)
        await event("message_delta", delta={"stop_reason": stop, "stop_sequence": None}, usage={"output_tokens": 1})
        await event("message_stop")
        return answer

    async def responses(request: web.Request) -> web.StreamResponse:
        """The same script for Codex, which edits with ``apply_patch`` through its shell tool."""
        body = await request.json()
        requests.append(body)
        said = json.dumps([i for i in body["input"] if i.get("role") == "user"][-1])
        found = re.search(r"WRITE (\S+?) (\w+)", said)
        call = f"call_{found[2]}" if found else ""
        done = any(i.get("type") == "function_call_output" and i.get("call_id") == call for i in body["input"])
        item: dict[str, Any] = {"type": "message", "role": "assistant", "id": "msg_" + uuid.uuid4().hex,
                                "content": [{"type": "output_text", "text": "Done."}]}
        if found and not done:
            patch = f"*** Begin Patch\n*** Add File: {found[1]}\n+{found[2]}\n*** End Patch\n"
            item = {"type": "function_call", "id": "fc_" + uuid.uuid4().hex, "call_id": call, "name": "exec_command",
                    "arguments": json.dumps({"cmd": f"apply_patch <<'EOF'\n{patch}EOF"})}
        ident = "resp_" + uuid.uuid4().hex
        answer = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await answer.prepare(request)
        for data in ({"type": "response.created", "response": {"id": ident}},
                     {"type": "response.output_item.done", "output_index": 0, "item": item},
                     {"type": "response.completed", "response": {
                         "id": ident, "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}}):
            await answer.write(f"event: {data['type']}\ndata: {json.dumps(data)}\n\n".encode())
        return answer

    loop = asyncio.new_event_loop()
    app = web.Application(client_max_size=50 * 1024 * 1024)
    app.router.add_post("/v1/messages", messages)
    app.router.add_post("/v1/responses", responses)
    runner = web.AppRunner(app)
    loop.run_until_complete(runner.setup())
    site = web.TCPSite(runner, "127.0.0.1", 0)
    loop.run_until_complete(site.start())
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", requests
    finally:
        asyncio.run_coroutine_threadsafe(runner.cleanup(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(10)
        loop.close()
