_MISSING=object()
def Field(default=_MISSING, **kw): return None if default is _MISSING else default
class BaseModel:
    def __init__(self, **kw):
        for k,v in type(self).__dict__.items():
            if not k.startswith("_") and not callable(v): setattr(self,k,v)
        for c in type(self).__mro__:
            for k in getattr(c,"__annotations__",{}):
                if not hasattr(self,k): setattr(self,k,None)
        for k,v in kw.items(): setattr(self,k,v)
