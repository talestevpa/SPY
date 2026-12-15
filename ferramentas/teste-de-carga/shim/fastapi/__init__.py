"""FastAPI mínimo sobre Starlette, só para rodar o Spy no teste de carga (o pacote fastapi não pôde ser instalado aqui).
Cobre o que radar/main.py usa: rotas, parâmetros de caminho/consulta/cabeçalho, corpo Pydantic, Depends, HTTPException, middleware."""
import datetime
import decimal
import inspect
import json
import typing
from typing import Annotated, Any, get_args, get_origin

from pydantic import BaseModel, ValidationError
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route


class HTTPException(Exception):
    def __init__(self, status_code: int = 500, detail: Any = None, headers: dict | None = None):
        super().__init__(detail)
        self.status_code, self.detail, self.headers = status_code, detail, headers


class _Dep:
    def __init__(self, fn):
        self.fn = fn


def Depends(fn=None):
    return _Dep(fn)


class _Query:
    def __init__(self, default=None, **kw):
        self.default = default
        self.kw = kw


def Query(default=None, **kw):
    return _Query(default, **kw)


class _Header(_Query):
    pass


def Header(default=None, **kw):
    return _Header(default, **kw)


def _json_default(o):
    if isinstance(o, (datetime.date, datetime.datetime)):
        return o.isoformat()
    if isinstance(o, decimal.Decimal):
        return float(o)
    if isinstance(o, BaseModel):
        return o.model_dump()
    if isinstance(o, (set, tuple)):
        return list(o)
    return str(o)


class _JSON(JSONResponse):
    def render(self, content) -> bytes:
        return json.dumps(content, ensure_ascii=False, default=_json_default, separators=(",", ":")).encode()


def _base(t):
    """Tira Optional/Union com None."""
    if get_origin(t) in (typing.Union, getattr(__import__("types"), "UnionType", None)):
        args = [a for a in get_args(t) if a is not type(None)]
        return args[0] if len(args) == 1 else t
    return t


def _conv(v: str, t):
    t = _base(t)
    if t is bool:
        return v.lower() in ("1", "true", "sim", "on", "yes")
    if t is int:
        return int(v)
    if t is float:
        return float(v)
    if t is datetime.date:
        return datetime.date.fromisoformat(v)
    return v


def _is_model(t):
    t = _base(t)
    return inspect.isclass(t) and issubclass(t, BaseModel)


class _Erro422(Exception):
    pass


async def _resolver(fn, request: Request, cache: dict, path_params: dict):
    try:
        hints = typing.get_type_hints(fn, include_extras=True)
    except Exception:
        hints = {}
    sig = inspect.signature(fn)
    kw = {}
    corpo = cache.get("__body__", ...)
    for nome, par in sig.parameters.items():
        ann = hints.get(nome, par.annotation)
        meta = None
        if get_origin(ann) is Annotated:
            args = get_args(ann)
            ann, meta = args[0], next((a for a in args[1:] if isinstance(a, (_Dep, _Query))), None)
        default = par.default
        if isinstance(default, (_Dep, _Query)):
            meta, default = default, (default.default if isinstance(default, _Query) else inspect.Parameter.empty)
        if isinstance(meta, _Dep):
            dep = meta.fn
            if dep not in cache:
                cache[dep] = await _chamar(dep, request, cache, path_params)
            kw[nome] = cache[dep]
            continue
        if ann is Request or nome == "request":
            kw[nome] = request
            continue
        if nome in path_params:
            kw[nome] = _conv(path_params[nome], ann)
            continue
        if isinstance(meta, _Header):
            h = request.headers.get(nome.replace("_", "-"))
            kw[nome] = h if h is not None else default if default is not inspect.Parameter.empty else None
            continue
        if _is_model(ann) or ann is dict or _base(ann) is dict:
            if corpo is ...:
                raw = await request.body()
                try:
                    corpo = json.loads(raw) if raw else None
                except ValueError:
                    raise _Erro422("Corpo inválido")
                cache["__body__"] = corpo
            if corpo is None:
                if default is not inspect.Parameter.empty:
                    kw[nome] = default
                    continue
                if _is_model(ann) and _base(ann) is not ann:   # Optional[Model]
                    kw[nome] = None
                    continue
                raise _Erro422("Corpo obrigatório")
            if _is_model(ann):
                try:
                    kw[nome] = _base(ann).model_validate(corpo)
                except ValidationError as e:
                    raise _Erro422(e.errors(include_url=False, include_context=False, include_input=False))
            else:
                kw[nome] = corpo
            continue
        b = _base(ann)
        if get_origin(b) in (list, typing.List):
            itens = request.query_params.getlist(nome)
            it = (get_args(b) or (str,))[0]
            kw[nome] = [_conv(x, it) for x in itens] if itens else (default if default is not inspect.Parameter.empty else [])
            continue
        v = request.query_params.get(nome)
        if v is None:
            if default is inspect.Parameter.empty:
                raise _Erro422(f"Falta o parâmetro {nome}")
            kw[nome] = default
        else:
            try:
                kw[nome] = _conv(v, ann)
            except ValueError:
                raise _Erro422(f"Valor inválido em {nome}")
            q = meta.kw if isinstance(meta, _Query) else {}
            if "ge" in q and kw[nome] < q["ge"] or "le" in q and kw[nome] > q["le"]:
                raise _Erro422(f"Valor fora do limite em {nome}")
    return kw


async def _chamar(fn, request, cache, path_params):
    kw = await _resolver(fn, request, cache, path_params)
    if inspect.iscoroutinefunction(fn):
        return await fn(**kw)
    if callable(fn) and not inspect.isfunction(fn) and hasattr(fn, "__call__") and inspect.iscoroutinefunction(fn.__call__):
        return await fn(**kw)
    return await run_in_threadpool(fn, **kw)


def _endpoint(fn, status_code):
    async def ep(request: Request):
        try:
            res = await _chamar(fn, request, {}, dict(request.path_params))
        except HTTPException as e:
            return _JSON({"detail": e.detail}, status_code=e.status_code, headers=e.headers)
        except _Erro422 as e:
            return _JSON({"detail": e.args[0]}, status_code=422)
        if isinstance(res, Response):
            return res
        return _JSON(res, status_code=status_code or 200)
    return ep


class FastAPI(Starlette):
    def __init__(self, title="", version="", description="", lifespan=None, **kw):
        self._rotas: list = []
        self._mws: list = []
        self._lifespan = lifespan
        super().__init__(routes=[], lifespan=lifespan)

    def _reg(self, metodo):
        def fab(path, status_code=None, **kw):
            def deco(fn):
                self.router.routes.append(Route(path, _endpoint(fn, status_code), methods=[metodo]))
                return fn
            return deco
        return fab

    def get(self, path, **kw): return self._reg("GET")(path, **kw)
    def post(self, path, **kw): return self._reg("POST")(path, **kw)
    def put(self, path, **kw): return self._reg("PUT")(path, **kw)
    def delete(self, path, **kw): return self._reg("DELETE")(path, **kw)

    def middleware(self, tipo):
        def deco(fn):
            self.add_middleware(BaseHTTPMiddleware, dispatch=fn)
            return fn
        return deco
