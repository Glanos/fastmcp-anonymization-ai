"""Manual check of a running GlanosMCP server against a real Glanos tenant.

    GLANOS_TOKEN=... GLANOS_BASE_URL=... uv run python scripts/verify_mcp.py [MCP_URL]

MCP_URL defaults to http://localhost:8000/mcp (uv run glanosmcp). For the
docker-compose setup use http://localhost:1995/ (MCP_PATH is "/" there).
"""

import asyncio
import base64
import os
import sys
from pathlib import Path

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

URL = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000/mcp"
DOCX = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "vertrag.docx"
# The anonymized and the restored document are written here
OUTPUT_DIR = Path(__file__).resolve().parent / "output"
HEADERS = {
    "X-Glanos-Token": os.environ["GLANOS_TOKEN"],
    "X-Glanos-Base-Url": os.environ["GLANOS_BASE_URL"],
}
# anonymize may poll a document for up to ~5 minutes
TIMEOUT = 600
# Placeholders (PERSON1, LOCATION1, ...) instead of the tenant's default setting,
# so the anonymized output is easy to check
SETTINGS = {"mode": "TYPE"}


async def call(client: Client, tool: str, arguments: dict) -> dict:
    result = await client.call_tool(tool, arguments, timeout=TIMEOUT)
    return result.structured_content


async def main() -> None:
    async with Client(StreamableHttpTransport(URL, headers=HEADERS)) as client:
        tools = sorted(tool.name for tool in await client.list_tools())
        print("tools:", tools, "\n")

        # Text
        anonymized = await call(
            client,
            "anonymize",
            {"text": "Michael Huber wohnt in Berlin.", "settings": SETTINGS},
        )
        print("anonymize (text):", anonymized)
        restored = await call(
            client,
            "deanonymize",
            {"text": anonymized["text"], "session": anonymized["session"]},
        )
        print("deanonymize (text):", restored, "\n")

        # Document
        document = await call(
            client,
            "anonymize",
            {
                "file_base64": base64.b64encode(DOCX.read_bytes()).decode(),
                "file_name": DOCX.name,
                "settings": SETTINGS,
            },
        )
        if "fetch_key" in document:
            print("document not ready yet, fetching once:", document["fetch_key"])
            document = await call(client, "fetch", {"fetch_key": document["fetch_key"]})
            if "fetch_key" in document:
                sys.exit("still not ready - run fetch again later")

        print("anonymize (docx) file_name:", document["file_name"])
        if "text" not in document:
            sys.exit(f"FAIL: no text in document result: {document.get('message')}")
        print("anonymize (docx) text:\n" + document["text"])

        restored = await call(
            client,
            "deanonymize",
            {
                "file_base64": document["file_base64"],
                "file_name": document["file_name"],
                "session": document["session"],
            },
        )
        print("deanonymize (docx) text:\n" + restored.get("text", restored.get("message", "")))

        OUTPUT_DIR.mkdir(exist_ok=True)
        for label, result in (("anonymized", document), ("restored", restored)):
            path = OUTPUT_DIR / f"{label}_{result['file_name']}"
            path.write_bytes(base64.b64decode(result["file_base64"]))
            print(f"{label} document saved to {path}")
        print("OK")


asyncio.run(main())
