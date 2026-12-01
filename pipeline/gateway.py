"""Every model call goes through Gateway.call: cache, rate limit, accounting, quota stop.

Standard library only. The cache key covers the model id, request extras,
response format, prompt version and the full message text with each image
replaced by its SHA-256, so changing one prompt or one input redoes exactly
the calls that depend on it. Only responses that parsed as JSON are cached.
"""
import hashlib
import json
import threading
import time

import llm_client as llm
import prompts


class Paused(RuntimeError):
    """Dispatch stopped (quota exhausted or operator stop); resume later."""


def cache_key(config, messages, response_format):
    # Image paths are left out: the same crop reached through another directory is the same input.
    keyed = [{**message, 'content': [{k: v for k, v in part.items() if k != 'path'} for part in message['content']]}
             if isinstance(message['content'], list) else message for message in messages]
    material = {'version': prompts.PROMPT_VERSION, 'model': config.model, 'extra': config.extra,
                'max_tokens': config.max_tokens, 'format': response_format, 'messages': keyed}
    return hashlib.sha256(json.dumps(material, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def default_transport(config, messages, response_format, limiter, stop, estimate, meta):
    return llm.chat(config, messages, stop=stop, response_format=response_format, limiter=limiter, estimate=estimate)


class Gateway:
    def __init__(self, fast, strong, cache, store, media, limiter=None, transport=default_transport,
                 structured=False, schemas=None, stop=None):
        self.configs = {'fast': fast, 'strong': strong or fast}
        self.cache, self.store, self.media = cache, store, media
        self.limiter = limiter or llm.RateLimiter()
        self.transport = transport
        self.structured, self.schemas = structured, schemas or {}
        self.stop = stop or threading.Event()

    def model(self, tier):
        return self.configs[tier].model

    def _resolve(self, messages):
        """Turn image specs into data URLs; done only for requests that are really sent."""
        resolved, images, characters = [], 0, 0
        for message in messages:
            content = message['content']
            if isinstance(content, list):
                parts = []
                for part in content:
                    if part['type'] == 'image':
                        images += 1
                        parts.append({'type': 'image_url',
                                      'image_url': {'url': self.media.encode(part['path'], part['side'])}})
                    else:
                        characters += len(part['text'])
                        parts.append(part)
                content = parts
            else:
                characters += len(content)
            resolved.append({'role': message['role'], 'content': content})
        return resolved, characters // 2 + 1000 * images

    def call(self, stage, messages, tier, entry_key, unit_id=None, schema=None):
        config = self.configs[tier]
        response_format = self.schemas.get(schema) if self.structured and schema else None
        key = cache_key(config, messages, response_format)
        hit = self.cache.get(key)
        if hit is not None:
            self.store.call(entry_key, unit_id, stage, config.model, {}, 0, True)
            return hit['json']
        if self.stop.is_set():
            raise Paused('dispatch stopped')
        resolved, estimate = self._resolve(messages)
        meta = {'stage': stage, 'entry_key': entry_key, 'unit': unit_id, 'tier': tier}
        error = None
        for _ in range(2):
            started = time.monotonic()
            try:
                result = self.transport(config, resolved, response_format, self.limiter, self.stop, estimate, meta)
            except llm.QuotaError as failure:
                self.stop.set()  # every other request would fail the same way
                raise Paused(f'quota exhausted: {failure}') from failure
            except llm.TransientError as failure:
                if self.stop.is_set():
                    raise Paused(str(failure)) from failure
                raise
            self.store.call(entry_key, unit_id, stage, config.model, result.get('usage'),
                            time.monotonic() - started, False)
            try:
                value = llm.parse_json(result['text'])
            except ValueError as failure:
                error = failure
                continue
            self.cache.put(key, {'json': value, 'model': config.model, 'usage': result.get('usage')})
            return value
        raise ValueError(f'{stage}: model output is not a JSON object: {error}')
