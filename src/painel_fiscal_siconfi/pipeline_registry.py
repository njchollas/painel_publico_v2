from .fluxos.fiscal.fluxo import criar_fluxo


def register_pipelines():
    fluxo = criar_fluxo()
    return {"__default__": fluxo, "fiscal": fluxo}
