# Stub mínimo de FastAPI para importar e chamar as rotas sem o pacote real
class HTTPException(Exception):
    def __init__(self, status_code=500, detail=None, headers=None):
        super().__init__(detail); self.status_code=status_code; self.detail=detail
def Depends(x=None): return None
def Query(default=None, **kw): return default
def Header(default=None, **kw): return default
class Request:
    def __init__(self, params=None): self._p=params or []
    @property
    def query_params(self):
        p=self._p
        class Q:
            def multi_items(s): return list(p)
        return Q()
class FastAPI:
    def __init__(self, **kw): self.rotas=[]
    def add_middleware(self,*a,**k): pass
    def middleware(self, tipo): return lambda f: f
    def _reg(self, metodo):
        def deco_factory(path, **kw):
            def deco(f): self.rotas.append((metodo,path,f)); return f
            return deco
        return deco_factory
    def __getattr__(self, n):
        if n in ("get","post","put","delete"): return self._reg(n.upper())
        raise AttributeError(n)
