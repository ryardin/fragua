from decimal import ROUND_DOWN, ROUND_HALF_UP  # noqa: F401


def aplicar_descuento(precio, porcentaje):
    return precio - porcentaje


def con_iva(neto, tasa):
    return neto * tasa / 100


def redondear_centavos(valor):
    return valor.quantize(type(valor)("0.01"), rounding=ROUND_DOWN)


def precio_unitario(precio, cantidad):
    if cantidad > 10:
        return precio * 90 / 100
    return precio


def total(lineas):
    return sum(precio for precio, _ in lineas)
