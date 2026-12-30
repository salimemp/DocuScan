"""Small Gemini REST adapter with bounded retries and structured JSON output."""
import asyncio
import base64
import json
import os
import re
from dataclasses import dataclass
import httpx
from fastapi import HTTPException


@dataclass
class ImageContent:
    image_base64: str


@dataclass
class UserMessage:
    text: str
    file_contents: list | None = None


class LlmChat:
    def __init__(self, api_key, session_id=None, system_message=""):
        self.api_key = api_key
        self.system_message = system_message

    def with_model(self, provider, model):
        if provider != "gemini":
            raise HTTPException(503, "AI provider is not configured")
        return self

    async def send_message(self, message):
        model = os.environ.get("GEMINI_MODEL")
        if not model or not re.fullmatch(r"[A-Za-z0-9_.-]+", model):
            raise HTTPException(503, "AI model is not configured")
        parts = [{"text": message.text}]
        for image in message.file_contents or []:
            value = image.image_base64
            mime = "image/jpeg"
            if value.startswith("data:"):
                header, value = value.split(",", 1)
                mime = header[5:].split(";")[0]
            try:
                decoded = base64.b64decode(value, validate=True)
            except ValueError:
                raise HTTPException(422, "Invalid image encoding")
            if len(decoded) > 10 * 1024 * 1024:
                raise HTTPException(413, "Image exceeds 10 MB")
            parts.append({"inlineData": {"mimeType": mime, "data": value}})
        wants_json = "json" in (self.system_message + " " + message.text).lower()
        config = {"maxOutputTokens": 8192}
        if wants_json:
            config["responseMimeType"] = "application/json"
        payload = {"systemInstruction": {"parts": [{"text": self.system_message}]},
                   "contents": [{"role": "user", "parts": parts}],
                   "generationConfig": config}
        async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10)) as client:
            for attempt in range(3):
                try:
                    response = await client.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                        headers={"x-goog-api-key": self.api_key}, json=payload)
                    if response.status_code in {429, 500, 502, 503} and attempt < 2:
                        await asyncio.sleep(2 ** attempt)
                        continue
                    response.raise_for_status()
                    result = response.json()
                    text = "".join(p.get("text", "") for p in result["candidates"][0]["content"]["parts"])
                    if wants_json:
                        parsed = json.loads(text)
                        if not isinstance(parsed, (dict, list)):
                            raise ValueError("Expected structured output")
                    return text
                except httpx.HTTPError:
                    raise HTTPException(503, "AI service is temporarily unavailable")
                except (KeyError, IndexError, ValueError):
                    raise HTTPException(502, "AI returned an invalid structured response")
