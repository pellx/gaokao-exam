"""Direct OpenAI-compatible chat client: standard library only, no agent harness.

The controller sends exactly the messages it builds; nothing else is added to
the prompt. Configuration comes from the environment so no key is ever stored
in the repository:

  GAOKAO_API_BASE    e.g. https://api.example.com/v1   (required)
  GAOKAO_API_KEY     bearer token                      (required)
  GAOKAO_MODEL       model id sent in the request      (required)
  GAOKAO_API_EXTRA   JSON object merged into every request body (optional,
                     e.g. {"reasoning_effort": "high"})
  GAOKAO_MAX_TOKENS  per-response output cap (optional)

RateLimiter is the one limiter shared by every thread of a run.
"""
import hashlib
import json
import os
from pathlib import Path
import random
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

QUOTA_MARKERS = ('go-limit', 'usage limit', 'insufficient balance', 'insufficient_quota', 'quota exceeded')
RETRY_DELAYS = (5, 15, 45, 120)
MAX_CONTINUATIONS = 4
CONTINUE = '输出因长度被截断。从中断的那个字符处接着输出剩余内容，不要重复已输出的部分，不要加任何说明或代码围栏。'


class ApiError(RuntimeError):
    """The endpoint rejected the request; retrying the same request will not help."""


class TransientError(ApiError):
    """Timeout, connection failure, rate limit or server error."""
    status = None
    retry_after = None


class QuotaError(ApiError):
    """The account cannot make further requests until the quota is restored."""


@dataclass
class Config:
    base: str
    key: str = field(repr=False)
    model: str
    extra: dict = field(default_factory=dict)
    max_tokens: int = 0
    timeout: int = 900


