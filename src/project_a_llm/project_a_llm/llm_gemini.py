"""Gemini chat backend with a model fallback chain and an offline rule fallback; independent of ROS.

The public surface mirrors ``chat_core.Ollama``: ``stream(messages, think, emit, deadline,
allow_tools=True)`` returns an Ollama-style assistant message and ``ends_voice_conversation``.
Only the Python standard library is used so the node runs on a stock ROS 2 Python.
"""
import copy
import hashlib
import http.client
import io
import json
import os
import re
import threading
import time
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request

API_ROOT = "https://generativelanguage.googleapis.com/v1beta/models/"
# Measured 2026-12-19 on the free tier (10 voice-style sentences each, first tool call correct;
# median first token / slowest): 3.1-flash-lite 10/10 0.76 s / 1.1 s, 3.5-flash-lite 10/10
# 0.95 s / 3.3 s, 3-flash-preview 10/10 1.08 s / 1.6 s, helium 8/10 2.1 s (sometimes 503).
# 3.8-flash, 3.5/3.6/3.7-flash, 4-hydrogen and flash-latest answered nothing within 12 s or
# were overloaded (503); the 2.5 series and 4-argon are shut down (404); 4-neon, 4-carbon and
# 3.1-pro have no free quota (429). Quota is counted per project and model, so every model in
# the chain is a separate free allowance.
DEFAULT_MODELS = "gemini-3.1-flash-lite,gemini-3.5-flash-lite,gemini-3-flash-preview,gemini-helium"
# Documented placeholder accepted in place of a signature the client no longer holds.
DUMMY_SIGNATURE = "context_engineering_is_the_way_to_go"
PRIVATE_PARTS = "_gemini_parts"


class _Pool:
    """Idle keep-alive HTTPS connections, so a turn does not pay a new TCP+TLS handshake per call.

    Reusing one connection also rides out networks where new connections are refused at random.
    """

    def __init__(self, max_idle_seconds=150.0, size=4):
        self.lock, self.idle = threading.Lock(), {}
        self.max_idle_seconds, self.size = max_idle_seconds, size

    def take(self, host, timeout):
        with self.lock:
            stack = self.idle.setdefault(host, [])
            while stack:
                connection, used = stack.pop()
                if time.monotonic() - used < self.max_idle_seconds and connection.sock is not None:
                    connection.timeout = timeout
                    connection.sock.settimeout(timeout)
                    return connection, True
                connection.close()
        return http.client.HTTPSConnection(host, timeout=timeout), False

    def has_fresh(self, host):
        with self.lock:
            now = time.monotonic()
            return any(now - used < self.max_idle_seconds - 30 for _, used in self.idle.get(host, []))

    def give(self, host, connection):
        with self.lock:
            stack = self.idle.setdefault(host, [])
            stack.append((connection, time.monotonic()))
            for old, _ in stack[:-self.size]:
                old.close()
            del stack[:-self.size]


class _Response:
    """A response whose connection returns to the pool once the body has been read to the end."""

    def __init__(self, response, connection, host):
        self.response, self.connection, self.host = response, connection, host

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def __iter__(self):
        return iter(self.response)

    def read(self, *args):
        return self.response.read(*args)

    def close(self):
        connection, self.connection = self.connection, None
        if connection is None:
            return
        if self.response.isclosed() and not self.response.will_close:
            POOL.give(self.host, connection)
        else:
            connection.close()


POOL = _Pool()


def urlopen(request, timeout=30):
    """``urllib.request.urlopen`` work-alike over pooled keep-alive connections (HTTPS only)."""
    parts = urlsplit(request.full_url)
    path = parts.path + ("?" + parts.query if parts.query else "")
    for attempt in range(2):
        connection, reused = POOL.take(parts.netloc, timeout)
        try:
            connection.request(request.get_method(), path, body=request.data,
                               headers=dict(request.header_items()))
            response = connection.getresponse()
            break
        except (http.client.HTTPException, OSError) as error:
            connection.close()
            if reused and attempt == 0 and not isinstance(error, TimeoutError):
                continue  # the server dropped an idle connection: retry once on a fresh one
            raise URLError(error) from error
    wrapped = _Response(response, connection, parts.netloc)
    if response.status >= 400:
        body = response.read()
        wrapped.close()
        raise HTTPError(request.full_url, response.status, response.reason, response.headers, io.BytesIO(body))
    return wrapped


