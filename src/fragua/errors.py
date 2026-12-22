"""Raíz de las excepciones de dominio de Fragua."""


class FraguaError(Exception):
    """Error de dominio esperable: la CLI lo muestra sin traceback."""


class Cancelled(FraguaError):
    """La persona pidió detener Fragua (Ctrl+C) mientras trabajaba."""