def load_dotenv(path, environment=None):
    """Fill missing variables from a KEY=value file (default: the project's .env).

    Variables already set in the environment win, so a shell export overrides the file.
    Blank lines and # comments are skipped; an optional leading "export " and matching
    surrounding quotes are stripped. Returns the names that were set. Values are never printed.
    """
    environment = os.environ if environment is None else environment
    path = Path(path)
    if not path.is_file():
        return []
    loaded = []
    for number, line in enumerate(path.read_text(encoding='utf-8-sig').splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('export '):
            line = line[len('export '):].lstrip()
        name, separator, value = line.partition('=')
        name, value = name.strip(), value.strip()
        if not separator or not name.isidentifier():
            raise RuntimeError(f'{path.name} line {number}: expected KEY=value')
        if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
            value = value[1:-1]
        if name not in environment:
            environment[name] = value
            loaded.append(name)
    return loaded


def load_config(environment=None, timeout=900, model_variable='GAOKAO_MODEL'):
    """model_variable selects the tier: GAOKAO_MODEL (fast) or GAOKAO_MODEL_STRONG."""
    environment = os.environ if environment is None else environment
    if model_variable != 'GAOKAO_MODEL' and not environment.get(model_variable):
        model_variable = 'GAOKAO_MODEL'
    missing = [name for name in ('GAOKAO_API_BASE', 'GAOKAO_API_KEY', model_variable) if not environment.get(name)]
    if missing:
        raise RuntimeError('Missing API configuration: ' + ', '.join(missing))
    try:
        extra = json.loads(environment.get('GAOKAO_API_EXTRA') or '{}')
    except ValueError as error:
        raise RuntimeError('GAOKAO_API_EXTRA is not valid JSON') from error
    if not isinstance(extra, dict):
        raise RuntimeError('GAOKAO_API_EXTRA must be a JSON object')
    return Config(base=environment['GAOKAO_API_BASE'].rstrip('/'), key=environment['GAOKAO_API_KEY'],
                  model=environment[model_variable], extra=extra,
                  max_tokens=int(environment.get('GAOKAO_MAX_TOKENS') or 0), timeout=timeout)


def post(config, body):
    """One HTTP request. Raises the error class that tells the caller what to do."""
    request = urllib.request.Request(
        config.base + '/chat/completions', data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
        headers={'Authorization': 'Bearer ' + config.key, 'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(request, timeout=config.timeout) as response:
            return json.loads(response.read().decode('utf-8'))
    except urllib.error.HTTPError as error:
        detail = error.read().decode('utf-8', errors='replace')[:2000]
        message = f'HTTP {error.code}: {detail}'
        if any(marker in detail.lower() for marker in QUOTA_MARKERS) or error.code == 402:
            raise QuotaError(message) from error
        if error.code in (408, 409, 425, 429) or error.code >= 500:
            failure = TransientError(message)
            failure.status = error.code
            try:
                failure.retry_after = float(error.headers.get('Retry-After', ''))
            except (TypeError, ValueError):
                failure.retry_after = None
            raise failure from error
        raise ApiError(message) from error
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as error:
        raise TransientError(f'{type(error).__name__}: {error}') from error
    except ValueError as error:
        raise TransientError('Response is not JSON: ' + str(error)) from error


def loggable(messages):
    """Keep prompts auditable without storing megabytes of base64 per call."""
    cleaned = []
    for message in messages:
        content = message['content']
        if isinstance(content, list):
            parts = []
            for part in content:
                if part.get('type') == 'image_url':
                    url = part['image_url']['url']
                    parts.append({'type': 'image', 'bytes': len(url),
                                  'sha256': hashlib.sha256(url.encode('ascii', 'replace')).hexdigest()})
                else:
                    parts.append(part)
            content = parts
        cleaned.append({'role': message['role'], 'content': content})
    return cleaned


def add_usage(total, usage):
    usage = usage or {}
    cached = usage.get('prompt_cache_hit_tokens')
    if cached is None:
        cached = (usage.get('prompt_tokens_details') or {}).get('cached_tokens', 0)
    for name, value in (('prompt_tokens', usage.get('prompt_tokens', 0)),
                        ('completion_tokens', usage.get('completion_tokens', 0)), ('cached_tokens', cached or 0)):
        total[name] = total.get(name, 0) + int(value or 0)


class RateLimiter:
    """Token bucket on requests/min and tokens/min, shared by all threads.

    A 429 halves the allowed rate and holds every caller until the server's
    Retry-After has passed; each success then recovers the rate by 10%.
    rpm/tpm of 0 means no fixed limit, but 429 handling still applies.
    """

    def __init__(self, rpm=0, tpm=0, clock=time.monotonic):
        self.rpm, self.tpm, self.clock = rpm, tpm, clock
        self.factor = 1.0
        self.requests, self.tokens = float(rpm), float(tpm)
        self.updated = clock()
        self.paused_until = 0.0
        self.throttles = 0
        self.lock = threading.Lock()

    def _delay(self, tokens):
        now = self.clock()
        elapsed, self.updated = now - self.updated, now
        if self.rpm:
            self.requests = min(self.rpm, self.requests + elapsed * self.rpm * self.factor / 60)
        if self.tpm:
            self.tokens = min(self.tpm, self.tokens + elapsed * self.tpm * self.factor / 60)
            tokens = min(tokens, self.tpm)
        if now < self.paused_until:
            return self.paused_until - now
        waits = [0.0]
        if self.rpm and self.requests < 1:
            waits.append((1 - self.requests) * 60 / (self.rpm * self.factor))
        if self.tpm and self.tokens < tokens:
            waits.append((tokens - self.tokens) * 60 / (self.tpm * self.factor))
        if max(waits) == 0:
            self.requests -= 1 if self.rpm else 0
            self.tokens -= tokens if self.tpm else 0
        return max(waits)

    def acquire(self, tokens=0, stop=None):
        stop = stop or threading.Event()
        while True:
            with self.lock:
                wait = self._delay(tokens)
            if not wait:
                return
            if stop.wait(wait):
                raise TransientError('Batch paused')

    def throttled(self, retry_after=None):
        with self.lock:
            self.throttles += 1
            self.factor = max(.05, self.factor / 2)
            self.paused_until = max(self.paused_until, self.clock() + (retry_after or 10))

    def succeeded(self):
        with self.lock:
            self.factor = min(1.0, self.factor * 1.1)


def chat(config, messages, log_path=None, stop=None, poster=post, response_format=None, limiter=None, estimate=0):
    """Send one conversation and return its complete text.

    Transient failures are retried here with backoff, so a blip costs seconds
    rather than the whole paper. A 429 is handed to the shared limiter, which
    slows every thread down. A response cut off by the output limit is
    continued in the same conversation until it finishes.
    """
    stop = stop or threading.Event()
    messages = list(messages)
    text, usage, identifiers, requests = '', {}, [], 0
    for continuation in range(MAX_CONTINUATIONS + 1):
        body = {'model': config.model, 'messages': messages, **config.extra}
        if config.max_tokens:
            body['max_tokens'] = config.max_tokens
        # A schema-constrained continuation would have to be valid JSON on its own.
        if response_format and not continuation:
            body['response_format'] = response_format
        attempt = 0
        while True:
            if stop.is_set():
                raise TransientError('Batch paused')
            if limiter:
                limiter.acquire(estimate, stop)
            requests += 1
            try:
                response = poster(config, body)
                if limiter:
                    limiter.succeeded()
                break
            except QuotaError:
                raise
            except TransientError as error:
                if attempt >= len(RETRY_DELAYS):
                    raise
                attempt += 1
                if limiter and error.status == 429:
                    limiter.throttled(error.retry_after)
                    continue
                delay = error.retry_after or RETRY_DELAYS[attempt - 1]
                if stop.wait(delay * (1 + random.random() / 4)):
                    raise TransientError('Batch paused') from error
        try:
            choice = response['choices'][0]
            piece = choice['message'].get('content') or ''
        except (KeyError, IndexError, TypeError, AttributeError) as error:
            raise ApiError('Unexpected response shape: ' + json.dumps(response, ensure_ascii=False)[:1000]) from error
        text += piece
        add_usage(usage, response.get('usage'))
        if response.get('id'):
            identifiers.append(str(response['id']))
        if choice.get('finish_reason') != 'length':
            break
        messages = messages + [{'role': 'assistant', 'content': piece}, {'role': 'user', 'content': CONTINUE}]
    else:
        raise ApiError('Response still truncated after continuations')
    result = {'id': identifiers[0] if identifiers else None, 'ids': identifiers, 'text': text,
              'usage': usage, 'requests': requests, 'model': config.model}
    if log_path is not None:
        with open(log_path, 'a', encoding='utf-8') as log:
            log.write(json.dumps({'time': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'messages': loggable(messages),
                                  'result': result}, ensure_ascii=False) + '\n')
    return result


def parse_json(text):
    """Accept a bare JSON object, optionally wrapped in a code fence or prose."""
    cleaned = text.strip()
    if cleaned.startswith('```'):
        cleaned = cleaned.split('\n', 1)[1] if '\n' in cleaned else ''
        cleaned = cleaned.rsplit('```', 1)[0]
    try:
        value = json.loads(cleaned)
    except ValueError:
        start, end = cleaned.find('{'), cleaned.rfind('}')
        if start < 0 or end <= start:
            raise ValueError('Model output contains no JSON object')
        value = json.loads(cleaned[start:end + 1])
    if not isinstance(value, dict):
        raise ValueError('Model output is not a JSON object')
    return value