def warm_up(timeout=4):
    """Open one pooled connection ahead of the first turn (best effort)."""
    host = urlsplit(API_ROOT).netloc
    if POOL.has_fresh(host):
        return True
    for _ in range(3):  # new connections are sometimes refused: try a few times
        try:
            connection = http.client.HTTPSConnection(host, timeout=timeout)
            connection.connect()
            POOL.give(host, connection)
            return True
        except OSError:
            time.sleep(0.4)
    return False


class ModelUnavailable(RuntimeError):
    """A recoverable failure: rate limit, overload, network, or an unusable model."""


def load_env(extra=None):
    """Load KEY=VALUE pairs from the nearest .env without overriding the real environment."""
    candidates = [os.getenv("PROJECT_A_ENV_FILE", "")] + list(extra or [])
    here = Path(__file__).resolve()
    for base in (Path.cwd(), *Path.cwd().parents[:3], *here.parents[:6]):
        candidates.append(str(base / ".env"))
    for name in candidates:
        path = Path(name) if name else None
        if not path or not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            value = value.strip().strip('"').strip("'")
            if key.strip() and value and not os.getenv(key.strip()):
                os.environ[key.strip()] = value
        return str(path)
    return ""


def save_env(values, path=""):
    """Write KEY=VALUE pairs into the .env file, keeping every unrelated line.

    An empty value blanks an existing line (and is not added when the key is absent). The process
    environment is updated too. Returns False when no .env file location is known.
    """
    path = path or load_env() or os.getenv("PROJECT_A_ENV_FILE", "")  # before the changes below:
    for name, value in values.items():                                # load_env refills missing names
        if value:
            os.environ[name] = value
        else:
            os.environ.pop(name, None)
    if not path:
        return False
    path = Path(path)
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.is_file() else []
    seen = set()
    for index, line in enumerate(lines):
        name = line.split("=", 1)[0].strip()
        if name in values and "=" in line and not line.lstrip().startswith("#"):
            lines[index] = f"{name}={values[name]}"
            seen.add(name)
    lines += [f"{name}={value}" for name, value in values.items() if name not in seen and value]
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    os.replace(temporary, path)
    return True


def gemini_key():
    load_env()
    return os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or ""


def _seconds_to_quota_reset(now):
    """Daily Gemini quotas reset at midnight Pacific time."""
    try:
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        local = datetime.fromtimestamp(now, ZoneInfo("America/Los_Angeles"))
        midnight = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return max(60.0, (midnight - local).total_seconds() + 60)
    except Exception:  # no tz database: retry in a few hours
        return 6 * 3600.0


