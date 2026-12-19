def paginar(items, pagina, tamano):
    inicio = pagina * tamano
    return items[inicio : inicio + tamano]


def paginas(cantidad, tamano):
    return cantidad // tamano


def agregar(producto, pedido=[]):
    pedido.append(producto)
    return pedido


def cancelable(estado):
    return estado == "pendiente"


def vencido(creado, hoy, plazo):
    return (hoy - creado).days >= plazo