class KeyRing:
    """A magazine of API keys: when one is spent for a model, the next one is loaded.

    Rate limits are tracked per (key, model) because Gemini quotas are per project and per model.
    Keys never leave this object unmasked except in the request header.
    """

    def __init__(self, keys=(), labels=(), clock=time.time, path=""):
        self.lock = threading.RLock()
        self.clock = clock
        self.path = path  # .env file the magazine is saved to ("" keeps it in memory only)
        self.entries = []
        self.active = 0
        self.rotations = []
        self.available_models = []
        labels = list(labels)
        for index, key in enumerate(keys):
            try:
                self.add(key, labels[index] if index < len(labels) else "", save=False, strict=False)
            except ValueError:
                continue

    @classmethod
    def from_env(cls):
        path = load_env() or os.getenv("PROJECT_A_ENV_FILE", "")
        keys = [k.strip() for k in os.getenv("GEMINI_API_KEYS", "").split(",") if k.strip()]
        single = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or ""
        if single and single not in keys:
            keys.insert(0, single)
        labels = os.getenv("GEMINI_API_KEY_LABELS", "").split(",")
        if single and len(labels) < len(keys):
            labels.insert(0, "")
        return cls(keys, labels, path=path)

    def __bool__(self):
        return bool(self.entries)

    def __len__(self):
        return len(self.entries)

    def current(self):
        with self.lock:
            return self.entries[self.active]["key"] if self.entries else ""

    def _find(self, key_id):
        for index, entry in enumerate(self.entries):
            if entry["id"] == key_id:
                return index, entry
        raise ValueError("找不到這把金鑰")

    def add(self, key, label="", save=True, strict=True):
        key = (key or "").strip().strip('"').strip("'")
        if not re.fullmatch(r"[A-Za-z0-9_\-\.]{20,200}" if strict else r"[^\s,]{1,400}", key):
            raise ValueError("金鑰格式不正確（應為一串英數字，沒有空白）")
        label = re.sub(r"[,\r\n=]", " ", label or "").strip()[:24]
        with self.lock:
            if any(entry["key"] == key for entry in self.entries):
                raise ValueError("這把金鑰已經在彈夾裡了")
            entry = dict(id=hashlib.sha256(key.encode()).hexdigest()[:10], key=key,
                         label=label or f"金鑰 {len(self.entries) + 1}", enabled=True, invalid="",
                         blocked={}, uses=0, failures=0, last_used=None, last_error="", checked=None)
            self.entries.append(entry)
            if save:
                self.save()
            return entry

    def remove(self, key_id):
        with self.lock:
            index, _ = self._find(key_id)
            del self.entries[index]
            if self.active > index or self.active >= len(self.entries):
                self.active = max(0, self.active - 1)
            self.save()

    def update(self, key_id, *, enabled=None, label=None, select=False, reset=False, move=0):
        with self.lock:
            index, entry = self._find(key_id)
            if enabled is not None:
                entry["enabled"] = bool(enabled)
            if label is not None:
                entry["label"] = re.sub(r"[,\r\n=]", " ", label).strip()[:24] or entry["label"]
            if reset or select:
                entry.update(blocked={}, invalid="", last_error="")
            if move and 0 <= index + move < len(self.entries):
                active_id = self.entries[self.active]["id"]
                self.entries.insert(index + move, self.entries.pop(index))
                self.active = self._find(active_id)[0]
            if select:
                entry["enabled"] = True
                self.active = self._find(key_id)[0]
            self.save()

    def candidates(self, model):
        """Usable keys for this model, the loaded one first."""
        with self.lock:
            now, count = self.clock(), len(self.entries)
            order = [self.entries[(self.active + step) % count] for step in range(count)]
            return [entry for entry in order if entry["enabled"] and not entry["invalid"]
                    and entry["blocked"].get(model, (0, ""))[0] <= now]

    def why_empty(self, model):
        with self.lock:
            if not self.entries:
                return "尚未設定 GEMINI_API_KEY（彈夾是空的）"
            now = self.clock()
            waits = [entry["blocked"][model][0] - now for entry in self.entries
                     if entry["enabled"] and not entry["invalid"] and model in entry["blocked"]]
            if waits:
                return f"彈夾裡的金鑰對 {model} 都暫時用完了（429 quota），最快 {int(min(waits)) + 1} 秒後恢復"
            return "彈夾裡沒有可用的金鑰（全部停用或無效）"

    def success(self, entry, model):
        with self.lock:
            entry["uses"] += 1
            entry["last_used"] = self.clock()
            entry["blocked"].pop(model, None)
            if entry in self.entries:
                self.active = self.entries.index(entry)

    def failure(self, entry, model, code, detail):
        """Record an HTTP failure. Returns True when the next key should be tried."""
        low = detail.lower()
        with self.lock:
            now = self.clock()
            if code == 401 or (code in (400, 403) and re.search(r"api[_ ]key", low)):
                entry["invalid"] = "金鑰無效或已被撤銷"
            elif code == 429:
                daily = re.search(r"per.?day|daily", low)
                found = re.search(r'retrydelay"?\s*:\s*"?(\d+(?:\.\d+)?)s|retry in (\d+(?:\.\d+)?)\s*s', low)
                seconds = (_seconds_to_quota_reset(now) if daily else
                           min(3600.0, max(5.0, float(found.group(1) or found.group(2)) + 1)) if found else 60.0)
                entry["blocked"][model] = (now + seconds, "今日額度用完" if daily else "每分鐘額度用完")
            elif code == 403:
                entry["blocked"][model] = (now + 3600, "此金鑰無權使用這個模型")
            else:
                return False
            entry["failures"] += 1
            entry["last_error"] = f"{code} {detail[:160]}"
            self.rotations.append(dict(at=now, key=entry["label"], model=model,
                                       reason=entry["invalid"] or entry["blocked"][model][1]))
            del self.rotations[:-20]
            return True

    def save(self):
        """Persist to the .env file, keeping every unrelated line."""
        with self.lock:
            values = {"GEMINI_API_KEYS": ",".join(entry["key"] for entry in self.entries),
                      "GEMINI_API_KEY_LABELS": ",".join(entry["label"] for entry in self.entries),
                      "GEMINI_API_KEY": ""}  # the single-key slot moves into the magazine
            os.environ.update({name: value for name, value in values.items() if value})
            for name, value in values.items():
                if not value:
                    os.environ.pop(name, None)
            if not self.path:
                return False
            path = Path(self.path)
            lines = path.read_text(encoding="utf-8-sig").splitlines() if path.is_file() else []
            seen = set()
            for index, line in enumerate(lines):
                name = line.split("=", 1)[0].strip()
                if name in values and "=" in line and not line.lstrip().startswith("#"):
                    lines[index] = f"{name}={values[name]}"
                    seen.add(name)
            lines += [f"{name}={value}" for name, value in values.items() if name not in seen and value]
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            os.replace(temporary, path)
            return True

    def snapshot(self, models=()):
        """Masked status for the UI; never contains a full key."""
        with self.lock:
            now, items = self.clock(), []
            for index, entry in enumerate(self.entries):
                blocked = [dict(model=model, seconds=int(until - now) + 1, reason=reason)
                           for model, (until, reason) in entry["blocked"].items() if until > now]
                waiting = [b for b in blocked if not models or b["model"] in models]
                spent = bool(models) and len({b["model"] for b in waiting}) >= len(set(models))
                state = ("invalid" if entry["invalid"] else "disabled" if not entry["enabled"] else
                         "exhausted" if spent and any(b["seconds"] > 3600 for b in waiting) else
                         "cooldown" if spent else "active" if index == self.active else "ready")
                key = entry["key"]
                items.append(dict(
                    id=entry["id"], label=entry["label"], masked=key[:4] + "…" + key[-4:], state=state,
                    loaded=index == self.active, enabled=entry["enabled"], invalid=entry["invalid"],
                    blocked=blocked, uses=entry["uses"], failures=entry["failures"],
                    last_used=entry["last_used"], last_error=entry["last_error"], checked=entry["checked"]))
            usable = sum(item["state"] in ("active", "ready") for item in items)
            return dict(keys=items, total=len(items), usable=usable, persistent=bool(self.path),
                        env_file=self.path, rotations=list(self.rotations[-8:]), now=now,
                        available_models=list(self.available_models))

    def check(self, key_id, timeout=8):
        """Validate one key against the model list endpoint (uses no generation quota)."""
        with self.lock:
            _, entry = self._find(key_id)
            key = entry["key"]
        request = Request(API_ROOT.rstrip("/") + "?pageSize=200", headers={"x-goog-api-key": key})
        try:
            with urlopen(request, timeout=timeout) as response:
                data = json.load(response)
            names = sorted(m.get("name", "").removeprefix("models/") for m in data.get("models", [])
                           if "generateContent" in m.get("supportedGenerationMethods", ["generateContent"]))
            with self.lock:
                entry.update(invalid="", checked=self.clock())
                self.available_models = names or self.available_models
            return dict(ok=True, models=len(names))
        except HTTPError as error:
            detail = error.read().decode("utf-8", "replace")[:300]
            with self.lock:
                if error.code in (400, 401, 403):
                    entry.update(invalid="金鑰無效或已被撤銷", last_error=f"{error.code} {detail[:160]}")
                entry["checked"] = self.clock()
            return dict(ok=False, error=f"Google 回應 {error.code}：{detail[:160]}")
        except (URLError, OSError, ValueError) as error:
            return dict(ok=None, error=f"暫時連不上 Google，無法驗證：{error}")


def _clean_schema(schema):
    """Keep the JSON-schema subset Gemini function declarations accept."""
    if isinstance(schema, list):
        return [_clean_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    result = {}
    for key, value in schema.items():
        if key == "additionalProperties":
            continue
        if key == "enum":
            value = [item for item in value if item != ""]  # empty string means "omit the field"
        result[key] = _clean_schema(value)
    return result


def to_gemini_tools(tools):
    declarations = [dict(name=tool["function"]["name"], description=tool["function"]["description"],
                         parameters=_clean_schema(tool["function"]["parameters"])) for tool in tools]
    return [{"functionDeclarations": declarations}] if declarations else []


def to_gemini_contents(messages, *, keep_signatures=True):
    """Convert Ollama-style messages into (system_text, contents)."""
    system, contents = [], []

    def push(role, parts):
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": role, "parts": list(parts)})

    pending_calls = []  # names/ids of the function calls awaiting responses, in order
    for message in messages:
        role = message.get("role")
        if role == "system":
            system.append(message.get("content", ""))
        elif role == "user":
            push("user", [{"text": message.get("content", "") or " "}])
        elif role == "assistant":
            raw = message.get(PRIVATE_PARTS)
            if raw and keep_signatures:
                parts = copy.deepcopy(raw)
            else:
                parts = []
                if message.get("content"):
                    parts.append({"text": message["content"]})
                for index, call in enumerate(message.get("tool_calls", [])):
                    fn = call.get("function", {})
                    part = {"functionCall": {"name": fn.get("name", ""), "args": fn.get("arguments", {}) or {}}}
                    if index == 0:
                        part["thoughtSignature"] = DUMMY_SIGNATURE
                    parts.append(part)
            pending_calls = [part["functionCall"] for part in parts if "functionCall" in part]
            if parts:
                push("model", parts)
        elif role == "tool":
            call = pending_calls.pop(0) if pending_calls else {}
            try:
                payload = json.loads(message.get("content", "") or "{}")
            except ValueError:
                payload = {"text": message.get("content", "")}
            if not isinstance(payload, dict):
                payload = {"result": payload}
            response = {"name": call.get("name") or message.get("tool_name", "tool"), "response": payload}
            if call.get("id"):
                response["id"] = call["id"]
            push("user", [{"functionResponse": response}])
    if contents and contents[0]["role"] != "user":
        contents.insert(0, {"role": "user", "parts": [{"text": "（對話開始）"}]})
    return "\n".join(part for part in system if part), contents


class Gemini:
    """One Gemini model over the REST streaming endpoint."""

    def __init__(self, model, key=None, tools=None, timeout=None, keys=None):
        # Socket timeout: a model that sends nothing for this long is skipped for the next one.
        timeout = timeout or float(os.getenv("PROJECT_A_GEMINI_TIMEOUT", "5"))
        self.model = model
        if keys is None:
            keys = KeyRing([key] if key else []) if key is not None else KeyRing.from_env()
        self.keys = keys
        self.tools = tools or []
        self.timeout = timeout
        self.use_thinking_config = True

    @property
    def key(self):
        return self.keys.current()

    def _generation_config(self, think, max_tokens):
        config = {"temperature": 0.3, "maxOutputTokens": max_tokens}
        if self.use_thinking_config:
            if re.match(r"gemini-2\.", self.model):
                config["thinkingConfig"] = {"thinkingBudget": 2048 if think else 0}
            else:
                low = "low" if re.search(r"gemini-(4|3\.8)", self.model) else "minimal"
                config["thinkingConfig"] = {"thinkingLevel": "medium" if think else low}
        return config

    def _open(self, body, stream, timeout):
        candidates = self.keys.candidates(self.model)
        if not candidates:
            raise ModelUnavailable(self.keys.why_empty(self.model))
        url = API_ROOT + self.model + (":streamGenerateContent?alt=sse" if stream else ":generateContent")
        data, spent = json.dumps(body).encode(), None
        for entry in candidates:  # a spent or rejected key is skipped and the next one is loaded
            request = Request(url, data=data, headers={
                "Content-Type": "application/json", "x-goog-api-key": entry["key"]})
            try:
                response = self._connect(request, timeout)
            except HTTPError as error:
                detail = error.read().decode("utf-8", "replace")[:600]
                if self.keys.failure(entry, self.model, error.code, detail):
                    spent = ModelUnavailable(f"Gemini {error.code} {self.model}（{entry['label']}）: {detail}")
                    continue
                if error.code == 400:
                    raise ValueError(f"Gemini 400 {self.model}: {detail}") from error
                raise ModelUnavailable(f"Gemini {error.code} {self.model}: {detail}") from error
            except (URLError, OSError, TimeoutError) as error:
                raise ModelUnavailable(f"Gemini 連線失敗 {self.model}: {error}") from error
            self.keys.success(entry, self.model)
            return response
        raise spent

    @staticmethod
    def _connect(request, timeout, attempts=3):
        """Open the request; a refused or unreachable connection is retried at once.

        Short network blips (seen on WSL NAT) fail within milliseconds, so two quick retries cost
        little. Timeouts are not retried here: the chain moves on to the next model instead.
        """
        for attempt in range(attempts):
            try:
                return urlopen(request, timeout=timeout)
            except HTTPError:
                raise
            except URLError as error:
                reason = getattr(error, "reason", None)
                blip = isinstance(reason, OSError) and not isinstance(reason, TimeoutError)
                if not blip or attempt == attempts - 1:
                    raise
                time.sleep(0.35 * (attempt + 1))

    def _request(self, body, stream, timeout):
        """Retry once without optional fields a given model may reject."""
        try:
            return self._open(body, stream, timeout)
        except ValueError as error:
            text = str(error).lower()
            if self.use_thinking_config and "thinking" in text:
                self.use_thinking_config = False
                body = copy.deepcopy(body)
                body.get("generationConfig", {}).pop("thinkingConfig", None)
                return self._open(body, stream, timeout)
            raise

    def stream(self, messages, think, emit, deadline, *, allow_tools=True):
        started = time.monotonic()
        result = None
        for keep in (True, False):
            system, contents = to_gemini_contents(messages, keep_signatures=keep)
            body = {"contents": contents, "generationConfig": self._generation_config(think, 1024)}
            if system:
                body["systemInstruction"] = {"parts": [{"text": system}]}
            if allow_tools and self.tools:
                body["tools"] = to_gemini_tools(self.tools)
            try:
                result = self._consume(body, emit, deadline, started)
                break
            except ValueError as error:
                # A stale or foreign thought signature: replay the turn as plain parts once.
                if keep and "signature" in str(error).lower():
                    continue
                raise ModelUnavailable(str(error)) from error
        return result

    def _consume(self, body, emit, deadline, started):
        timeout = min(self.timeout, max(1, deadline - time.monotonic()))
        result = {"role": "assistant", "content": ""}
        parts, calls, usage, finish, first = [], [], {}, None, None

        def stream_lines():
            try:
                with self._request(body, True, timeout) as response:
                    yield from response
            except (OSError, HTTPException) as error:
                # A dropped or stalled stream is recoverable: let the chain try the next model.
                raise ModelUnavailable(f"Gemini 串流中斷 {self.model}: {error}") from error

        for raw in stream_lines():
            if time.monotonic() > deadline:
                raise TimeoutError("本輪超過時間上限，請縮短問題")
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            chunk = json.loads(line[5:].strip() or "{}")
            if chunk.get("error"):
                raise ModelUnavailable(str(chunk["error"])[:400])
            usage = chunk.get("usageMetadata") or usage
            block = (chunk.get("promptFeedback") or {}).get("blockReason")
            if block:
                raise ModelUnavailable("Gemini 拒絕本輪輸入：" + block)
            for candidate in chunk.get("candidates", [])[:1]:
                finish = candidate.get("finishReason") or finish
                for part in (candidate.get("content") or {}).get("parts", []):
                    if first is None:
                        first = time.monotonic()
                    parts.append(part)
                    if "functionCall" in part:
                        fn = part["functionCall"]
                        calls.append({"function": {"name": fn.get("name", ""),
                                                   "arguments": fn.get("args") or {}}})
                    elif part.get("text"):
                        field = "thinking" if part.get("thought") else "content"
                        result[field] = result.get(field, "") + part["text"]
                        emit("delta", field=field, text=part["text"])
        if finish in ("MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL"):
            raise ModelUnavailable("Gemini 工具呼叫格式錯誤：" + finish)
        if not calls and not result["content"].strip():
            raise ModelUnavailable(f"Gemini 未產生內容（{finish or '無完成訊號'}）")
        now = time.monotonic()
        emit("model_metrics", model=self.model, backend="gemini",
             total_duration=int((now - started) * 1e9),
             first_token_ms=round(((first or now) - started) * 1000),
             prompt_eval_count=usage.get("promptTokenCount"),
             cached_tokens=usage.get("cachedContentTokenCount") or 0,
             eval_count=usage.get("candidatesTokenCount"), done_reason=finish)
        if calls:
            result["tool_calls"] = calls
        result[PRIVATE_PARTS] = [part for part in parts if not part.get("thought") or "functionCall" in part]
        return result

    def json(self, system, text, schema, timeout=12):
        body = {"contents": [{"role": "user", "parts": [{"text": text}]}],
                "systemInstruction": {"parts": [{"text": system}]},
                "generationConfig": {**self._generation_config(False, 64),
                                     "responseMimeType": "application/json",
                                     "responseSchema": _clean_schema(schema)}}
        try:
            with self._request(body, False, timeout) as response:
                data = json.load(response)
            parts = data["candidates"][0]["content"]["parts"]
            return json.loads("".join(part.get("text", "") for part in parts if not part.get("thought")))
        except (ValueError, KeyError, IndexError, TypeError, OSError, HTTPException) as error:
            raise ModelUnavailable(str(error)) from error


def local_summary(messages):
    """Compose a truthful reply from this turn's tool results when no model is reachable."""
    last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    results = []
    for message in messages[last_user + 1:]:
        if message.get("role") == "tool":
            try:
                results.append(json.loads(message.get("content", "{}")))
            except ValueError:
                pass
    if not results:
        return ("我暫時連不上雲端語言模型。你可以直接說明確的指令，"
                "例如「把我的筆拿到桌面」、「把筆放回原位」或「暫停」。")
    lines = []
    for result in results:
        if not isinstance(result, dict):
            continue
        if result.get("say"):
            lines.append(str(result["say"]))
        elif result.get("error"):
            lines.append("沒有完成：" + str(result["error"]))
        elif result.get("clarification"):
            lines.append(str(result["clarification"]))
        elif result.get("execution") in ("completed", "simulated", "simulated_completed"):
            lines.append("好的，已經完成。")
        elif result.get("execution") == "updated":
            lines.append("好的，資料已更新。")
        elif result.get("execution") == "noop":
            lines.append("物品已經在那裡了，不需要搬動。")
        elif "objects" in result:
            objects = result["objects"]
            lines.append("、".join(f"{o.get('name', o.get('object_id'))}在 {o.get('location')}"
                                  for o in objects[:6]) + "。" if objects else "查不到符合的物品。")
    return "".join(lines) or "已處理，但我暫時無法產生完整說明，請看畫面上的結果。"


class ModelChain:
    """Try each cloud model in order, cool down failing ones, then fall back locally."""

    fast_path = True  # explicit commands may be resolved by the deterministic parser first
    api_label = "Gemini streamGenerateContent"

    def __init__(self, models, local=None, cooldown=25.0, clock=time.monotonic):
        self.models = list(models)
        self.local = local  # optional Ollama-compatible backend
        self.cooldown = cooldown
        self.clock = clock
        self.blocked_until = {}
        self.lock = threading.Lock()
        self.last_backend = ""
        self.quick_reply = os.getenv("PROJECT_A_QUICK_REPLY", "1") != "0"
        # Hedging: when the first model has said nothing after this long, ask the next one too.
        self.hedge_seconds = float(os.getenv("PROJECT_A_HEDGE_SECONDS", "2.5"))
        self.model = ",".join(m.model for m in self.models) or "local-rules"
        self.keys = next((m.keys for m in self.models if hasattr(m, "keys")), None)

    def reset(self):
        """Forget model cool-downs, e.g. after the key magazine changed."""
        with self.lock:
            self.blocked_until.clear()

    def _available(self):
        now = self.clock()
        with self.lock:
            ready = [m for m in self.models if self.blocked_until.get(m.model, 0) <= now]
        return ready

    def _block(self, model, error):
        text = str(error)
        # Quota: wait. A dead connection is not the model's fault: try it again almost at once.
        seconds = (self.cooldown if re.search(r"\b(429|503)\b|RESOURCE_EXHAUSTED|quota", text)
                   else 1.5 if "連線失敗" in text and "timed out" not in text else 6.0)
        with self.lock:
            self.blocked_until[model.model] = self.clock() + seconds

    def _race(self, ready, messages, think, emit, deadline, allow_tools, errors):
        """Hedged request over the first two ready models; the first to produce output wins.

        Free-tier models sometimes stall for seconds or answer 503. Instead of waiting for a
        timeout, the second model is started after ``hedge_seconds`` (or at once if the first
        fails). Only the winner's events reach ``emit``. Returns None when both fail.
        """
        lock, wake = threading.Lock(), threading.Event()
        state, results, pending = dict(winner=None), {}, {}

        def run(index):
            def gated(kind, **fields):
                flush = []
                with lock:
                    if state["winner"] is None and kind == "delta":
                        state["winner"] = index
                        flush = pending.pop(index, [])
                    mine = state["winner"] == index
                    if state["winner"] is None:
                        pending.setdefault(index, []).append((kind, fields))
                for early_kind, early_fields in flush:
                    emit(early_kind, **early_fields)
                if mine:
                    emit(kind, **fields)
            try:
                outcome = ("ok", ready[index].stream(messages, think, gated, deadline, allow_tools=allow_tools))
            except Exception as error:  # reported to the caller's thread below
                outcome = ("error", error)
            flush = []
            with lock:
                if outcome[0] == "ok" and state["winner"] is None:
                    state["winner"] = index
                    flush = pending.pop(index, [])
                results[index] = outcome
            for early_kind, early_fields in flush:
                emit(early_kind, **early_fields)
            wake.set()

        limit, started, handled, fatal = min(2, len(ready)), [], set(), None

        def launch():
            started.append(len(started))
            threading.Thread(target=run, args=(started[-1],), daemon=True).start()

        launch()
        hedge_at = time.monotonic() + self.hedge_seconds
        while True:
            wake.wait(min(0.2, max(0.0, hedge_at - time.monotonic())) if len(started) < limit else 0.2)
            wake.clear()
            with lock:
                snapshot, winner = dict(results), state["winner"]
            for index, (kind, value) in snapshot.items():
                if kind != "error" or index in handled:
                    continue
                handled.add(index)
                if isinstance(value, ModelUnavailable):
                    errors.append(str(value))
                    self._block(ready[index], value)
                    emit("model_fallback", model=ready[index].model, error=str(value)[:300])
                else:
                    fatal = value
                if winner == index:  # failed after it had started answering: let the other one win
                    with lock:
                        state["winner"] = winner = None
            finished = [index for index, (kind, _) in sorted(snapshot.items()) if kind == "ok"]
            if finished and (winner is None or winner in finished):
                chosen = winner if winner in finished else finished[0]
                reply = snapshot[chosen][1]
                if winner is None and reply.get("content"):
                    emit("delta", field="content", text=reply["content"])  # its stream was withheld
                self.last_backend = ready[chosen].model
                return reply
            if len(snapshot) == len(started):  # everything started so far has failed
                if len(started) < limit:
                    launch()
                    continue
                if fatal is not None:
                    raise fatal
                return None
            if winner is None and len(started) < limit and time.monotonic() >= hedge_at:
                emit("model_hedge", slow=ready[0].model, also=ready[len(started)].model)
                launch()

    def stream(self, messages, think, emit, deadline, *, allow_tools=True):
        errors = []
        ready = self._available()
        if self.hedge_seconds > 0 and len(ready) >= 2:
            reply = self._race(ready, messages, think, emit, deadline, allow_tools, errors)
            if reply is not None:
                return reply
            ready = ready[2:]
        for model in ready:
            try:
                reply = model.stream(messages, think, emit, deadline, allow_tools=allow_tools)
                self.last_backend = model.model
                return reply
            except ModelUnavailable as error:
                errors.append(str(error))
                self._block(model, error)
                emit("model_fallback", model=model.model, error=str(error)[:300])
        if self.local is not None:
            try:
                reply = self.local.stream(
                    [{k: v for k, v in m.items() if k != PRIVATE_PARTS} for m in messages],
                    think, emit, deadline, allow_tools=allow_tools)
                self.last_backend = getattr(self.local, "model", "local")
                return reply
            except (OSError, RuntimeError, ValueError, TimeoutError) as error:
                errors.append(str(error))
                emit("model_fallback", model=getattr(self.local, "model", "local"), error=str(error)[:300])
        self.last_backend = "local-rules"
        emit("model_fallback", model="local-rules", error="；".join(errors)[-300:])
        text = local_summary(messages)
        emit("delta", field="content", text=text)
        return {"role": "assistant", "content": text, "degraded": True}

    def ends_voice_conversation(self, phrase):
        from project_a_llm.chat_core import VOICE_END_PROMPT
        schema = {"type": "object", "properties": {"end": {"type": "boolean"}}, "required": ["end"]}
        for model in self._available():
            try:
                result = model.json(VOICE_END_PROMPT, phrase, schema)
                return isinstance(result, dict) and result.get("end") is True
            except ModelUnavailable as error:
                self._block(model, error)
        if self.local is not None and hasattr(self.local, "ends_voice_conversation"):
            return self.local.ends_voice_conversation(phrase)
        return bool(re.fullmatch(r"(?:好了?[，,]?)?(?:沒事了|不用了|就這樣|先這樣|再見|掰掰|bye)[。！!]?", phrase, re.I))


def build_model(name, tools, ollama_factory=None):
    """Create the chat backend from a model spec.

    ``gemini`` or a comma-separated list of Gemini model ids selects the cloud chain; anything
    else is treated as an Ollama model name (the original local behaviour).
    """
    spec = (name or "").strip()
    if spec.lower() in ("", "gemini", "auto"):
        spec = os.getenv("PROJECT_A_GEMINI_MODELS", DEFAULT_MODELS)
    if not spec.lower().startswith("gemini"):
        return ollama_factory(spec)
    keys = KeyRing.from_env()  # one magazine shared by every model in the chain
    models = [Gemini(model.strip(), tools=tools, keys=keys) for model in spec.split(",") if model.strip()]
    local = None
    local_name = os.getenv("PROJECT_A_LOCAL_MODEL", "")
    if local_name and ollama_factory is not None:
        local = ollama_factory(local_name)
    return ModelChain(models, local)
